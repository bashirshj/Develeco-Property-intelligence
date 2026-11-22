import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import boto3
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.handler import CrawlWorkHandler
from real_estate_crawler.db import (
    CrawlJob,
    CrawlJobStatus,
    Source,
    create_engine,
    create_session_factory,
)
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.fetching import (
    HttpFetcher,
    LocalRawResponseStore,
    RawResponseStore,
    RedisHostRateLimiter,
    S3RawResponseStore,
    SQLAlchemyFetchMetadataStore,
)
from real_estate_crawler.frontier import (
    FrontierStats,
    PageType,
    QueueProcessor,
    RedisFrontier,
    WorkItem,
)
from real_estate_crawler.parsing import (
    BazarakiParser,
    JsonLdParser,
    ParserPipeline,
    SourceParserRegistry,
    SQLAlchemyListingStore,
)
from real_estate_crawler.parsing.quality import SQLAlchemyParseQualityStore
from real_estate_crawler.parsing.registry import SourceParser, UnknownParserError
from real_estate_crawler.settings import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CrawlSummary:
    job_id: UUID
    discovered: int
    completed: int
    failed: int
    blocked: bool = False


def create_raw_store(settings: Settings) -> RawResponseStore:
    if settings.raw_storage_backend == "local":
        return LocalRawResponseStore(settings.raw_directory)
    return S3RawResponseStore(
        boto3.client("s3", endpoint_url=settings.s3_endpoint_url),
        bucket=settings.raw_bucket,
        prefix=settings.raw_prefix,
    )


def create_parser_pipeline(source: SourceConfig) -> ParserPipeline:
    registry = SourceParserRegistry()
    for name in source.enabled_parsers:
        parser: SourceParser
        match (source.id, name):
            case ("bazaraki", "bazaraki"):
                parser = BazarakiParser()
            case ("dom", "dom"):
                from real_estate_crawler.parsing.cyprus_portals import DomParser

                parser = DomParser()
            case ("home-cy", "home_cy"):
                from real_estate_crawler.parsing.cyprus_portals import HomeParser

                parser = HomeParser()
            case ("cyprus-sothebys", "sothebys"):
                from real_estate_crawler.parsing.sothebys import SothebysParser

                parser = SothebysParser()
            case ("altia", "altia"):
                from real_estate_crawler.parsing.altia import AltiaParser

                parser = AltiaParser()
            case ("foxrealty", "foxrealty"):
                from real_estate_crawler.parsing.foxrealty import FoxRealtyParser

                parser = FoxRealtyParser()
            case ("index-cy", "index_cy"):
                from real_estate_crawler.parsing.index_cy import IndexCyParser

                parser = IndexCyParser()
            case ("pafilia", "pafilia"):
                from real_estate_crawler.parsing.pafilia import PafiliaParser

                parser = PafiliaParser()
            case (_, "json_ld") | ("example", "example_json_ld"):
                parser = JsonLdParser(source_id=source.id, name=name)
            case _:
                raise UnknownParserError(f"unknown parser: {source.id}/{name}")
        registry.register(parser)
    return registry.create_pipeline(source)


def create_page_discovery(source: SourceConfig) -> PageDiscovery:
    if source.id == "altia":
        from real_estate_crawler.crawling.altia import AltiaDiscovery

        return AltiaDiscovery(source)
    return PageDiscovery(source)


async def run_crawl(
    source: SourceConfig,
    settings: Settings,
    *,
    seeds: Sequence[tuple[str, PageType]] | None = None,
    discovery: PageDiscovery | None = None,
    max_items: int | None = None,
) -> CrawlSummary:
    parser = create_parser_pipeline(source)
    engine = create_engine(settings)
    sessions = create_session_factory(engine)
    redis = Redis.from_url(settings.redis_url)
    fetcher: HttpFetcher | None = None
    job_id = uuid4()
    try:
        await _start_job(sessions, source, job_id)
        logger.info(
            "Started crawl %s for %s with %s raw storage",
            job_id,
            source.id,
            settings.raw_storage_backend,
        )
        try:
            fetcher = HttpFetcher(
                source,
                create_raw_store(settings),
                SQLAlchemyFetchMetadataStore(sessions),
                RedisHostRateLimiter(redis, source),
            )
            if (
                source.id == "bazaraki"
                and source.backfill_url_templates
                and seeds is None
                and discovery is None
                and max_items is None
            ):
                from real_estate_crawler.crawling.freshness import (
                    CatalogueCollector,
                    FreshnessStore,
                )
                from real_estate_crawler.fetching.errors import FetchError

                collector = CatalogueCollector(
                    source=source,
                    job_id=job_id,
                    fetcher=fetcher,
                    parser=parser,
                    listings=SQLAlchemyListingStore(sessions),
                    freshness=FreshnessStore(sessions, source),
                    quality=SQLAlchemyParseQualityStore(sessions),
                )
                error: BaseException | None = None
                try:
                    await collector.run()
                except (FetchError, ValueError) as exc:
                    error = exc
                    logger.warning("Incomplete catalogue sweep: %s", exc)
                stats = FrontierStats(
                    ready=0,
                    processing=0,
                    completed=collector.completed,
                    dead=1 if error is not None else 0,
                )
                if error is not None:
                    await _finish_job(
                        sessions, job_id, stats, error, discovered=collector.discovered
                    )
                return CrawlSummary(
                    job_id=job_id,
                    discovered=collector.discovered,
                    completed=collector.completed,
                    failed=stats.dead,
                    blocked=fetcher.blocked_reason is not None,
                )
            frontier = RedisFrontier(
                redis,
                job_id,
                max_items=max_items if max_items is not None else source.max_urls_per_crawl,
            )
            if seeds is None:
                for url in source.seed_urls:
                    await frontier.enqueue(
                        WorkItem.create(job_id=job_id, url=str(url), page_type=PageType.SEED)
                    )
                for url in source.sitemap_urls:
                    await frontier.enqueue(
                        WorkItem.create(job_id=job_id, url=str(url), page_type=PageType.SITEMAP)
                    )
            else:
                for seed_url, seed_type in seeds:
                    await frontier.enqueue(
                        WorkItem.create(job_id=job_id, url=seed_url, page_type=seed_type)
                    )

            handler = CrawlWorkHandler(
                source=source,
                frontier=frontier,
                fetcher=fetcher,
                discovery=discovery or create_page_discovery(source),
                parser=parser,
                listings=SQLAlchemyListingStore(sessions),
                quality=SQLAlchemyParseQualityStore(sessions),
            )
            processor = QueueProcessor(
                frontier,
                handler,
                worker_count=source.concurrency,
            )
            await processor.run_until_complete()
            stats = await frontier.stats()
            await _finish_job(sessions, job_id, stats, None)
            return CrawlSummary(
                job_id=job_id,
                discovered=stats.ready + stats.processing + stats.completed + stats.dead,
                completed=stats.completed,
                failed=stats.dead,
                blocked=fetcher.blocked_reason is not None,
            )
        except BaseException as exc:
            await asyncio.shield(
                _finish_job(
                    sessions,
                    job_id,
                    FrontierStats(ready=0, processing=0, completed=0, dead=0),
                    exc,
                )
            )
            raise
    finally:
        if fetcher is not None:
            await fetcher.aclose()
        await redis.aclose()
        await engine.dispose()


async def _start_job(
    sessions: async_sessionmaker[AsyncSession],
    source: SourceConfig,
    job_id: UUID,
) -> None:
    async with sessions() as session:
        await session.merge(
            Source(
                id=source.id,
                enabled=source.enabled,
                configuration=source.model_dump(mode="json"),
            )
        )
        session.add(
            CrawlJob(
                id=job_id,
                source_id=source.id,
                status=CrawlJobStatus.RUNNING.value,
                started_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def _finish_job(
    sessions: async_sessionmaker[AsyncSession],
    job_id: UUID,
    stats: FrontierStats,
    error: BaseException | None,
    *,
    discovered: int | None = None,
) -> None:
    async with sessions() as session:
        job = await session.get(CrawlJob, job_id)
        if job is None or (error is not None and job.status == CrawlJobStatus.COMPLETED.value):
            return
        job.status = (
            CrawlJobStatus.COMPLETED.value
            if error is None and stats.dead == 0
            else CrawlJobStatus.FAILED.value
        )
        job.finished_at = datetime.now(UTC)
        job.urls_discovered = (
            discovered
            if discovered is not None
            else stats.ready + stats.processing + stats.completed + stats.dead
        )
        job.urls_completed = stats.completed
        job.urls_failed = stats.dead
        job.error_summary = (
            f"{type(error).__name__}: {error}"[:2000]
            if error is not None
            else (f"{stats.dead} work item(s) failed" if stats.dead else None)
        )
        await session.commit()
