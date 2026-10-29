import asyncio
from uuid import UUID

import pytest
from conftest import FakeClock
from fakeredis.aioredis import FakeRedis

from real_estate_crawler.frontier import (
    LeaseLostError,
    PageType,
    RedisFrontier,
    WorkItem,
    WorkStatus,
)

JOB_ID = UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture
def frontier(redis_client: FakeRedis, clock: FakeClock) -> RedisFrontier:
    return RedisFrontier(
        redis_client,
        JOB_ID,
        lease_seconds=30,
        retry_base_seconds=2,
        retry_cap_seconds=20,
        clock=clock,
    )


def make_item(
    *, max_attempts: int = 3, url: str = "https://example.com/properties/home"
) -> WorkItem:
    return WorkItem.create(
        job_id=JOB_ID,
        url=url,
        page_type=PageType.LISTING,
        max_attempts=max_attempts,
    )


async def test_enqueue_is_idempotent(frontier: RedisFrontier) -> None:
    item = make_item()

    assert await frontier.enqueue(item)
    assert not await frontier.enqueue(item)
    assert (await frontier.stats()).ready == 1


async def test_url_budget_is_atomic_and_retries_do_not_consume_slots(
    redis_client: FakeRedis, clock: FakeClock
) -> None:
    frontier = RedisFrontier(redis_client, JOB_ID, max_items=3, clock=clock)
    accepted = await asyncio.gather(
        *(frontier.enqueue(make_item(url=f"https://example.com/properties/{i}")) for i in range(20))
    )
    assert sum(accepted) == 3
    assert (await frontier.stats()).ready == 3
    lease = await frontier.lease()
    assert lease is not None
    assert not await frontier.enqueue(lease.item)
    assert await frontier.fail(lease, "temporary", retryable=True)
    clock.advance(2)
    for _ in range(3):
        retry = await frontier.lease()
        assert retry is not None
        await frontier.acknowledge(retry)
    assert (await frontier.stats()).completed == 3
    assert not await frontier.enqueue(make_item(url="https://example.com/properties/new"))


async def test_acknowledge_is_idempotent(frontier: RedisFrontier) -> None:
    item = make_item()
    await frontier.enqueue(item)
    lease = await frontier.lease()

    assert lease is not None
    assert lease.item.attempts == 1
    assert lease.item.status == WorkStatus.LEASED
    assert await frontier.acknowledge(lease)
    assert not await frontier.acknowledge(lease)
    stored = await frontier.get_item(item.id)
    assert stored is not None
    assert stored.status == WorkStatus.COMPLETED
    assert (await frontier.stats()).completed == 1


async def test_retry_backoff_and_dead_lettering(frontier: RedisFrontier, clock: FakeClock) -> None:
    item = make_item(max_attempts=2)
    await frontier.enqueue(item)
    first = await frontier.lease()

    assert first is not None
    assert await frontier.fail(first, "temporary", retryable=True)
    assert await frontier.lease() is None

    clock.advance(2)
    second = await frontier.lease()
    assert second is not None
    assert second.item.attempts == 2
    assert not await frontier.fail(second, "still unavailable", retryable=True)

    dead = await frontier.dead_letters()
    assert [entry.id for entry in dead] == [item.id]
    assert dead[0].last_error == "still unavailable"
    assert (await frontier.stats()).dead == 1


async def test_expired_lease_is_recovered_and_old_token_is_rejected(
    frontier: RedisFrontier, clock: FakeClock
) -> None:
    item = make_item(max_attempts=2)
    await frontier.enqueue(item)
    expired = await frontier.lease()
    assert expired is not None

    clock.advance(31)
    replacement = await frontier.lease()

    assert replacement is not None
    assert replacement.item.attempts == 2
    assert replacement.token != expired.token
    with pytest.raises(LeaseLostError):
        await frontier.acknowledge(expired)
    assert await frontier.acknowledge(replacement)


async def test_final_expired_lease_moves_to_dead_letters(
    frontier: RedisFrontier, clock: FakeClock
) -> None:
    item = make_item(max_attempts=1)
    await frontier.enqueue(item)
    assert await frontier.lease() is not None

    clock.advance(31)
    recovery = await frontier.recover_expired()

    assert recovery.dead_lettered == 1
    stored = await frontier.get_item(item.id)
    assert stored is not None
    assert stored.status == WorkStatus.DEAD
    assert await frontier.lease() is None


async def test_retry_after_can_extend_backoff(frontier: RedisFrontier, clock: FakeClock) -> None:
    item = make_item(max_attempts=2)
    await frontier.enqueue(item)
    lease = await frontier.lease()
    assert lease is not None

    assert await frontier.fail(
        lease,
        "rate limited",
        retryable=True,
        minimum_delay_seconds=10,
    )
    clock.advance(2)
    assert await frontier.lease() is None
    clock.advance(8)
    assert await frontier.lease() is not None


async def test_dead_letter_replay_resets_attempts(frontier: RedisFrontier) -> None:
    item = make_item()
    await frontier.enqueue(item)
    lease = await frontier.lease()
    assert lease is not None
    assert not await frontier.fail(lease, "invalid page", retryable=False)

    assert await frontier.replay(item.id)
    assert not await frontier.replay(item.id)
    replayed = await frontier.get_item(item.id)
    assert replayed is not None
    assert replayed.attempts == 0
    assert replayed.status == WorkStatus.QUEUED
    assert replayed.last_error is None
