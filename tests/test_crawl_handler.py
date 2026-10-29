from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.handler import CrawlWorkHandler
from real_estate_crawler.crawling.runner import create_raw_store
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.fetching import (
    FetchMetadata,
    FetchResult,
    LocalRawResponseStore,
    S3RawResponseStore,
)
from real_estate_crawler.frontier import PageType, QueueProcessor, RedisFrontier, WorkItem
from real_estate_crawler.parsing import (
    JsonLdParser,
    NormalizedListing,
    SourceParserRegistry,
)
from real_estate_crawler.parsing.models import ParseIssue, ParseResult
from real_estate_crawler.settings import Settings

JOB_ID = UUID("00000000-0000-0000-0000-000000000004")
FIXTURE = Path(__file__).parent / "fixtures" / "json_ld" / "residence.html"


class FakeFetcher:
    def __init__(self, pages: dict[str, bytes], final_urls: dict[str, str] | None = None) -> None:
        self._pages = pages
        self._final_urls = final_urls or {}
        self.metadata: dict[str, FetchMetadata] = {}

    async def fetch(self, item: WorkItem) -> FetchResult:
        final_url = self._final_urls.get(item.url, item.url)
        metadata = FetchMetadata(
            source_id="example",
            job_id=item.job_id,
            work_item_id=item.id,
            requested_url=item.url,
            final_url=final_url,
            attempt=item.attempts,
            fetched_at=datetime(2026, 10, 24, 9, 30, tzinfo=UTC),
            duration_ms=1,
            status_code=200,
            content_type="text/html",
        )
        self.metadata[item.url] = metadata
        return FetchResult(metadata=metadata, content=self._pages[item.url])


class MemoryListingStore:
    def __init__(self) -> None:
        self.listings: list[NormalizedListing] = []
        self.observations: list[tuple[UUID, datetime]] = []

    async def save(
        self, listing: NormalizedListing, *, fetch_id: UUID, observed_at: datetime
    ) -> None:
        self.listings.append(listing)
        self.observations.append((fetch_id, observed_at))


async def test_seed_to_listing_crawl_persists_normalized_property(
    source_data: dict[str, Any],
    redis_client: Any,
) -> None:
    source = SourceConfig.model_validate(source_data)
    seed_url = "https://example.com/properties"
    listing_url = "https://example.com/properties/home"
    fetcher = FakeFetcher(
        {
            seed_url: b'<a href="/properties/home">Home</a>',
            listing_url: FIXTURE.read_bytes(),
        }
    )
    frontier = RedisFrontier(redis_client, JOB_ID)
    registry = SourceParserRegistry()
    registry.register(JsonLdParser(source_id="example", name="example_json_ld"))
    listings = MemoryListingStore()
    handler = CrawlWorkHandler(
        source=source,
        frontier=frontier,
        fetcher=fetcher,
        discovery=PageDiscovery(source),
        parser=registry.create_pipeline(source),
        listings=listings,
    )
    await frontier.enqueue(WorkItem.create(job_id=JOB_ID, url=seed_url, page_type=PageType.SEED))

    processor = QueueProcessor(frontier, handler, poll_interval_seconds=0.01)
    await processor.run_until_complete()

    assert len(listings.listings) == 1
    assert listings.listings[0].source_listing_id == "ABC-123"
    assert str(listings.listings[0].canonical_url) == listing_url
    metadata = fetcher.metadata[listing_url]
    assert listings.observations == [(metadata.id, metadata.fetched_at)]
    assert listings.observations[0][0] != fetcher.metadata[seed_url].id
    stats = await frontier.stats()
    assert stats.completed == 2
    assert stats.dead == 0


async def _run_single_listing(
    source_data: dict[str, Any],
    redis_client: Any,
    content: bytes,
    *,
    final_url: str | None = None,
) -> tuple[MemoryListingStore, Any]:
    source = SourceConfig.model_validate(source_data)
    seed_url = "https://example.com/properties"
    listing_url = "https://example.com/properties/home"
    fetcher = FakeFetcher(
        {seed_url: b'<a href="/properties/home">Home</a>', listing_url: content},
        {listing_url: final_url} if final_url else None,
    )
    frontier = RedisFrontier(redis_client, JOB_ID)
    registry = SourceParserRegistry()
    registry.register(JsonLdParser(source_id="example", name="example_json_ld"))
    listings = MemoryListingStore()
    handler = CrawlWorkHandler(
        source=source,
        frontier=frontier,
        fetcher=fetcher,
        discovery=PageDiscovery(source),
        parser=registry.create_pipeline(source),
        listings=listings,
    )
    await frontier.enqueue(WorkItem.create(job_id=JOB_ID, url=seed_url, page_type=PageType.SEED))
    await QueueProcessor(frontier, handler, poll_interval_seconds=0.01).run_until_complete()
    return listings, await frontier.stats()


async def test_redirect_to_category_url_is_not_saved(
    source_data: dict[str, Any], redis_client: Any
) -> None:
    listings, stats = await _run_single_listing(
        source_data,
        redis_client,
        FIXTURE.read_bytes(),
        final_url="https://example.com/properties",
    )

    assert listings.listings == []
    assert stats.dead == 1


async def test_parser_canonical_outside_listing_pattern_is_not_saved(
    source_data: dict[str, Any], redis_client: Any
) -> None:
    content = FIXTURE.read_text(encoding="utf-8").replace(
        '"url": "/properties/home"', '"url": "/properties"'
    )
    listings, stats = await _run_single_listing(source_data, redis_client, content.encode())

    assert listings.listings == []
    assert stats.dead == 1


@pytest.mark.parametrize(
    ("codes", "dead"),
    [
        (("excluded_listing",), 0),
        (("excluded_listing", "excluded_listing"), 0),
        (("excluded_listing", "invalid_value"), 1),
        (("not_listing",), 1),
        ((), 1),
    ],
)
async def test_only_deliberate_exclusions_skip_without_a_failed_item_or_observation(
    source_data: dict[str, Any], redis_client: Any, codes: tuple[str, ...], dead: int
) -> None:
    source = SourceConfig.model_validate(source_data)
    url = "https://example.com/properties/home"
    parser = MagicMock()
    parser.parse.return_value = ParseResult(
        parser_name="example",
        issues=tuple(
            ParseIssue("property_type", code, "not an eligible property") for code in codes
        ),
    )
    fetcher = FakeFetcher({url: b"detail"})
    frontier = RedisFrontier(redis_client, JOB_ID)
    listings = MemoryListingStore()
    handler = CrawlWorkHandler(
        source=source,
        frontier=frontier,
        fetcher=fetcher,
        discovery=PageDiscovery(source),
        parser=parser,
        listings=listings,
    )
    await frontier.enqueue(WorkItem.create(job_id=JOB_ID, url=url, page_type=PageType.LISTING))
    await QueueProcessor(frontier, handler, poll_interval_seconds=0.01).run_until_complete()
    stats = await frontier.stats()
    assert stats.dead == dead
    assert stats.completed == 1 - dead
    assert listings.listings == []
    assert listings.observations == []
    assert url in fetcher.metadata


def test_local_runtime_does_not_initialize_aws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = MagicMock(side_effect=AssertionError("local storage must not contact AWS"))
    monkeypatch.setattr("real_estate_crawler.crawling.runner.boto3.client", client)

    store = create_raw_store(Settings(raw_storage_backend="local", raw_directory=tmp_path))

    assert isinstance(store, LocalRawResponseStore)
    client.assert_not_called()


def test_s3_runtime_uses_configured_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    monkeypatch.setattr("real_estate_crawler.crawling.runner.boto3.client", client)

    store = create_raw_store(
        Settings(raw_storage_backend="s3", s3_endpoint_url="http://localhost:9000")
    )

    assert isinstance(store, S3RawResponseStore)
    client.assert_called_once_with("s3", endpoint_url="http://localhost:9000")
