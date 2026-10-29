import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from redis.asyncio import Redis

from real_estate_crawler.config import SourceConfig

_RESERVE_SCRIPT = """
local now = tonumber(ARGV[1])
local delay = tonumber(ARGV[2])
local reserved = redis.call('GET', KEYS[1])
local next_slot = reserved and tonumber(reserved) or now
local start = math.max(now, next_slot)
local following = start + delay
local wait = start - now
local expiry = math.max(wait + delay * 4, 60000)
redis.call('SET', KEYS[1], following, 'PX', expiry)
return wait
"""


class HostRateLimiter(Protocol):
    async def wait(self, host: str) -> None: ...


class RedisHostRateLimiter:
    def __init__(
        self,
        redis: Redis,
        source: SourceConfig,
        *,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._redis = redis
        self._source_id = source.id
        self._delay_ms = int(source.request_delay_seconds * 1000)
        self._clock = clock
        self._sleeper = sleeper

    async def wait(self, host: str) -> None:
        wait_ms = await self._redis.eval(
            _RESERVE_SCRIPT,
            1,
            f"crawler:rate:{self._source_id}:{host}",
            int(self._clock() * 1000),
            self._delay_ms,
        )
        wait_seconds = int(wait_ms) / 1000
        if wait_seconds > 0:
            await self._sleeper(wait_seconds)
