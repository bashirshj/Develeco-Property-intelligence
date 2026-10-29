import asyncio
from collections.abc import Awaitable, Callable

from real_estate_crawler.frontier.models import Lease, WorkItem
from real_estate_crawler.frontier.redis_frontier import LeaseLostError, RedisFrontier

WorkHandler = Callable[[WorkItem], Awaitable[None]]


class RetryableWorkError(RuntimeError):
    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class QueueProcessor:
    def __init__(
        self,
        frontier: RedisFrontier,
        handler: WorkHandler,
        *,
        worker_count: int = 1,
        poll_interval_seconds: float = 0.25,
    ) -> None:
        if worker_count < 1 or poll_interval_seconds <= 0:
            raise ValueError("worker_count and poll_interval_seconds must be positive")
        self._frontier = frontier
        self._handler = handler
        self._worker_count = worker_count
        self._poll_interval_seconds = poll_interval_seconds
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            for _ in range(self._worker_count):
                group.create_task(self._worker())
            await self._stop_event.wait()

    async def run_until_complete(self) -> None:
        async with asyncio.TaskGroup() as group:
            for _ in range(self._worker_count):
                group.create_task(self._worker())
            while not self._stop_event.is_set():
                stats = await self._frontier.stats()
                if stats.ready == 0 and stats.processing == 0:
                    self.stop()
                    break
                await self._wait_for_next_poll()

    async def _worker(self) -> None:
        while not self._stop_event.is_set():
            lease = await self._frontier.lease()
            if lease is None:
                await self._wait_for_next_poll()
                continue
            await self._process(lease)

    async def _wait_for_next_poll(self) -> None:
        try:
            await asyncio.wait_for(
                self._stop_event.wait(),
                timeout=self._poll_interval_seconds,
            )
        except TimeoutError:
            pass

    async def _process(self, lease: Lease) -> None:
        try:
            await self._handler(lease.item)
        except RetryableWorkError as exc:
            await self._frontier.fail(
                lease,
                _error_text(exc),
                retryable=True,
                minimum_delay_seconds=exc.retry_after_seconds,
            )
        except asyncio.CancelledError:
            try:
                await asyncio.shield(self._frontier.release(lease))
            except LeaseLostError:
                pass
            raise
        except Exception as exc:
            await self._frontier.fail(lease, _error_text(exc), retryable=False)
        else:
            await self._frontier.acknowledge(lease)


def _error_text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:2000]
