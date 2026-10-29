import asyncio
from collections import defaultdict
from uuid import UUID

import pytest
from fakeredis.aioredis import FakeRedis

from real_estate_crawler.frontier import (
    PageType,
    QueueProcessor,
    RedisFrontier,
    RetryableWorkError,
    WorkItem,
    WorkStatus,
)

JOB_ID = UUID("00000000-0000-0000-0000-000000000002")


def make_item(name: str) -> WorkItem:
    return WorkItem.create(
        job_id=JOB_ID,
        url=f"https://example.com/properties/{name}",
        page_type=PageType.LISTING,
    )


@pytest.fixture
def frontier(redis_client: FakeRedis) -> RedisFrontier:
    return RedisFrontier(redis_client, JOB_ID, retry_base_seconds=0.01)


async def test_processor_retries_transient_and_dead_letters_permanent_failures(
    frontier: RedisFrontier,
) -> None:
    transient = make_item("transient")
    permanent = make_item("permanent")
    await frontier.enqueue(transient)
    await frontier.enqueue(permanent)
    attempts: defaultdict[str, int] = defaultdict(int)
    terminal: set[str] = set()
    finished = asyncio.Event()

    def mark_terminal(item_id: str) -> None:
        terminal.add(item_id)
        if terminal == {transient.id, permanent.id}:
            finished.set()

    async def handler(item: WorkItem) -> None:
        attempts[item.id] += 1
        if item.id == transient.id and attempts[item.id] == 1:
            raise RetryableWorkError("try again")
        if item.id == permanent.id:
            mark_terminal(item.id)
            raise ValueError("unsupported page")
        mark_terminal(item.id)

    processor = QueueProcessor(frontier, handler, poll_interval_seconds=0.01)
    run_task = asyncio.create_task(processor.run())
    await asyncio.wait_for(finished.wait(), timeout=1)
    processor.stop()
    await asyncio.wait_for(run_task, timeout=1)

    assert attempts[transient.id] == 2
    assert attempts[permanent.id] == 1
    stats = await frontier.stats()
    assert stats.completed == 1
    assert stats.dead == 1


async def test_graceful_stop_finishes_active_work_without_leasing_more(
    frontier: RedisFrontier,
) -> None:
    first = make_item("first")
    second = make_item("second")
    await frontier.enqueue(first)
    await frontier.enqueue(second)
    started = asyncio.Event()
    finish = asyncio.Event()
    processed: list[str] = []

    async def handler(item: WorkItem) -> None:
        processed.append(item.id)
        started.set()
        await finish.wait()

    processor = QueueProcessor(frontier, handler, poll_interval_seconds=0.01)
    run_task = asyncio.create_task(processor.run())
    await asyncio.wait_for(started.wait(), timeout=1)
    processor.stop()
    await asyncio.sleep(0.02)
    assert not run_task.done()

    finish.set()
    await asyncio.wait_for(run_task, timeout=1)

    assert len(processed) == 1
    stats = await frontier.stats()
    assert stats.completed == 1
    assert stats.ready == 1


async def test_cancellation_releases_active_lease(frontier: RedisFrontier) -> None:
    item = make_item("cancelled")
    await frontier.enqueue(item)
    started = asyncio.Event()

    async def handler(work: WorkItem) -> None:
        started.set()
        await asyncio.Event().wait()

    processor = QueueProcessor(frontier, handler, poll_interval_seconds=0.01)
    run_task = asyncio.create_task(processor.run())
    await asyncio.wait_for(started.wait(), timeout=1)
    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run_task

    released = await frontier.get_item(item.id)
    assert released is not None
    assert released.status == WorkStatus.QUEUED
    assert released.attempts == 0
    assert (await frontier.stats()).ready == 1


async def test_run_until_complete_includes_discovered_and_retried_work(
    frontier: RedisFrontier,
) -> None:
    first = make_item("first")
    second = make_item("second")
    await frontier.enqueue(first)
    processed: list[str] = []

    async def handler(item: WorkItem) -> None:
        if item.id == first.id:
            await frontier.enqueue(second)
            if not processed:
                processed.append(item.id)
                raise RetryableWorkError("retry after discovery")
        processed.append(item.id)

    processor = QueueProcessor(frontier, handler, poll_interval_seconds=0.01)
    await asyncio.wait_for(processor.run_until_complete(), timeout=1)

    assert processed.count(first.id) == 2
    assert processed.count(second.id) == 1
    stats = await frontier.stats()
    assert stats.completed == 2
    assert stats.ready == 0
    assert stats.processing == 0


async def test_run_until_complete_returns_for_empty_frontier(frontier: RedisFrontier) -> None:
    processor = QueueProcessor(frontier, handler=_unused_handler, poll_interval_seconds=0.01)

    await asyncio.wait_for(processor.run_until_complete(), timeout=1)


async def _unused_handler(item: WorkItem) -> None:
    raise AssertionError(f"unexpected work item: {item.id}")
