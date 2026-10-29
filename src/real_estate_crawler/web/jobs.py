import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from real_estate_crawler.config import SourceConfig, load_source_configs
from real_estate_crawler.crawling.runner import run_crawl
from real_estate_crawler.db.models import CrawlJob
from real_estate_crawler.settings import Settings

logger = logging.getLogger(__name__)


class CrawlManager:
    def __init__(
        self, settings: Settings, engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.sessions = sessions
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.sources = load_source_configs(settings.source_directory)

    async def submit(self, source_id: str) -> bool:
        source = self.sources.get(source_id)
        if source is None or not source.enabled:
            raise ValueError("source is not enabled")
        if source_id in self.tasks:
            return False
        started: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.tasks[source_id] = asyncio.create_task(self._run(source, started))
        return await asyncio.shield(started)

    async def _run(self, source: SourceConfig, started: asyncio.Future[bool]) -> None:
        try:
            async with self.engine.connect() as connection:
                key = {"key": f"dashboard-crawl:{source.id}"}
                try:
                    acquired = await connection.scalar(
                        text("SELECT pg_try_advisory_lock(hashtext(:key))"), key
                    )
                    await connection.commit()
                    started.set_result(bool(acquired))
                    if not acquired:
                        return
                    try:
                        await run_crawl(source, self.settings)
                    finally:
                        await connection.execute(
                            text("SELECT pg_advisory_unlock(hashtext(:key))"), key
                        )
                        await connection.commit()
                except BaseException:
                    # Session locks must never return to the connection pool after a failed release.
                    await connection.invalidate()
                    raise
        except asyncio.CancelledError:
            if not started.done():
                started.cancel()
            raise
        except Exception as exc:
            if not started.done():
                started.set_exception(exc)
            logger.exception("Scheduled crawl failed for %s", source.id)
        finally:
            self.tasks.pop(source.id, None)

    async def schedule(self) -> None:
        while True:
            try:
                now = datetime.now(UTC)
                async with self.sessions() as session:
                    for source in self.sources.values():
                        if not source.enabled:
                            continue
                        last = await session.scalar(
                            select(CrawlJob.started_at)
                            .where(CrawlJob.source_id == source.id)
                            .order_by(CrawlJob.started_at.desc())
                            .limit(1)
                        )
                        if (
                            last is None
                            or last + timedelta(minutes=source.crawl_interval_minutes) <= now
                        ):
                            await self.submit(source.id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Could not check crawl schedule")
            await asyncio.sleep(60)

    async def close(self) -> None:
        running = list(self.tasks.values())
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    async def status(self) -> dict[str, Any]:
        async with self.sessions() as session:
            jobs = (
                await session.scalars(
                    select(CrawlJob).order_by(CrawlJob.created_at.desc()).limit(30)
                )
            ).all()
        return {
            "scheduled": self.settings.web_schedule_enabled,
            "sources": [
                {
                    "id": source.id,
                    "enabled": source.enabled,
                    "interval_minutes": source.crawl_interval_minutes,
                    "running": source.id in self.tasks,
                }
                for source in self.sources.values()
            ],
            "jobs": [
                {
                    "id": str(job.id),
                    "source": job.source_id,
                    "status": job.status,
                    "started_at": job.started_at,
                    "finished_at": job.finished_at,
                    "discovered": job.urls_discovered,
                    "completed": job.urls_completed,
                    "failed": job.urls_failed,
                }
                for job in jobs
            ],
        }
