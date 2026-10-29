import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import and_, case, exists, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.catalogue import CatalogueCard, parse_bazaraki_catalogue
from real_estate_crawler.crawling.handler import Fetcher, ListingStore
from real_estate_crawler.db.models import CrawlJob, ListingFreshness, ListingRecord
from real_estate_crawler.fetching import FetchResult, RetryableFetchError
from real_estate_crawler.frontier import PageType, SourceUrlPolicy, WorkItem
from real_estate_crawler.parsing import ParserPipeline
from real_estate_crawler.parsing.models import ParseIssue
from real_estate_crawler.parsing.quality import (
    ParseQualityStore,
    is_excluded,
    parse_with_quality,
    record_parse,
)

logger = logging.getLogger(__name__)

_CATEGORIES = {
    "apartments-flats": "Apartments, flats",
    "houses": "Houses",
    "prefabricated-houses": "Prefabricated houses",
    "plots-of-land": "Plots of land",
}


def inactive_listing() -> ColumnElement[bool]:
    return exists().where(
        ListingFreshness.source_id == ListingRecord.source_id,
        ListingFreshness.source_listing_id == ListingRecord.source_listing_id,
        ListingFreshness.inactive_at.is_not(None),
        ListingFreshness.inactive_at >= ListingRecord.last_seen_at,
    )


@dataclass(frozen=True)
class DetailState:
    fingerprint: str | None
    last_fetched_at: datetime | None
    inactive: bool

    def needs_fetch(self, card: CatalogueCard, now: datetime, interval: int) -> bool:
        return (
            self.inactive
            or self.fingerprint != card.fingerprint
            or self.last_fetched_at is None
            or self.last_fetched_at + timedelta(minutes=interval) <= now
        )


class FreshnessStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], source: SourceConfig) -> None:
        self.sessions = sessions
        self.source = source
        self.scope = sha256("\n".join(sorted(source.backfill_url_templates)).encode()).hexdigest()

    async def enroll(self) -> None:
        from urllib.parse import urlsplit

        categories = [
            _CATEGORIES[urlsplit(template).path.rstrip("/").rsplit("/", 1)[-1]]
            for template in self.source.backfill_url_templates
        ]
        category = func.trim(
            func.regexp_replace(ListingRecord.source_payload["category"].astext, r"^.*>", "")
        )
        statement = (
            insert(ListingFreshness)
            .from_select(
                ["source_id", "source_listing_id", "scope_key"],
                select(
                    ListingRecord.source_id, ListingRecord.source_listing_id, literal(self.scope)
                ).where(ListingRecord.source_id == self.source.id, category.in_(categories)),
            )
            .on_conflict_do_nothing()
        )
        async with self.sessions() as session:
            await session.execute(statement)
            await session.commit()

    async def sight(
        self, cards: tuple[CatalogueCard, ...], observed_at: datetime
    ) -> dict[str, DetailState]:
        if not cards:
            return {}
        ids = [card.listing_id for card in cards]
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(
                        ListingFreshness.source_listing_id,
                        ListingFreshness.fingerprint,
                        ListingRecord.last_seen_at,
                        ListingFreshness.inactive_at,
                    )
                    .outerjoin(
                        ListingRecord,
                        and_(
                            ListingRecord.source_id == ListingFreshness.source_id,
                            ListingRecord.source_listing_id == ListingFreshness.source_listing_id,
                        ),
                    )
                    .where(
                        ListingFreshness.source_id == self.source.id,
                        ListingFreshness.source_listing_id.in_(ids),
                        ListingFreshness.scope_key == self.scope,
                    )
                )
            ).all()
            states = {
                row.source_listing_id: DetailState(
                    row.fingerprint, row.last_seen_at, row.inactive_at is not None
                )
                for row in rows
            }
            statement = insert(ListingFreshness).values(
                [
                    {
                        "source_id": self.source.id,
                        "source_listing_id": card.listing_id,
                        "scope_key": self.scope,
                        "catalogue_seen_at": observed_at,
                    }
                    for card in cards
                ]
            )
            statement = statement.on_conflict_do_update(
                index_elements=["source_id", "source_listing_id"],
                set_={
                    "scope_key": self.scope,
                    "catalogue_seen_at": observed_at,
                    "missing_since": None,
                    "missing_sweeps": 0,
                    "last_missing_job_id": None,
                    "inactive_at": None,
                },
                where=and_(
                    or_(
                        ListingFreshness.catalogue_seen_at.is_(None),
                        ListingFreshness.catalogue_seen_at < observed_at,
                    ),
                    or_(
                        ListingFreshness.missing_since.is_(None),
                        ListingFreshness.missing_since < observed_at,
                    ),
                    ~exists().where(
                        CrawlJob.id == ListingFreshness.last_missing_job_id,
                        CrawlJob.finished_at >= observed_at,
                    ),
                ),
            )
            await session.execute(statement)
            await session.commit()
        return {
            card.listing_id: states.get(card.listing_id, DetailState(None, None, False))
            for card in cards
        }

    async def verified(self, card: CatalogueCard, fetched_at: datetime) -> None:
        async with self.sessions() as session:
            await session.execute(
                update(ListingFreshness)
                .where(
                    ListingFreshness.source_id == self.source.id,
                    ListingFreshness.source_listing_id == card.listing_id,
                    ListingFreshness.scope_key == self.scope,
                    or_(
                        ListingFreshness.detail_verified_at.is_(None),
                        ListingFreshness.detail_verified_at <= fetched_at,
                    ),
                )
                .values(fingerprint=card.fingerprint, detail_verified_at=fetched_at)
            )
            await session.commit()

    async def finish(
        self,
        *,
        job_id: UUID,
        started_at: datetime,
        finished_at: datetime,
        completed: int = 0,
        discovered: int = 0,
    ) -> int:
        cutoff = finished_at - timedelta(days=self.source.delist_after_days)
        newer_detail = exists().where(
            ListingRecord.source_id == ListingFreshness.source_id,
            ListingRecord.source_listing_id == ListingFreshness.source_listing_id,
            ListingRecord.last_seen_at >= started_at,
        )
        async with self.sessions() as session:
            job = await session.get(CrawlJob, job_id, with_for_update=True)
            if (
                job is None
                or job.source_id != self.source.id
                or job.status not in {"running", "completed"}
            ):
                raise ValueError("only a successful catalogue job can finalize absences")
            await session.execute(
                update(ListingFreshness)
                .where(
                    ListingFreshness.source_id == self.source.id,
                    ListingFreshness.scope_key == self.scope,
                    ListingFreshness.missing_since.is_not(None),
                    exists().where(
                        ListingRecord.source_id == ListingFreshness.source_id,
                        ListingRecord.source_listing_id == ListingFreshness.source_listing_id,
                        ListingRecord.last_seen_at >= ListingFreshness.missing_since,
                    ),
                )
                .values(
                    missing_since=None,
                    missing_sweeps=0,
                    inactive_at=None,
                    last_missing_job_id=None,
                )
            )
            changed = await session.scalars(
                update(ListingFreshness)
                .where(
                    ListingFreshness.source_id == self.source.id,
                    ListingFreshness.scope_key == self.scope,
                    or_(
                        ListingFreshness.catalogue_seen_at.is_(None),
                        ListingFreshness.catalogue_seen_at < started_at,
                    ),
                    ListingFreshness.last_missing_job_id.is_distinct_from(job_id),
                    ~exists().where(
                        CrawlJob.id == ListingFreshness.last_missing_job_id,
                        CrawlJob.finished_at >= finished_at,
                    ),
                    ~newer_detail,
                )
                .values(
                    missing_since=func.coalesce(ListingFreshness.missing_since, finished_at),
                    missing_sweeps=ListingFreshness.missing_sweeps + 1,
                    last_missing_job_id=job_id,
                    inactive_at=case(
                        (
                            and_(
                                ListingFreshness.missing_since <= cutoff,
                                ListingFreshness.missing_sweeps >= 1,
                                ListingFreshness.inactive_at.is_(None),
                            ),
                            finished_at,
                        ),
                        else_=ListingFreshness.inactive_at,
                    ),
                )
                .returning(ListingFreshness.inactive_at)
            )
            inactive = sum(value == finished_at for value in changed)
            if job.status == "running":
                job.status = "completed"
                job.finished_at = finished_at
                job.urls_discovered = discovered
                job.urls_completed = completed
                job.urls_failed = 0
                job.error_summary = None
            await session.commit()
            return inactive


class CatalogueCollector:
    def __init__(
        self,
        *,
        source: SourceConfig,
        job_id: UUID,
        fetcher: Fetcher,
        parser: ParserPipeline,
        listings: ListingStore,
        freshness: FreshnessStore,
        quality: ParseQualityStore | None = None,
    ) -> None:
        self.quality = quality
        self.source = source
        self.job_id = job_id
        self.fetcher = fetcher
        self.parser = parser
        self.listings = listings
        self.freshness = freshness
        self.completed = 0
        self.discovered = 0
        self.skipped = 0
        self.inactive = 0
        self.policy = SourceUrlPolicy(source)

    async def _fetch(self, url: str, page_type: PageType) -> FetchResult:
        if self.discovered >= self.source.max_urls_per_crawl:
            raise ValueError("catalogue sweep hit the URL budget; absence not evaluated")
        item = WorkItem.create(job_id=self.job_id, url=url, page_type=page_type)
        self.discovered += 1
        for attempt in range(1, item.max_attempts + 1):
            try:
                return await self.fetcher.fetch(item.model_copy(update={"attempts": attempt}))
            except RetryableFetchError as exc:
                if attempt == item.max_attempts:
                    raise
                await asyncio.sleep(max(2**attempt, exc.retry_after_seconds or 0))
        raise AssertionError("unreachable")

    async def run(self) -> None:
        started_at = datetime.now(UTC)
        await self.freshness.enroll()
        seen: dict[str, str] = {}
        pending: dict[str, CatalogueCard] = {}
        pages_read = 0
        coverage_error: str | None = None
        for template in self.source.backfill_url_templates:
            page = 1
            previous_ids: set[str] | None = None
            category_ids: set[str] = set()
            expected_count: int | None = None
            while True:
                if pages_read >= self.source.max_catalogue_pages:
                    raise ValueError("catalogue sweep hit the page budget; absence not evaluated")
                url = self.policy.canonicalize(template.format(page=page), PageType.PAGINATION)
                fetched = await self._fetch(url, PageType.PAGINATION)
                if self.policy.canonicalize(fetched.metadata.final_url, PageType.PAGINATION) != url:
                    raise ValueError("catalogue redirected; absence not evaluated")
                catalogue = parse_bazaraki_catalogue(fetched.content, url=url, source=self.source)
                if catalogue.page != page:
                    raise ValueError("catalogue returned the wrong page; absence not evaluated")
                ids = {card.listing_id for card in catalogue.cards}
                if ids and ids == previous_ids:
                    raise ValueError("catalogue repeated a page; absence not evaluated")
                previous_ids = ids
                if category_ids.intersection(ids):
                    coverage_error = "catalogue pages overlap; absence not evaluated"
                if expected_count is not None and catalogue.count != expected_count:
                    coverage_error = "catalogue count changed; absence not evaluated"
                expected_count = catalogue.count
                category_ids.update(ids)
                states = await self.freshness.sight(catalogue.cards, fetched.metadata.fetched_at)
                self.completed += 1
                pages_read += 1
                for card in catalogue.cards:
                    previous = seen.get(card.listing_id)
                    if previous == card.fingerprint:
                        continue
                    seen[card.listing_id] = card.fingerprint
                    state = states[card.listing_id]
                    if not state.needs_fetch(
                        card, fetched.metadata.fetched_at, self.source.recrawl_interval_minutes
                    ):
                        self.skipped += 1
                        continue
                    pending[card.listing_id] = card
                logger.info(
                    "Catalogue page %s: %s fetched, %s unchanged", url, self.completed, self.skipped
                )
                if page >= catalogue.total_pages:
                    if len(category_ids) != expected_count:
                        coverage_error = "catalogue coverage incomplete; absence not evaluated"
                    break
                page += 1
        for card in pending.values():
            detail = await self._fetch(card.url, PageType.LISTING)
            self.policy.canonicalize(detail.metadata.final_url, PageType.LISTING)
            result = await parse_with_quality(self.parser, detail, self.quality)
            if result.listing is None or any(
                issue.code == "required_field_missing" for issue in result.issues
            ):
                await record_parse(
                    self.quality, detail, result, "excluded" if is_excluded(result) else "rejected"
                )
                raise ValueError(f"could not parse listing {card.listing_id}")
            listing = result.listing
            if listing.source_id != self.source.id or listing.source_listing_id != card.listing_id:
                await record_parse(
                    self.quality,
                    detail,
                    result,
                    "rejected",
                    issue=ParseIssue(
                        "identity", "source_identity_mismatch", "Detail differs from card"
                    ),
                )
                raise ValueError("detail listing does not match catalogue card")
            try:
                self.policy.canonicalize(str(listing.canonical_url), PageType.LISTING)
            except ValueError:
                await record_parse(
                    self.quality,
                    detail,
                    result,
                    "rejected",
                    issue=ParseIssue(
                        "canonical_url", "invalid_canonical_url", "URL outside source policy"
                    ),
                )
                raise
            await record_parse(self.quality, detail, result, "accepted")
            await self.listings.save(
                listing, fetch_id=detail.metadata.id, observed_at=detail.metadata.fetched_at
            )
            await self.freshness.verified(card, detail.metadata.fetched_at)
            self.completed += 1
        if coverage_error is not None:
            raise ValueError(coverage_error)
        self.inactive = await self.freshness.finish(
            job_id=self.job_id,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            completed=self.completed,
            discovered=self.discovered,
        )
        logger.info(
            "Complete catalogue sweep: %s fetched, %s unchanged, %s newly inactive",
            self.completed,
            self.skipped,
            self.inactive,
        )
