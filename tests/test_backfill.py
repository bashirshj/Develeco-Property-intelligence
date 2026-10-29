from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling import backfill
from real_estate_crawler.crawling.backfill import (
    BackfillCursor,
    BackfillCursorStore,
    BoundedPagination,
    run_backfill,
)
from real_estate_crawler.crawling.runner import CrawlSummary
from real_estate_crawler.frontier import PageType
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


async def test_complete_catalogue_does_not_fetch_again(
    tmp_path: Path,
    source_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    BackfillCursorStore(tmp_path).save(
        BackfillCursor(source_id="example", next_page=12, complete=True, updated_at=NOW)
    )

    async def fake_crawl(*args: Any, **kwargs: Any) -> CrawlSummary:
        raise AssertionError("complete backfills must not fetch")

    monkeypatch.setattr(backfill, "run_crawl", fake_crawl)
    monkeypatch.setattr(backfill, "_source_lock", _unlocked)

    run = await run_backfill(_source(source_data), Settings(backfill_directory=tmp_path), pages=5)

    assert run.summary is None
    assert run.cursor.next_page == 12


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
