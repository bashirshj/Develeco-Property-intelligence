from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from real_estate_crawler.config import SourceConfig, load_source_configs
from real_estate_crawler.crawling import backfill
from real_estate_crawler.crawling.altia import AltiaDiscovery
from real_estate_crawler.crawling.backfill import (
    BackfillCursor,
    BackfillCursorStore,
    BoundedPagination,
    PendingCataloguePage,
    PendingPagesStore,
    recover_pending_pages,
    run_backfill,
)
from real_estate_crawler.crawling.runner import CrawlSummary
from real_estate_crawler.discovery import page_number
from real_estate_crawler.frontier import PageType, SourceUrlPolicy
from real_estate_crawler.settings import Settings

JOB = UUID("00000000-0000-0000-0000-00000000000b")
NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)


def _source(source_data: dict[str, Any], **updates: object) -> SourceConfig:
    source_data["pagination_url_patterns"] = [
        r"^https://example\.com/properties(?:\?page=[0-9]+)?$"
    ]
    source_data["backfill_url_templates"] = ["https://example.com/properties?page={page}"]
    source_data.update(updates)
    return SourceConfig.model_validate(source_data)


def _content(pages: range, *, listing: bool) -> bytes:
    anchors = "".join(f'<a href="/properties?page={page}">Page {page}</a>' for page in pages)
    home = '<a href="/properties/home">Home</a>' if listing else ""
    return f"{home}{anchors}".encode()


@asynccontextmanager
async def _unlocked(settings: Settings, source_id: str) -> AsyncIterator[None]:
    yield


@pytest.fixture(autouse=True)
def terminal_failures(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Terminal fetch errors a finished job would report, keyed by requested URL."""
    failures: dict[str, str] = {}

    async def fake_failed_urls(settings: Settings, job_id: UUID) -> dict[str, str]:
        return failures

    monkeypatch.setattr(backfill, "_failed_urls", fake_failed_urls)
    return failures


def test_cursor_store_round_trips_and_resets(tmp_path: Path) -> None:
    store = BackfillCursorStore(tmp_path / "backfill")
    cursor = BackfillCursor(
        source_id="example",
        next_page=4,
        last_job_id="job-1",
        last_failed=2,
        updated_at=NOW,
    )

    store.save(cursor)

    assert store.load("example") == cursor
    assert store.load("other") is None
    store.reset("example")
    assert store.load("example") is None
    store.reset("example")


def test_backfill_pagination_stays_inside_the_page_range(source_data: dict[str, Any]) -> None:
    discovery = BoundedPagination(_source(source_data), first_page=3, last_page=6)

    links = discovery.discover(
        url="https://example.com/properties?page=3",
        page_type=PageType.PAGINATION,
        content=_content(range(1, 11), listing=True),
    )

    assert [(link.url, link.page_type) for link in links] == [
        ("https://example.com/properties/home", PageType.LISTING),
        ("https://example.com/properties?page=4", PageType.PAGINATION),
        ("https://example.com/properties?page=5", PageType.PAGINATION),
        ("https://example.com/properties?page=6", PageType.PAGINATION),
    ]
    assert not discovery.exhausted


def test_backfill_pagination_stops_at_the_range_bound(source_data: dict[str, Any]) -> None:
    discovery = BoundedPagination(_source(source_data), first_page=3, last_page=6)

    links = discovery.discover(
        url="https://example.com/properties?page=6",
        page_type=PageType.PAGINATION,
        content=_content(range(1, 11), listing=True),
    )

    assert [link.url for link in links] == ["https://example.com/properties/home"]
    assert not discovery.exhausted


def test_backfill_pagination_survives_a_redirect_to_a_clean_path(
    source_data: dict[str, Any],
) -> None:
    discovery = BoundedPagination(_source(source_data), first_page=5, last_page=8)

    links = discovery.discover(
        url="https://example.com/properties",
        page_type=PageType.PAGINATION,
        content=_content(range(1, 11), listing=True),
    )

    assert [link.url for link in links] == [
        "https://example.com/properties/home",
        "https://example.com/properties?page=6",
        "https://example.com/properties?page=7",
        "https://example.com/properties?page=8",
    ]
    assert not discovery.exhausted


def test_backfill_pagination_detects_the_last_catalogue_page(
    source_data: dict[str, Any],
) -> None:
    discovery = BoundedPagination(_source(source_data), first_page=1, last_page=50)

    links = discovery.discover(
        url="https://example.com/properties?page=9",
        page_type=PageType.PAGINATION,
        content=_content(range(1, 10), listing=True),
    )

    assert [link.url for link in links] == ["https://example.com/properties/home"]
    assert discovery.exhausted


def test_backfill_pagination_detects_an_empty_page(source_data: dict[str, Any]) -> None:
    discovery = BoundedPagination(_source(source_data), first_page=1, last_page=50)

    links = discovery.discover(
        url="https://example.com/properties?page=9",
        page_type=PageType.PAGINATION,
        content=_content(range(10, 15), listing=False),
    )

    assert links == ()
    assert discovery.exhausted


async def test_backfill_seeds_the_resume_page_and_advances_the_cursor(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: Any,
        max_items: int,
    ) -> CrawlSummary:
        calls.update(seeds=seeds, discovery=discovery, max_items=max_items)
        return CrawlSummary(job_id=JOB, discovered=30, completed=28, failed=2)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)
    settings = Settings(backfill_directory=tmp_path)

    run = await run_backfill(_source(source_data), settings, pages=3)

    assert calls["seeds"] == (("https://example.com/properties?page=1", PageType.PAGINATION),)
    assert calls["max_items"] == 460
    assert isinstance(calls["discovery"], BoundedPagination)
    assert run.cursor.catalogue_index == 0
    assert run.cursor.next_page == 4
    assert not run.cursor.complete
    assert BackfillCursorStore(tmp_path).load("example") == run.cursor


async def test_backfill_resumes_from_the_saved_cursor(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    BackfillCursorStore(tmp_path).save(
        BackfillCursor(source_id="example", next_page=7, updated_at=NOW)
    )
    captured: list[tuple[str, PageType]] = []

    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: Any,
        max_items: int,
    ) -> CrawlSummary:
        captured.extend(seeds)
        return CrawlSummary(job_id=JOB, discovered=10, completed=10, failed=0)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=2)

    assert captured == [("https://example.com/properties?page=7", PageType.PAGINATION)]
    assert run.cursor.catalogue_index == 0
    assert run.cursor.next_page == 9


@pytest.mark.parametrize(
    ("source_id", "template"),
    [
        ("cyprus-sothebys", "https://www.cyprus-sothebysrealty.com/property?page={page}"),
        ("dom", "https://dom.com.cy/en/catalog/sale/?page={page}"),
        (
            "altia",
            "https://www.altia.com.cy/properties?main_category=buy"
            "&availability_status%5B%5D=x_available&type%5B%5D=x_apartment"
            "&type%5B%5D=x_house&type%5B%5D=x_plot&type%5B%5D=x_field"
            "&p={page}&view=list",
        ),
    ],
)
def test_shipped_sources_resume_a_backfill(source_id: str, template: str) -> None:
    source = load_source_configs(Path("config/sources"))[source_id]
    assert source.backfill_url_templates == (template,)

    policy = SourceUrlPolicy(source)
    second = policy.canonicalize(template.format(page=2), PageType.PAGINATION)
    third = policy.canonicalize(template.format(page=3), PageType.PAGINATION)

    assert page_number(second) == 2
    assert page_number(third) == 3


def test_backfill_pagination_keeps_the_chunk_open_past_its_bound(
    source_data: dict[str, Any],
) -> None:
    discovery = BoundedPagination(_source(source_data), first_page=1, last_page=2)

    links = discovery.discover(
        url="https://example.com/properties?page=2",
        page_type=PageType.PAGINATION,
        content=_content(range(1, 4), listing=True),
    )

    # Page 3 is the only forward link and falls outside the chunk; the catalogue is
    # not over, so the cursor must advance to page 3 rather than skipping to the end.
    assert [link.url for link in links] == ["https://example.com/properties/home"]
    assert not discovery.exhausted


def test_altia_backfill_reads_the_ajax_catalogue() -> None:
    source = load_source_configs(Path("config/sources"))["altia"]
    policy = SourceUrlPolicy(source)
    discovery = BoundedPagination(source, first_page=1, last_page=2, inner=AltiaDiscovery(source))

    seed = policy.canonicalize(source.backfill_url_templates[0].format(page=1), PageType.PAGINATION)
    links = discovery.discover(
        url=seed,
        page_type=PageType.PAGINATION,
        content=(Path("tests/fixtures/altia/available-page-1.json").read_bytes()),
    )

    listings = [link for link in links if link.page_type == PageType.LISTING]
    paging = [link for link in links if link.page_type == PageType.PAGINATION]
    assert len(listings) == 7
    assert [page_number(link.url) for link in paging] == [2]
    assert not discovery.exhausted

    page_two = policy.canonicalize(
        source.backfill_url_templates[0].format(page=2), PageType.PAGINATION
    )
    links = discovery.discover(
        url=page_two,
        page_type=PageType.PAGINATION,
        content=Path("tests/fixtures/altia/catalogue-page-2.json").read_bytes(),
    )

    assert not [link for link in links if link.page_type == PageType.PAGINATION]
    assert not discovery.exhausted


def test_sothebys_config_backfills_through_the_catalogue() -> None:
    source = load_source_configs(Path("config/sources"))["cyprus-sothebys"]

    discovery = BoundedPagination(source, first_page=26, last_page=40)
    anchors = (
        "".join(
            f'<a href="https://www.cyprus-sothebysrealty.com/property?page={page}">{page}</a>'
            for page in range(20, 46)
        )
        + '<a href="https://www.cyprus-sothebysrealty.com/property/villa-aphrodite-f123">villa</a>'
    )

    links = discovery.discover(
        url="https://www.cyprus-sothebysrealty.com/property?page=26",
        page_type=PageType.PAGINATION,
        content=anchors.encode(),
    )

    assert [link.url for link in links] == [
        "https://www.cyprus-sothebysrealty.com/property/villa-aphrodite-f123",
        *(f"https://www.cyprus-sothebysrealty.com/property?page={page}" for page in range(27, 37)),
    ]
    assert not discovery.exhausted


@pytest.mark.parametrize("catalogue_index", [0, 1, 2])
async def test_complete_catalogue_does_not_fetch_again(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    catalogue_index: int,
) -> None:
    cursor = BackfillCursor(
        source_id="example",
        catalogue_index=catalogue_index,
        next_page=12,
        complete=True,
        updated_at=NOW,
    )
    BackfillCursorStore(tmp_path).save(cursor)

    async def fake_crawl(*args: Any, **kwargs: Any) -> CrawlSummary:
        raise AssertionError("complete backfills must not fetch")

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=5)

    assert run.plan is None
    assert run.summary is None
    assert run.cursor == cursor
    assert BackfillCursorStore(tmp_path).load("example") == cursor


@pytest.mark.parametrize("next_page", [1, 4])
async def test_complete_backfill_resumes_appended_catalogues(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    next_page: int,
) -> None:
    source = _source(
        source_data,
        backfill_url_templates=["https://example.com/properties/plots-of-land?page={page}"],
        pagination_url_patterns=[
            r"^https://example\.com/properties/(?:plots-of-land|apartments|houses)"
            r"(?:\?page=[0-9]+)?$"
        ],
    )
    store = BackfillCursorStore(tmp_path)
    cursor = BackfillCursor(
        source_id=source.id,
        catalogue_index=1,
        next_page=next_page,
        complete=True,
        updated_at=NOW,
    )
    store.save(cursor)
    source = source.model_copy(
        update={
            "backfill_url_templates": (
                *source.backfill_url_templates,
                "https://example.com/properties/apartments?page={page}",
                "https://example.com/properties/houses?page={page}",
            )
        }
    )
    seeds_seen: list[str] = []

    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: BoundedPagination,
        max_items: int,
    ) -> CrawlSummary:
        if not seeds_seen:
            assert store.load(source.id) == cursor
        seeds_seen.append(seeds[0][0])
        discovery.discover(
            url=seeds[0][0],
            page_type=PageType.PAGINATION,
            content=_content(range(0), listing=True),
        )
        return CrawlSummary(job_id=JOB, discovered=2, completed=2, failed=0)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)
    settings = Settings(backfill_directory=tmp_path)

    apartments = await run_backfill(source, settings, pages=2)
    houses = await run_backfill(source, settings, pages=2)
    complete = await run_backfill(source, settings, pages=2)

    assert apartments.catalogue_index == 1
    assert apartments.plan is not None
    assert apartments.plan.start_page == next_page
    assert (apartments.cursor.catalogue_index, apartments.cursor.next_page) == (2, 1)
    assert not apartments.cursor.complete
    assert houses.catalogue_index == 2
    assert houses.cursor.catalogue_index == 3
    assert houses.cursor.complete
    assert seeds_seen == [
        f"https://example.com/properties/apartments?page={next_page}",
        "https://example.com/properties/houses?page=1",
    ]
    assert complete.plan is None
    assert complete.summary is None
    assert complete.cursor == houses.cursor
    assert store.load(source.id) == houses.cursor


async def test_blocked_source_keeps_the_cursor(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_crawl(*args: Any, **kwargs: Any) -> CrawlSummary:
        return CrawlSummary(job_id=JOB, discovered=12, completed=4, failed=8, blocked=True)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=3)

    assert run.cursor.next_page == 1
    assert not run.cursor.complete


async def test_unfetched_catalogue_page_keeps_the_cursor(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_crawl(*args: Any, **kwargs: Any) -> CrawlSummary:
        # Only the seed URL was queued, and it never parsed.
        return CrawlSummary(job_id=JOB, discovered=1, completed=0, failed=1)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=2)

    assert run.stalled
    assert run.cursor.next_page == 1
    assert not run.cursor.complete
    assert BackfillCursorStore(tmp_path).load("example") == run.cursor


async def test_backfill_holds_the_cursor_when_the_walk_stops_early(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: BoundedPagination,
        max_items: int,
    ) -> CrawlSummary:
        # Page 2 was reached, but the walk then stopped well before the chunk end.
        discovery.discover(
            url=seeds[0][0],
            page_type=PageType.PAGINATION,
            content=_content(range(1, 3), listing=True),
        )
        return CrawlSummary(job_id=JOB, discovered=6, completed=5, failed=1)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=5)

    assert run.stalled
    assert run.verified_through == 1
    assert run.cursor.next_page == 1
    assert not run.cursor.complete


async def test_backfill_walks_past_a_page_the_source_failed_to_serve(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    terminal_failures: dict[str, str],
) -> None:
    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: BoundedPagination,
        max_items: int,
    ) -> CrawlSummary:
        # Pages 1-3 served listings, then the forward link to page 4 died with a source
        # outage, so pages 4 and 5 of this chunk were never reached.
        for page in (1, 2, 3):
            discovery.discover(
                url=f"https://example.com/properties?page={page}",
                page_type=PageType.PAGINATION,
                content=_content(range(page, page + 2), listing=True),
            )
        terminal_failures["https://example.com/properties?page=4"] = "RetryableFetchError"
        terminal_failures["https://example.com/properties/flat-1"] = "RetryableFetchError"
        return CrawlSummary(job_id=JOB, discovered=9, completed=6, failed=3)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=5)

    assert not run.stalled
    assert run.verified_through == 3
    assert run.skipped_pages == (4, 5)
    assert run.cursor.next_page == 6
    assert PendingPagesStore(tmp_path).load("example").pages == [
        PendingCataloguePage(catalogue_index=0, page=4),
        PendingCataloguePage(catalogue_index=0, page=5),
    ]


async def test_backfill_holds_when_the_seed_page_itself_is_failing(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    terminal_failures: dict[str, str],
) -> None:
    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: BoundedPagination,
        max_items: int,
    ) -> CrawlSummary:
        for page in (1, 2, 3):
            discovery.discover(
                url=f"https://example.com/properties?page={page}",
                page_type=PageType.PAGINATION,
                content=_content(range(page, page + 2), listing=True),
            )
        terminal_failures["https://example.com/properties?page=1"] = "RetryableFetchError"
        terminal_failures["https://example.com/properties?page=4"] = "RetryableFetchError"
        return CrawlSummary(job_id=JOB, discovered=9, completed=6, failed=3)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=5)

    assert run.stalled
    assert not run.skipped_pages
    assert run.cursor.next_page == 1
    assert PendingPagesStore(tmp_path).load("example").pages == []


async def test_backfill_holds_when_the_break_is_not_a_source_outage(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    terminal_failures: dict[str, str],
) -> None:
    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: BoundedPagination,
        max_items: int,
    ) -> CrawlSummary:
        discovery.discover(
            url="https://example.com/properties?page=1",
            page_type=PageType.PAGINATION,
            content=_content(range(1, 3), listing=True),
        )
        terminal_failures["https://example.com/properties?page=2"] = "FetchError"
        return CrawlSummary(job_id=JOB, discovered=6, completed=5, failed=1)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=5)

    # An unsuccessful status is not proof of a temporary outage; skipping would drop
    # every listing on the unfetched pages for good.
    assert run.stalled
    assert run.cursor.next_page == 1


async def test_recover_pending_pages_refetches_each_gap(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    terminal_failures: dict[str, str],
) -> None:
    store = PendingPagesStore(tmp_path)
    store.mark("example", 0, (4, 5))
    seeds_seen: list[str] = []

    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: BoundedPagination,
        max_items: int,
    ) -> CrawlSummary:
        seeds_seen.append(seeds[0][0])
        if seeds[0][0].endswith("page=4"):
            terminal_failures[seeds[0][0]] = "RetryableFetchError"
        return CrawlSummary(job_id=JOB, discovered=30, completed=30, failed=1)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    recovered = await recover_pending_pages(
        _source(source_data), Settings(backfill_directory=tmp_path)
    )

    assert recovered == (5,)
    assert seeds_seen == [
        "https://example.com/properties?page=4",
        "https://example.com/properties?page=5",
    ]
    assert store.load("example").pages == [PendingCataloguePage(catalogue_index=0, page=4)]


async def test_backfill_advances_through_catalogues(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source(
        source_data,
        backfill_url_templates=[
            "https://example.com/properties?page={page}",
            "https://example.com/properties/homes?page={page}",
        ],
        pagination_url_patterns=[r"^https://example\.com/properties(?:/homes)?(?:\?page=[0-9]+)?$"],
    )
    seeds_seen: list[str] = []

    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: BoundedPagination,
        max_items: int,
    ) -> CrawlSummary:
        seeds_seen.append(seeds[0][0])
        discovery.discover(
            url=seeds[0][0],
            page_type=PageType.PAGINATION,
            content=_content(range(1, 2), listing=True),
        )
        return CrawlSummary(job_id=JOB, discovered=2, completed=2, failed=0)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)
    settings = Settings(backfill_directory=tmp_path)

    first = await run_backfill(source, settings, pages=2)
    second = await run_backfill(source, settings, pages=2)

    assert first.catalogue == "properties"
    assert (first.cursor.catalogue_index, first.cursor.next_page) == (1, 1)
    assert not first.cursor.complete
    assert second.catalogue == "homes"
    assert seeds_seen == [
        "https://example.com/properties?page=1",
        "https://example.com/properties/homes?page=1",
    ]
    assert second.cursor.complete


async def test_exhausted_catalogue_marks_the_cursor_complete(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_crawl(
        source: SourceConfig,
        settings: Settings,
        *,
        seeds: Any,
        discovery: BoundedPagination,
        max_items: int,
    ) -> CrawlSummary:
        discovery.discover(
            url=seeds[0][0],
            page_type=PageType.PAGINATION,
            content=_content(range(1, 2), listing=True),
        )
        return CrawlSummary(job_id=JOB, discovered=4, completed=4, failed=0)

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=3)

    assert run.catalogue == "properties"
    assert run.cursor.catalogue_index == 1
    assert run.cursor.next_page == 1
    assert run.cursor.complete
