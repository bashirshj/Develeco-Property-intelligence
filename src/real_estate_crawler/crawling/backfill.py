import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.runner import (
    CrawlSummary,
    create_page_discovery,
    run_crawl,
)
from real_estate_crawler.db import create_engine
from real_estate_crawler.discovery import DiscoveredLink, PageDiscovery, page_number
from real_estate_crawler.frontier import PageType, SourceUrlPolicy
from real_estate_crawler.settings import Settings

# Failures that mean "the source could not answer right now" rather than "the source
# refuses this crawler". Only these let a backfill walk past an unfetched page.
_TRANSIENT_ERROR_TYPES = frozenset({"RetryableFetchError", "DnsResolutionError"})


class BackfillBusyError(RuntimeError):
    pass


class BackfillCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str
    catalogue_index: int = Field(default=0, ge=0)
    next_page: int = Field(default=1, ge=1)
    complete: bool = False
    last_job_id: str | None = None
    last_failed: int = Field(default=0, ge=0)
    updated_at: datetime


class BackfillCursorStore:
    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def path(self, source_id: str) -> Path:
        return self._directory / f"{source_id}.json"

    def load(self, source_id: str) -> BackfillCursor | None:
        path = self.path(source_id)
        if not path.is_file():
            return None
        cursor = BackfillCursor.model_validate_json(path.read_text(encoding="utf-8"))
        if cursor.source_id != source_id:
            raise ValueError(f"backfill cursor {path} belongs to {cursor.source_id!r}")
        return cursor

    def save(self, cursor: BackfillCursor) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        path = self.path(cursor.source_id)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(cursor.model_dump_json(indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)

    def reset(self, source_id: str) -> None:
        self.path(source_id).unlink(missing_ok=True)


class PendingCataloguePage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalogue_index: int = Field(ge=0)
    page: int = Field(ge=1)


class PendingPages(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str
    pages: list[PendingCataloguePage] = Field(default_factory=list)
    updated_at: datetime


class PendingPagesStore:
    """Catalogue pages the cursor walked past while the source was failing to serve them."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def path(self, source_id: str) -> Path:
        return self._directory / f"{source_id}-pending-pages.json"

    def load(self, source_id: str) -> PendingPages:
        path = self.path(source_id)
        if not path.is_file():
            return PendingPages(source_id=source_id, updated_at=datetime.now(UTC))
        pending = PendingPages.model_validate_json(path.read_text(encoding="utf-8"))
        if pending.source_id != source_id:
            raise ValueError(f"pending pages {path} belong to {pending.source_id!r}")
        return pending

    def save(self, pending: PendingPages) -> None:
        path = self.path(pending.source_id)
        if not pending.pages:
            path.unlink(missing_ok=True)
            return
        self._directory.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(pending.model_dump_json(indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)

    def mark(self, source_id: str, catalogue_index: int, pages: tuple[int, ...]) -> None:
        pending = self.load(source_id)
        known = {(page.catalogue_index, page.page) for page in pending.pages}
        self.save(
            pending.model_copy(
                update={
                    "pages": [
                        *pending.pages,
                        *(
                            PendingCataloguePage(catalogue_index=catalogue_index, page=page)
                            for page in pages
                            if (catalogue_index, page) not in known
                        ),
                    ],
                    "updated_at": datetime.now(UTC),
                }
            )
        )


@dataclass(frozen=True)
class BackfillPlan:
    start_page: int
    pages: int

    @property
    def end_page(self) -> int:
        return self.start_page + self.pages - 1

    @property
    def max_items(self) -> int:
        # Catalogue pages carry roughly 60 listings; keep headroom so the frontier
        # budget never silently drops links inside the requested range.
        return self.pages * 150 + 10


@dataclass(frozen=True)
class BackfillRun:
    source_id: str
    catalogue: str
    catalogue_index: int
    catalogue_count: int
    plan: BackfillPlan | None
    summary: CrawlSummary | None
    cursor: BackfillCursor
    stalled: bool = False
    verified_through: int | None = None
    skipped_pages: tuple[int, ...] = ()


class BoundedPagination(PageDiscovery):
    def __init__(
        self,
        source: SourceConfig,
        *,
        first_page: int,
        last_page: int,
        inner: PageDiscovery | None = None,
    ) -> None:
        if source.max_pagination_links_per_page == 0:
            raise ValueError("backfill requires pagination discovery for the source")
        if first_page < 1:
            raise ValueError("first_page must be at least 1")
        if last_page < first_page:
            raise ValueError("last_page must not be before first_page")
        super().__init__(source)
        # Sources with their own catalogue format (for example Altia's AJAX
        # envelope) must keep using their adapter inside a backfill.
        self._inner = inner or PageDiscovery(source)
        self._first_page = first_page
        self._last_page = last_page
        self._exhausted = False
        self._verified_through: int | None = None

    @property
    def exhausted(self) -> bool:
        return self._exhausted

    @property
    def verified_through(self) -> int | None:
        return self._verified_through

    def discover(
        self,
        *,
        url: str,
        page_type: PageType,
        content: bytes,
    ) -> tuple[DiscoveredLink, ...]:
        links = self._inner.discover(url=url, page_type=page_type, content=content)
        if page_type != PageType.PAGINATION:
            return links
        # Some catalogues redirect the first page URL to a clean path, dropping the
        # page parameter; anchor such pages at the chunk's start instead of losing
        # every forward link.
        current = page_number(url)
        if current is None:
            current = self._first_page
        listings = tuple(link for link in links if link.page_type == PageType.LISTING)
        if listings:
            self._verified_through = max(self._verified_through or 0, current)
        forward = tuple(
            link
            for link in links
            if link.page_type == PageType.PAGINATION
            and (number := page_number(link.url)) is not None
            and number > current
        )
        if not listings or not forward:
            # No listings means we walked past the catalogue; no forward page means
            # this was the catalogue's last page. Either way, stop here.
            self._exhausted = True
        if self._exhausted:
            return listings
        bounded = tuple(
            link
            for link in forward
            if (number := page_number(link.url)) is not None and number <= self._last_page
        )
        return (*listings, *bounded)


async def run_backfill(
    source: SourceConfig,
    settings: Settings,
    *,
    pages: int,
    start_page: int | None = None,
    reset: bool = False,
) -> BackfillRun:
    templates = source.backfill_url_templates
    if not templates:
        raise ValueError(f"source {source.id!r} has no backfill_url_templates")
    if pages < 1:
        raise ValueError("pages must be at least 1")
    if start_page is not None and start_page < 1:
        raise ValueError("start_page must be at least 1")

    store = BackfillCursorStore(settings.backfill_directory)
    pending = PendingPagesStore(settings.backfill_directory)
    if reset:
        store.reset(source.id)
    cursor = None if start_page is not None else store.load(source.id)
    if cursor is not None and cursor.complete:
        if 0 < cursor.catalogue_index < len(templates):
            # Completed catalogues stay skipped when new templates are appended.
            cursor = cursor.model_copy(update={"complete": False})
        else:
            index = min(cursor.catalogue_index, len(templates) - 1)
            return BackfillRun(
                source_id=source.id,
                catalogue=_catalogue_name(templates[index]),
                catalogue_index=index,
                catalogue_count=len(templates),
                plan=None,
                summary=None,
                cursor=cursor,
            )
    if cursor is None:
        cursor = BackfillCursor(source_id=source.id, updated_at=datetime.now(UTC))
    if cursor.catalogue_index >= len(templates):
        return BackfillRun(
            source_id=source.id,
            catalogue=_catalogue_name(templates[-1]),
            catalogue_index=len(templates) - 1,
            catalogue_count=len(templates),
            plan=None,
            summary=None,
            cursor=cursor,
        )

    index = cursor.catalogue_index
    template = templates[index]
    start = start_page if start_page is not None else cursor.next_page
    plan = BackfillPlan(start_page=start, pages=pages)
    discovery = BoundedPagination(
        source,
        first_page=plan.start_page,
        last_page=plan.end_page,
        inner=create_page_discovery(source),
    )
    seed_url = SourceUrlPolicy(source).canonicalize(
        template.format(page=start), PageType.PAGINATION
    )
    async with _source_lock(settings, source.id):
        summary = await run_crawl(
            source,
            settings,
            seeds=((seed_url, PageType.PAGINATION),),
            discovery=discovery,
            max_items=plan.max_items,
        )

    verified = discovery.verified_through
    transient_pages: set[int] = set()
    if summary.failed:
        # The frontier only reports how many URLs died, not which catalogue pages, and
        # a page the source never served is the one case where walking on is safe.
        transient_pages = {
            number
            for url, error in (await _failed_urls(settings, summary.job_id)).items()
            if error in _TRANSIENT_ERROR_TYPES and (number := page_number(url)) is not None
        }

    if summary.blocked:
        next_index, next_page, complete, stalled = index, start, False, False
    elif discovery.exhausted:
        next_index, next_page, complete, stalled = index + 1, 1, index + 1 >= len(templates), False
    elif summary.discovered <= 1:
        # The seed page never parsed, so nothing in the range was verified; skipping
        # ahead would silently drop every listing on these pages.
        next_index, next_page, complete, stalled = index, start, False, True
    elif verified is not None and verified < plan.end_page:
        if start in transient_pages or not transient_pages:
            # Either the page the range starts on is itself failing, or the walk stopped
            # for a reason the source did not report as a temporary outage. Hold.
            next_index, next_page, complete, stalled = index, start, False, True
        else:
            # The chain of forward links broke on a page the source refused to serve
            # today. Its listings are unreachable from this walk, so step past the whole
            # tail and leave each page for recover_pending_pages to seed directly.
            next_index, next_page, complete, stalled = index, plan.end_page + 1, False, False
    else:
        next_index, next_page, complete, stalled = index, plan.end_page + 1, False, False

    skipped_pages: tuple[int, ...] = ()
    moved_forward = next_index == index and next_page > start
    if moved_forward or discovery.exhausted:
        unreachable = transient_pages & set(range(start, plan.end_page + 1))
        if moved_forward and verified is not None and verified < plan.end_page:
            # The pages past the break were never even enqueued by the forward links.
            unreachable |= set(range(verified + 1, plan.end_page + 1))
        skipped_pages = tuple(sorted(unreachable))
        if skipped_pages:
            pending.mark(source.id, index, skipped_pages)

    updated = BackfillCursor(
        source_id=source.id,
        catalogue_index=next_index,
        next_page=next_page,
        complete=complete,
        last_job_id=str(summary.job_id),
        last_failed=summary.failed,
        updated_at=datetime.now(UTC),
    )
    store.save(updated)
    return BackfillRun(
        source_id=source.id,
        catalogue=_catalogue_name(template),
        catalogue_index=index,
        catalogue_count=len(templates),
        plan=plan,
        summary=summary,
        cursor=updated,
        stalled=stalled,
        verified_through=verified,
        skipped_pages=skipped_pages,
    )


async def fetch_catalogue_page(
    source: SourceConfig,
    settings: Settings,
    *,
    catalogue_index: int,
    page: int,
) -> bool:
    """Collect one catalogue page and its listings; False when the page still fails."""
    templates = source.backfill_url_templates
    if not 0 <= catalogue_index < len(templates):
        raise ValueError(f"source {source.id!r} has no catalogue {catalogue_index}")
    plan = BackfillPlan(start_page=page, pages=1)
    discovery = BoundedPagination(
        source,
        first_page=page,
        last_page=page,
        inner=create_page_discovery(source),
    )
    seed_url = SourceUrlPolicy(source).canonicalize(
        templates[catalogue_index].format(page=page), PageType.PAGINATION
    )
    async with _source_lock(settings, source.id):
        summary = await run_crawl(
            source,
            settings,
            seeds=((seed_url, PageType.PAGINATION),),
            discovery=discovery,
            max_items=plan.max_items,
        )
    if summary.blocked:
        return False
    failed_pages = {
        number
        for url in await _failed_urls(settings, summary.job_id)
        if (number := page_number(url)) is not None
    }
    return page not in failed_pages


async def recover_pending_pages(source: SourceConfig, settings: Settings) -> tuple[int, ...]:
    """Refetch the pages an earlier walk skipped; returns the pages now collected."""
    store = PendingPagesStore(settings.backfill_directory)
    pending = store.load(source.id)
    remaining = list(pending.pages)
    recovered: list[int] = []
    for entry in list(remaining):
        ok = await fetch_catalogue_page(
            source, settings, catalogue_index=entry.catalogue_index, page=entry.page
        )
        if not ok:
            continue
        remaining.remove(entry)
        recovered.append(entry.page)
        # Save after every page so an interrupted recovery keeps its progress.
        store.save(pending.model_copy(update={"pages": remaining, "updated_at": datetime.now(UTC)}))
    return tuple(recovered)


async def _failed_urls(settings: Settings, job_id: UUID) -> dict[str, str]:
    """Terminal errors of a finished job, keyed by the URL as it was requested."""
    engine = create_engine(settings)
    try:
        async with engine.connect() as connection:
            rows = (
                await connection.execute(
                    text(
                        """
                        SELECT DISTINCT ON (requested_url)
                            requested_url, error_type, status_code
                        FROM fetch_records
                        WHERE job_id = :job_id
                        ORDER BY requested_url, attempt DESC
                        """
                    ),
                    {"job_id": job_id},
                )
            ).all()
    finally:
        await engine.dispose()
    failed: dict[str, str] = {}
    for requested_url, error_type, status_code in rows:
        if error_type is None and status_code is not None and 200 <= status_code < 300:
            continue
        failed[str(requested_url)] = str(error_type or f"HTTP {status_code}")
    return failed


def _catalogue_name(template: str) -> str:
    path = urlsplit(template.format(page=1)).path.rstrip("/")
    return path.rsplit("/", 1)[-1] or "all"


@asynccontextmanager
async def _source_lock(settings: Settings, source_id: str) -> AsyncIterator[None]:
    """Hold the same advisory lock as the dashboard's daily collection."""
    engine = create_engine(settings)
    key = {"key": f"dashboard-crawl:{source_id}"}
    try:
        async with engine.connect() as connection:
            try:
                acquired = await connection.scalar(
                    text("SELECT pg_try_advisory_lock(hashtext(:key))"), key
                )
                await connection.commit()
                if not acquired:
                    raise BackfillBusyError(
                        f"another collection is already running for source {source_id!r}"
                    )
                try:
                    yield
                finally:
                    await connection.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), key)
                    await connection.commit()
            except BaseException:
                # Session locks must never return to the connection pool after a failed release.
                await connection.invalidate()
                raise
    finally:
        await engine.dispose()
