import logging
from datetime import datetime
from typing import Protocol
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.fetching import FetchResult, RetryableFetchError
from real_estate_crawler.frontier import (
    PageType,
    RedisFrontier,
    RetryableWorkError,
    WorkItem,
)
from real_estate_crawler.frontier.urls import SourceUrlPolicy
from real_estate_crawler.parsing import NormalizedListing, ParserPipeline
from real_estate_crawler.parsing.models import ParseIssue
from real_estate_crawler.parsing.quality import (
    ParseQualityStore,
    is_excluded,
    parse_with_quality,
    record_parse,
)

logger = logging.getLogger(__name__)


class Fetcher(Protocol):
    async def fetch(self, item: WorkItem) -> FetchResult: ...


class ListingStore(Protocol):
    async def save(
        self, listing: NormalizedListing, *, fetch_id: UUID, observed_at: datetime
    ) -> None: ...


class CrawlWorkHandler:
    def __init__(
        self,
        *,
        source: SourceConfig,
        frontier: RedisFrontier,
        fetcher: Fetcher,
        discovery: PageDiscovery,
        parser: ParserPipeline,
        listings: ListingStore,
        quality: ParseQualityStore | None = None,
    ) -> None:
        self._quality = quality
        self._source = source
        self._frontier = frontier
        self._fetcher = fetcher
        self._discovery = discovery
        self._parser = parser
        self._listings = listings
        self._url_policy = SourceUrlPolicy(source)

    async def __call__(self, item: WorkItem) -> None:
        try:
            fetched = await self._fetcher.fetch(item)
        except RetryableFetchError as exc:
            raise RetryableWorkError(
                str(exc),
                retry_after_seconds=exc.retry_after_seconds,
            ) from exc

        if item.page_type == PageType.LISTING:
            try:
                await self._save_listing(fetched)
            except SQLAlchemyError as exc:
                raise RetryableWorkError("could not persist parse diagnostic") from exc
            return
        if item.depth < self._source.max_depth:
            await self._discover(item, fetched)

    async def _discover(self, item: WorkItem, fetched: FetchResult) -> None:
        links = self._discovery.discover(
            url=fetched.metadata.final_url,
            page_type=item.page_type,
            content=fetched.content,
        )
        try:
            for link in links:
                # Paging through a catalogue is navigation, not a deeper content level.
                paging = (
                    item.page_type == PageType.PAGINATION and link.page_type == PageType.PAGINATION
                )
                await self._frontier.enqueue(
                    WorkItem.create(
                        job_id=item.job_id,
                        url=link.url,
                        page_type=link.page_type,
                        depth=item.depth if paging else item.depth + 1,
                        max_attempts=item.max_attempts,
                    )
                )
        except RedisError as exc:
            raise RetryableWorkError(f"could not enqueue discovered URLs: {exc}") from exc
        logger.info("Discovered %d allowed links on %s", len(links), fetched.metadata.final_url)

    async def _save_listing(self, fetched: FetchResult) -> None:
        self._url_policy.canonicalize(fetched.metadata.final_url, PageType.LISTING)
        result = await parse_with_quality(self._parser, fetched, self._quality)
        if result.listing is None:
            excluded = is_excluded(result)
            await record_parse(
                self._quality, fetched, result, "excluded" if excluded else "rejected"
            )
            if excluded:
                logger.info("Skipped excluded listing %s", fetched.metadata.final_url)
                return
            codes = ", ".join(issue.code for issue in result.issues) or "no listing"
            raise ValueError(f"could not parse listing: {codes}")
        missing = [issue.field for issue in result.issues if issue.code == "required_field_missing"]
        if missing:
            await record_parse(self._quality, fetched, result, "rejected")
            raise ValueError(f"listing is missing required fields: {', '.join(missing)}")
        try:
            self._url_policy.canonicalize(str(result.listing.canonical_url), PageType.LISTING)
        except ValueError:
            await record_parse(
                self._quality,
                fetched,
                result,
                "rejected",
                issue=ParseIssue(
                    "canonical_url", "invalid_canonical_url", "URL outside source policy"
                ),
            )
            raise
        await record_parse(self._quality, fetched, result, "accepted")
        try:
            await self._listings.save(
                result.listing,
                fetch_id=fetched.metadata.id,
                observed_at=fetched.metadata.fetched_at,
            )
        except SQLAlchemyError as exc:
            raise RetryableWorkError(f"could not persist listing: {exc}") from exc
        logger.info(
            "Saved listing %s/%s", result.listing.source_id, result.listing.source_listing_id
        )
