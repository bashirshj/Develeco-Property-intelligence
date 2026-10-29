import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

from redis.asyncio import Redis

from real_estate_crawler.frontier.models import (
    FrontierStats,
    Lease,
    RecoveryResult,
    WorkItem,
)


class LeaseLostError(RuntimeError):
    pass


_ENQUEUE_SCRIPT = """
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 1 then
    return 0
end
if tonumber(ARGV[4]) > 0 and redis.call('HLEN', KEYS[1]) >= tonumber(ARGV[4]) then
    return 0
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[1])
return 1
"""

_RECOVER_SCRIPT = """
local expired = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', ARGV[1])
local requeued = 0
local dead = 0
for _, id in ipairs(expired) do
    redis.call('ZREM', KEYS[3], id)
    redis.call('HDEL', KEYS[4], id)
    local payload = redis.call('HGET', KEYS[1], id)
    if payload then
        local item = cjson.decode(payload)
        item.last_error = 'Lease expired before acknowledgement'
        if item.attempts >= item.max_attempts then
            item.status = 'dead'
            redis.call('HSET', KEYS[1], id, cjson.encode(item))
            redis.call('ZADD', KEYS[5], ARGV[1], id)
            dead = dead + 1
        else
            item.status = 'queued'
            redis.call('HSET', KEYS[1], id, cjson.encode(item))
            redis.call('ZADD', KEYS[2], ARGV[1], id)
            requeued = requeued + 1
        end
    end
end
return {requeued, dead}
"""

_LEASE_SCRIPT = """
local ready = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[2], 'LIMIT', 0, 1)
if #ready == 0 then
    return nil
end
local id = ready[1]
if redis.call('ZREM', KEYS[2], id) ~= 1 then
    return nil
end
local payload = redis.call('HGET', KEYS[1], id)
if not payload then
    return nil
end
local item = cjson.decode(payload)
item.attempts = item.attempts + 1
item.status = 'leased'
local updated = cjson.encode(item)
redis.call('HSET', KEYS[1], id, updated)
redis.call('HSET', KEYS[4], id, ARGV[1])
redis.call('ZADD', KEYS[3], ARGV[3], id)
return {updated, ARGV[3]}
"""

_ACK_SCRIPT = """
local token = redis.call('HGET', KEYS[4], ARGV[1])
if not token then
    if redis.call('ZSCORE', KEYS[5], ARGV[1]) then
        return 0
    end
    return -1
end
if token ~= ARGV[2] then
    return -1
end
local payload = redis.call('HGET', KEYS[1], ARGV[1])
if not payload then
    return -1
end
local item = cjson.decode(payload)
item.status = 'completed'
item.last_error = nil
redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(item))
redis.call('HDEL', KEYS[4], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
redis.call('ZADD', KEYS[5], ARGV[3], ARGV[1])
return 1
"""

_FAIL_SCRIPT = """
local token = redis.call('HGET', KEYS[4], ARGV[1])
if not token or token ~= ARGV[2] then
    return -1
end
local payload = redis.call('HGET', KEYS[1], ARGV[1])
if not payload then
    return -1
end
local item = cjson.decode(payload)
item.last_error = ARGV[3]
redis.call('HDEL', KEYS[4], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
if ARGV[6] == '1' and item.attempts < item.max_attempts then
    item.status = 'queued'
    redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(item))
    redis.call('ZADD', KEYS[2], ARGV[5], ARGV[1])
    return 1
end
item.status = 'dead'
redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(item))
redis.call('ZADD', KEYS[5], ARGV[4], ARGV[1])
return 0
"""

_RELEASE_SCRIPT = """
local token = redis.call('HGET', KEYS[4], ARGV[1])
if not token or token ~= ARGV[2] then
    return -1
end
local payload = redis.call('HGET', KEYS[1], ARGV[1])
if not payload then
    return -1
end
local item = cjson.decode(payload)
item.attempts = math.max(item.attempts - 1, 0)
item.status = 'queued'
item.last_error = nil
redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(item))
redis.call('HDEL', KEYS[4], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[1])
return 1
"""

_REPLAY_SCRIPT = """
if not redis.call('ZSCORE', KEYS[5], ARGV[1]) then
    return 0
end
local payload = redis.call('HGET', KEYS[1], ARGV[1])
if not payload then
    redis.call('ZREM', KEYS[5], ARGV[1])
    return 0
end
local item = cjson.decode(payload)
item.attempts = 0
item.status = 'queued'
item.last_error = nil
redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(item))
redis.call('ZREM', KEYS[5], ARGV[1])
redis.call('ZADD', KEYS[2], ARGV[2], ARGV[1])
return 1
"""


class _Keys:
    def __init__(self, job_id: UUID) -> None:
        prefix = f"crawler:frontier:{job_id}"
        self.items = f"{prefix}:items"
        self.ready = f"{prefix}:ready"
        self.processing = f"{prefix}:processing"
        self.leases = f"{prefix}:leases"
        self.completed = f"{prefix}:completed"
        self.dead = f"{prefix}:dead"

    def transition(self) -> list[str]:
        return [self.items, self.ready, self.processing, self.leases, self.dead]

    def completion(self) -> list[str]:
        return [self.items, self.ready, self.processing, self.leases, self.completed]


class RedisFrontier:
    def __init__(
        self,
        redis: Redis,
        job_id: UUID,
        *,
        lease_seconds: float = 30,
        retry_base_seconds: float = 1,
        retry_cap_seconds: float = 60,
        clock: Callable[[], float] = time.time,
        max_items: int | None = None,
    ) -> None:
        if lease_seconds <= 0 or retry_base_seconds <= 0 or retry_cap_seconds < retry_base_seconds:
            raise ValueError("invalid lease or retry timing configuration")
        if max_items is not None and max_items < 1:
            raise ValueError("max_items must be positive")
        self._max_items = max_items
        self._redis = redis
        self._keys = _Keys(job_id)
        self._lease_seconds = lease_seconds
        self._retry_base_seconds = retry_base_seconds
        self._retry_cap_seconds = retry_cap_seconds
        self._clock = clock

    def _now_ms(self) -> int:
        return int(self._clock() * 1000)

    async def enqueue(self, item: WorkItem, *, available_at: datetime | None = None) -> bool:
        available_ms = _datetime_ms(available_at) if available_at else self._now_ms()
        result = await self._redis.eval(
            _ENQUEUE_SCRIPT,
            2,
            self._keys.items,
            self._keys.ready,
            item.id,
            item.model_dump_json(),
            available_ms,
            self._max_items or 0,
        )
        return int(result) == 1

    async def recover_expired(self) -> RecoveryResult:
        result = cast(
            list[int],
            await self._redis.eval(
                _RECOVER_SCRIPT,
                5,
                *self._keys.transition(),
                self._now_ms(),
            ),
        )
        return RecoveryResult(requeued=int(result[0]), dead_lettered=int(result[1]))

    async def lease(self) -> Lease | None:
        await self.recover_expired()
        now_ms = self._now_ms()
        expires_ms = now_ms + int(self._lease_seconds * 1000)
        token = uuid4().hex
        result = await self._redis.eval(
            _LEASE_SCRIPT,
            4,
            self._keys.items,
            self._keys.ready,
            self._keys.processing,
            self._keys.leases,
            token,
            now_ms,
            expires_ms,
        )
        if result is None:
            return None
        payload, expiry = cast(list[object], result)
        return Lease(
            item=WorkItem.model_validate_json(_text(payload)),
            token=token,
            expires_at=datetime.fromtimestamp(int(_text(expiry)) / 1000, tz=UTC),
        )

    async def acknowledge(self, lease: Lease) -> bool:
        result = await self._redis.eval(
            _ACK_SCRIPT,
            5,
            *self._keys.completion(),
            lease.item.id,
            lease.token,
            self._now_ms(),
        )
        self._raise_if_lease_lost(int(result), lease)
        return int(result) == 1

    async def fail(
        self,
        lease: Lease,
        error: str,
        *,
        retryable: bool,
        minimum_delay_seconds: float | None = None,
    ) -> bool:
        now_ms = self._now_ms()
        delay = min(
            self._retry_cap_seconds,
            self._retry_base_seconds * (2 ** max(lease.item.attempts - 1, 0)),
        )
        if minimum_delay_seconds is not None:
            delay = max(delay, minimum_delay_seconds)
        retry_at_ms = now_ms + int(delay * 1000)
        result = await self._redis.eval(
            _FAIL_SCRIPT,
            5,
            *self._keys.transition(),
            lease.item.id,
            lease.token,
            error[:2000],
            now_ms,
            retry_at_ms,
            "1" if retryable else "0",
        )
        self._raise_if_lease_lost(int(result), lease)
        return int(result) == 1

    async def release(self, lease: Lease) -> None:
        result = await self._redis.eval(
            _RELEASE_SCRIPT,
            5,
            *self._keys.transition(),
            lease.item.id,
            lease.token,
            self._now_ms(),
        )
        self._raise_if_lease_lost(int(result), lease)

    async def replay(self, item_id: str) -> bool:
        result = await self._redis.eval(
            _REPLAY_SCRIPT,
            5,
            *self._keys.transition(),
            item_id,
            self._now_ms(),
        )
        return int(result) == 1

    async def get_item(self, item_id: str) -> WorkItem | None:
        payload = await self._redis.hget(self._keys.items, item_id)
        return WorkItem.model_validate_json(_text(payload)) if payload is not None else None

    async def dead_letters(self, *, limit: int = 100) -> list[WorkItem]:
        if limit < 1:
            raise ValueError("limit must be positive")
        ids = await self._redis.zrange(self._keys.dead, 0, limit - 1)
        if not ids:
            return []
        payloads = await self._redis.hmget(self._keys.items, *ids)
        return [
            WorkItem.model_validate_json(_text(payload))
            for payload in payloads
            if payload is not None
        ]

    async def stats(self) -> FrontierStats:
        async with self._redis.pipeline(transaction=False) as pipeline:
            pipeline.zcard(self._keys.ready)
            pipeline.zcard(self._keys.processing)
            pipeline.zcard(self._keys.completed)
            pipeline.zcard(self._keys.dead)
            ready, processing, completed, dead = await pipeline.execute()
        return FrontierStats(
            ready=int(ready),
            processing=int(processing),
            completed=int(completed),
            dead=int(dead),
        )

    @staticmethod
    def _raise_if_lease_lost(result: int, lease: Lease) -> None:
        if result == -1:
            raise LeaseLostError(f"lease lost for work item {lease.item.id}")


def _datetime_ms(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("available_at must be timezone-aware")
    return int(value.timestamp() * 1000)


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode()
    return str(value)
