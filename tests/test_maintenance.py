from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling import maintenance
from real_estate_crawler.crawling.backfill import (
    BackfillBusyError,
    BackfillCursor,
    BackfillCursorStore,
    BackfillPlan,
    BackfillRun,
)
from real_estate_crawler.crawling.maintenance import (
    MaintenanceStateStore,
    maintain_sources,
)
from real_estate_crawler.crawling.runner import CrawlSummary
from real_estate_crawler.settings import Settings


def _source(source_id: str = "index-cy", *, backfill: bool = True) -> SourceConfig:
    return SourceConfig.model_validate(
        {
            "id": source_id,
            "enabled": True,
            "allowed_hosts": ["index.cy"],
            "seed_urls": ["https://index.cy/for-sale/plots-of-land/"],
            "listing_url_patterns": [r"https://index\.cy/sale/[0-9]+-[a-z-]+/"],
            "backfill_url_templates": (
                ["https://index.cy/for-sale/plots-of-land/?pg={page}"] if backfill else []
            ),
            "enabled_parsers": ["index_cy"],
            "required_fields": ["source_listing_id"],
        }
    )


def _summary(*, blocked: bool = False, completed: int = 4) -> CrawlSummary:
    return CrawlSummary(
        job_id=uuid4(), discovered=6, completed=completed, failed=0, blocked=blocked
    )


def _backfill_run(source_id: str, summary: CrawlSummary) -> BackfillRun:
    return BackfillRun(
        source_id=source_id,
        catalogue="plots-of-land",
        catalogue_index=0,
        catalogue_count=1,
        plan=BackfillPlan(start_page=1, pages=5),
        summary=summary,
        cursor=BackfillCursor(source_id=source_id, next_page=6, updated_at=datetime.now(UTC)),
    )


@asynccontextmanager
async def _unlocked(settings: Settings, source_id: str):
    yield


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(backfill_directory=tmp_path)


@pytest.fixture(autouse=True)
def _no_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(maintenance, "_source_lock", _unlocked)


def _patch_backfill(monkeypatch: pytest.MonkeyPatch, summary: CrawlSummary) -> list[str]:
    calls: list[str] = []

    async def fake(source, settings, *, pages, **kwargs):
        calls.append(source.id)
        return _backfill_run(source.id, summary)

    monkeypatch.setattr(maintenance, "run_backfill", fake)
    return calls


def _patch_crawl(monkeypatch: pytest.MonkeyPatch, summary: CrawlSummary) -> list[str]:
    calls: list[str] = []

    async def fake(source, settings):
        calls.append(source.id)
        return summary

    monkeypatch.setattr(maintenance, "run_crawl", fake)
    return calls


@pytest.mark.asyncio
async def test_incomplete_backfill_runs_before_delta_crawl(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    backfills = _patch_backfill(monkeypatch, _summary())
    crawls = _patch_crawl(monkeypatch, _summary())
    outcomes = await maintain_sources([_source()], settings)
    assert backfills == ["index-cy"]
    assert crawls == []
    assert outcomes[0].mode == "backfill"
    assert outcomes[0].completed == 4
    assert "next page 6" in outcomes[0].detail


@pytest.mark.asyncio
@pytest.mark.parametrize("catalogue_index", [0, 1, 2])
async def test_completed_backfill_switches_to_delta_crawl(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, catalogue_index: int
) -> None:
    BackfillCursorStore(settings.backfill_directory).save(
        BackfillCursor(
            source_id="index-cy",
            catalogue_index=catalogue_index,
            complete=True,
            updated_at=datetime.now(UTC),
        )
    )
    backfills = _patch_backfill(monkeypatch, _summary())
    crawls = _patch_crawl(monkeypatch, _summary())
    outcomes = await maintain_sources([_source()], settings)
    assert backfills == []
    assert crawls == ["index-cy"]
    assert outcomes[0].mode == "crawl"


@pytest.mark.asyncio
async def test_completed_backfill_with_appended_catalogues_runs_before_delta_crawl(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    source = _source()
    source = source.model_copy(
        update={
            "backfill_url_templates": (
                *source.backfill_url_templates,
                "https://index.cy/for-sale/apartments/?pg={page}",
                "https://index.cy/for-sale/houses/?pg={page}",
            )
        }
    )
    cursor = BackfillCursor(
        source_id=source.id,
        catalogue_index=1,
        next_page=1,
        complete=True,
        updated_at=datetime.now(UTC),
    )
    store = BackfillCursorStore(settings.backfill_directory)
    store.save(cursor)
    backfills = _patch_backfill(monkeypatch, _summary())
    crawls = _patch_crawl(monkeypatch, _summary())

    outcomes = await maintain_sources([source], settings)

    assert backfills == ["index-cy"]
    assert crawls == []
    assert outcomes[0].mode == "backfill"
    assert store.load(source.id) == cursor


@pytest.mark.asyncio
async def test_source_without_backfill_templates_always_delta_crawls(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    crawls = _patch_crawl(monkeypatch, _summary())
    outcomes = await maintain_sources([_source(backfill=False)], settings)
    assert crawls == ["index-cy"]
    assert outcomes[0].mode == "crawl"


@pytest.mark.asyncio
async def test_blocked_source_cools_down_and_is_not_rerequested(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    backfills = _patch_backfill(monkeypatch, _summary(blocked=True, completed=0))
    outcomes = await maintain_sources([_source()], settings, cooldown_hours=6)
    assert "blocked" in outcomes[0].detail
    assert backfills == ["index-cy"]

    async def unexpected(*args, **kwargs):
        raise AssertionError("a blocked source must not be requested during cooldown")

    monkeypatch.setattr(maintenance, "run_backfill", unexpected)
    monkeypatch.setattr(maintenance, "run_crawl", unexpected)
    cooled = await maintain_sources([_source()], settings)
    assert cooled[0].mode == "cooldown"
    assert cooled[0].completed == 0


@pytest.mark.asyncio
async def test_successful_run_clears_previous_block(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    _patch_backfill(monkeypatch, _summary())
    store = MaintenanceStateStore(settings.backfill_directory / "maintenance-state.json")
    store.block("index-cy", datetime.now(UTC) - timedelta(minutes=1), "challenge")
    assert store.blocked_until("index-cy", datetime.now(UTC)) is None
    outcomes = await maintain_sources([_source()], settings)
    assert outcomes[0].mode == "backfill"
    assert store.blocked_until("index-cy", datetime.now(UTC)) is None


@pytest.mark.asyncio
async def test_busy_and_failed_sources_do_not_stop_the_pass(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    async def busy(source, settings, *, pages, **kwargs):
        if source.id == "index-cy":
            raise BackfillBusyError("locked")
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(maintenance, "run_backfill", busy)
    outcomes = await maintain_sources([_source("index-cy"), _source("dom")], settings)
    assert [outcome.mode for outcome in outcomes] == ["busy", "error"]
    assert "database unavailable" in outcomes[1].detail
