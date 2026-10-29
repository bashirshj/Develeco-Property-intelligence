import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.db import create_engine, create_session_factory
from real_estate_crawler.settings import Settings
from real_estate_crawler.web import jobs


async def test_unknown_and_disabled_sources_never_acquire_connections() -> None:
    engine = MagicMock()
    manager = jobs.CrawlManager(Settings(), engine, MagicMock())
    source = next(iter(manager.sources.values()))
    manager.sources = {source.id: source.model_copy(update={"enabled": False})}
    for source_id in ("missing", source.id):
        with pytest.raises(ValueError, match="not enabled"):
            await manager.submit(source_id)
    engine.connect.assert_not_called()


async def test_daily_schedule_only_submits_due_enabled_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 10, 29, 12, tzinfo=UTC)
    clock = MagicMock(spec=datetime)
    clock.now.return_value = now
    monkeypatch.setattr(jobs, "datetime", clock)
    sessions = MagicMock()
    session = AsyncMock()
    sessions.return_value.__aenter__ = AsyncMock(return_value=session)
    sessions.return_value.__aexit__ = AsyncMock(return_value=None)
    session.scalar.side_effect = [
        None,
        now - timedelta(hours=23),
        now - timedelta(hours=24),
        now - timedelta(hours=25),
    ]
    manager = jobs.CrawlManager(Settings(), MagicMock(), sessions)
    source = manager.sources["bazaraki"]
    assert source.enabled
    assert source.crawl_interval_minutes == 1440
    manager.sources = {
        name: source.model_copy(update={"id": name, "enabled": name != "disabled"})
        for name in ("new", "recent", "due", "overdue", "disabled")
    }
    submit = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "submit", submit)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await manager.schedule()
    assert [call.args[0] for call in submit.call_args_list] == ["new", "due", "overdue"]
    assert session.scalar.await_count == 4


async def test_manual_collection_can_run_before_daily_schedule_is_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions = MagicMock()
    session = AsyncMock()
    sessions.return_value.__aenter__ = AsyncMock(return_value=session)
    sessions.return_value.__aexit__ = AsyncMock(return_value=None)
    session.scalar.return_value = datetime.now(UTC) - timedelta(hours=1)
    engine = MagicMock()
    connection = AsyncMock()
    connection.scalar.return_value = True
    engine.connect.return_value.__aenter__ = AsyncMock(return_value=connection)
    engine.connect.return_value.__aexit__ = AsyncMock(return_value=None)
    manager = jobs.CrawlManager(Settings(), engine, sessions)
    source = manager.sources["bazaraki"]
    manager.sources = {source.id: source}
    finish = asyncio.Event()

    async def fake_crawl(config: SourceConfig, settings: Settings) -> None:
        await finish.wait()

    monkeypatch.setattr(jobs, "run_crawl", fake_crawl)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    try:
        with pytest.raises(asyncio.CancelledError):
            await manager.schedule()
        engine.connect.assert_not_called()
        assert await manager.submit(source.id)
        running = manager.tasks[source.id]
        assert not await manager.submit(source.id)
        finish.set()
        await asyncio.wait_for(running, timeout=5)
        assert source.id not in manager.tasks
        session.scalar.assert_awaited_once()
        connection.invalidate.assert_not_awaited()
    finally:
        await manager.close()


@pytest.mark.skipif(
    os.environ.get("CRAWLER_RUN_DB_TESTS") != "1", reason="requires local PostgreSQL"
)
@pytest.mark.parametrize("ending", ["complete", "fail", "cancel"])
async def test_real_collection_lock_blocks_duplicates_and_releases(
    ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings()
    engine = create_engine(settings)
    sessions = create_session_factory(engine)
    first = jobs.CrawlManager(settings, engine, sessions)
    second = jobs.CrawlManager(settings, engine, sessions)
    source = next(iter(first.sources.values())).model_copy(
        update={"id": "lock-test-" + uuid4().hex, "enabled": True}
    )
    first.sources = second.sources = {source.id: source}
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def fake_crawl(config: SourceConfig, current_settings: Settings) -> None:
        entered.set()
        await finish.wait()
        if ending == "fail":
            raise RuntimeError("test crawl failed")

    monkeypatch.setattr(jobs, "run_crawl", fake_crawl)
    try:
        assert await first.submit(source.id)
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert not await first.submit(source.id)
        assert not await second.submit(source.id)
        running = first.tasks[source.id]
        if ending == "cancel":
            await first.close()
            assert running.cancelled()
        else:
            finish.set()
            await asyncio.wait_for(running, timeout=5)
        assert source.id not in first.tasks
        assert await second.submit(source.id)
    finally:
        await first.close()
        await second.close()
        await engine.dispose()
