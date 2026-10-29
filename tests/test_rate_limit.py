from typing import Any

from conftest import FakeClock
from fakeredis.aioredis import FakeRedis

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.fetching import RedisHostRateLimiter


async def test_rate_limiter_reserves_distributed_host_slots(
    redis_client: FakeRedis,
    clock: FakeClock,
    source_data: dict[str, Any],
) -> None:
    source_data["request_delay_seconds"] = 2
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    limiter = RedisHostRateLimiter(
        redis_client,
        SourceConfig.model_validate(source_data),
        clock=clock,
        sleeper=sleep,
    )

    await limiter.wait("example.com")
    await limiter.wait("example.com")
    await limiter.wait("example.com")

    assert waits == [2, 4]


async def test_rate_limiter_tracks_hosts_independently(
    redis_client: FakeRedis,
    clock: FakeClock,
    source_data: dict[str, Any],
) -> None:
    source_data["allowed_hosts"] = ["example.com", "www.example.com"]
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    limiter = RedisHostRateLimiter(
        redis_client,
        SourceConfig.model_validate(source_data),
        clock=clock,
        sleeper=sleep,
    )

    await limiter.wait("example.com")
    await limiter.wait("www.example.com")

    assert waits == []
