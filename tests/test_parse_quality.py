from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_freshness import TEMPLATE, _card, _collector, _page

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.handler import CrawlWorkHandler
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.fetching import FetchMetadata, FetchResult, RetryableFetchError
from real_estate_crawler.frontier import PageType, RedisFrontier, RetryableWorkError, WorkItem
from real_estate_crawler.parsing.models import NormalizedListing, ParseIssue, ParseResult
from real_estate_crawler.parsing.quality import (
    QUALITY_FIELDS,
    ParseOutcome,
    ParseQualityStore,
    SQLAlchemyParseQualityStore,
    field_presence,
)

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
URL = "https://example.com/properties/1"


def metadata() -> FetchMetadata:
    return FetchMetadata(
        source_id="example",
        job_id=uuid4(),
        work_item_id="item",
        requested_url=URL,
        final_url=URL,
        attempt=1,
        fetched_at=NOW,
        duration_ms=1,
    )


def listing(**updates: Any) -> NormalizedListing:
    return NormalizedListing.model_validate(
        {
            "source_id": "example",
            "source_listing_id": "1",
            "canonical_url": URL,
            "property_type": "apartment",
            "price": 200000,
            "currency": "EUR",
            "living_area": 100,
            "living_area_unit": "square_meters",
            "bedrooms": 0,
            "bathrooms": 0,
            "address": {"region": "Paphos"},
            "latitude": 0,
            "longitude": 0,
            **updates,
        }
    )


@pytest.mark.parametrize(
    ("updates", "field", "expected"),
    [
        ({}, "price", True),
        ({"price": 0}, "price", False),
        ({"currency": None}, "price", False),
        ({"price": None}, "price", False),
        ({}, "bedrooms", True),
        ({}, "bathrooms", True),
        ({"bedrooms": None}, "bedrooms", False),
        ({"bathrooms": None}, "bathrooms", False),
        ({"property_type": "land"}, "bedrooms", None),
        ({"property_type": "land"}, "bathrooms", None),
        ({"property_type": "unknown"}, "area", None),
        ({"property_type": "unknown"}, "bedrooms", None),
        ({"living_area_unit": None}, "area", False),
        ({"living_area_unit": "square_feet"}, "area", True),
        ({"living_area": None}, "area", False),
        ({"property_type": "land"}, "area", False),
        (
            {
                "property_type": "land",
                "source_payload": {
                    "property_details": {"plot_area_sqm": 123.4},
                },
            },
            "area",
            True,
        ),
        (
            {
                "property_type": "land",
                "source_payload": {
                    "property_details": {"plot_area_sqm": Decimal("123.4")},
                },
            },
            "area",
            True,
        ),
        (
            {
                "property_type": "land",
                "source_payload": {
                    "property_details": {"plot_area_sqm": "123.4"},
                },
            },
            "area",
            False,
        ),
        (
            {
                "property_type": "land",
                "source_payload": {
                    "property_details": {"plot_area_sqm": True},
                },
            },
            "area",
            False,
        ),
        (
            {
                "property_type": "land",
                "source_payload": {
                    "bazaraki_html": {"details": {"plot area": "123.4 m²"}},
                },
            },
            "area",
            True,
        ),
        (
            {
                "property_type": "land",
                "source_payload": {
                    "bazaraki_html": {"details": {"plot area": "123.4 acres"}},
                },
            },
            "area",
            False,
        ),
        (
            {
                "property_type": "land",
                "source_payload": {
                    "property_details": {"plot_area_sqm": 0},
                },
            },
            "area",
            False,
        ),
        ({"address": {"region": "Unknown", "locality": "Paphos"}}, "location", False),
        ({"address": {"locality": "Paphos"}}, "location", False),
        ({"source_id": "bazaraki", "address": {"locality": "Paphos — Tala"}}, "location", True),
        (
            {
                "source_payload": {"bazaraki_html": {"location": "Limassol — Centre"}},
                "address": None,
            },
            "location",
            True,
        ),
        ({"latitude": None}, "coordinates", False),
        ({"longitude": None}, "coordinates", False),
        ({}, "coordinates", True),
        ({}, "identity", True),
    ],
)
def test_presence_only_uses_explicit_parsed_values(
    updates: dict[str, Any], field: str, expected: bool | None
) -> None:
    result = ParseResult("test", listing(**updates))
    fields = field_presence(result, metadata())
    assert fields[field] is expected
    assert set(fields) == set(QUALITY_FIELDS)
    assert all(value is None or isinstance(value, bool) for value in fields.values())


def test_no_listing_has_no_inferred_fields() -> None:
    assert field_presence(ParseResult("test"), metadata()) == dict.fromkeys(QUALITY_FIELDS)


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "excluded", "error"])
async def test_recorder_is_idempotent_and_uses_fetch_provenance(outcome: ParseOutcome) -> None:
    session = AsyncMock()
    sessions = Mock(return_value=session)
    store = SQLAlchemyParseQualityStore(cast(async_sessionmaker[AsyncSession], sessions))
    fetched = metadata()
    result = ParseResult(
        "test",
        listing(source_id="different") if outcome == "accepted" else None,
        (ParseIssue("price", "invalid_value", "invalid price"),),
    )
    await store.save(fetched, result, outcome=outcome)
    await store.save(fetched, result, outcome=outcome)
    statements = session.__aenter__.return_value.execute.await_args_list
    compiled = statements[0].args[0].compile(dialect=postgresql.dialect())
    assert "ON CONFLICT (fetch_record_id) DO NOTHING" in str(compiled)
    assert statements[1].args[0].compile().params == compiled.params
    assert compiled.params == {
        "fetch_record_id": fetched.id,
        "source_id": fetched.source_id,
        "job_id": fetched.job_id,
        "observed_at": fetched.fetched_at,
        "detail_url": fetched.final_url,
        "parser_name": "test",
        "outcome": outcome,
        "property_type": "apartment" if outcome == "accepted" else "unknown",
        "fields": field_presence(result, fetched),
        "issues": [{"field": "price", "code": "invalid_value", "message": "invalid price"}],
    }
    assert session.__aenter__.return_value.commit.await_count == 2


async def test_recorder_does_not_swallow_store_errors() -> None:
    context = AsyncMock()
    context.__aenter__.return_value.execute.side_effect = SQLAlchemyError("offline")
    store = SQLAlchemyParseQualityStore(Mock(return_value=context))
    with pytest.raises(SQLAlchemyError):
        await store.save(metadata(), ParseResult("test"), outcome="error")
    context.__aenter__.return_value.commit.assert_not_awaited()


@pytest.mark.parametrize("route", ["handler", "collector"])
@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (None, "accepted"),
        ("required", "rejected"),
        ("no-listing", "rejected"),
        ("canonical", "rejected"),
        ("excluded", "excluded"),
        ("mixed", "rejected"),
        ("exception", "error"),
        ("listing-store", "accepted"),
        ("quality-store", None),
        ("preparse-url", None),
        ("fetch", None),
    ],
)
async def test_both_routes_record_final_outcome_before_saving(
    monkeypatch: pytest.MonkeyPatch,
    source_data: dict[str, Any],
    route: str,
    failure: str | None,
    outcome: str | None,
) -> None:
    quality = Mock(spec=ParseQualityStore)
    events = Mock()
    events.attach_mock(quality.save, "quality")
    issue = ParseIssue("price", "invalid_value", "invalid price")
    result = ParseResult("test", listing(), (issue,))
    fetch = FetchResult(metadata(), b"detail")
    if failure == "required":
        result = replace(result, issues=(ParseIssue("price", "required_field_missing", "missing"),))
    elif failure in {"no-listing", "excluded", "mixed"}:
        issues = (
            ()
            if failure == "no-listing"
            else (ParseIssue("property_type", "excluded_listing", "not eligible"),)
        )
        if failure == "mixed":
            issues = (*issues, issue)
        result = replace(result, listing=None, issues=issues)
    elif failure == "canonical":
        result = replace(result, listing=listing(canonical_url="https://example.com/properties"))
    if route == "handler":
        source = SourceConfig.model_validate(source_data)
        fetcher = Mock(fetch=AsyncMock(return_value=fetch))
        parser = Mock(parse=Mock(return_value=result))
        listings = Mock(save=AsyncMock())
        handler = CrawlWorkHandler(
            source=source,
            frontier=Mock(spec=RedisFrontier),
            fetcher=fetcher,
            discovery=Mock(spec=PageDiscovery),
            parser=parser,
            listings=listings,
            quality=quality,
        )

        async def run() -> None:
            await handler(
                WorkItem.create(job_id=fetch.metadata.job_id, url=URL, page_type=PageType.LISTING)
            )

        if failure == "preparse-url":
            fetcher.fetch.return_value = replace(
                fetch, metadata=replace(fetch.metadata, final_url="https://example.com/properties")
            )
    else:
        harness = _collector(
            monkeypatch,
            source_data,
            {TEMPLATE.format(page=1): _page(_card())},
            redirects={URL: "https://example.com/properties"} if failure == "preparse-url" else {},
        )
        harness.collector.quality = quality
        parser, listings, fetcher = harness.parser, harness.listings, harness.fetcher
        parser.parse.side_effect = None
        parser.parse.return_value = result
        run = harness.collector.run
    if failure == "exception":
        parser.parse.side_effect = RuntimeError("secret-token-do-not-store")
    elif failure == "fetch":
        fetcher.fetch.side_effect = (
            RetryableFetchError("offline") if route == "handler" else ValueError("offline")
        )
    elif failure == "listing-store":
        listings.save.side_effect = SQLAlchemyError("offline")
    elif failure == "quality-store":
        quality.save.side_effect = SQLAlchemyError("offline")
    events.attach_mock(listings.save, "listing")
    if failure is None or (route == "handler" and failure == "excluded"):
        await run()
    else:
        expected = (
            RetryableWorkError
            if route == "handler"
            and failure
            in {
                "quality-store",
                "listing-store",
                "fetch",
            }
            else (RuntimeError, ValueError, SQLAlchemyError)
        )
        with pytest.raises(expected):
            await run()
    if outcome is None and failure != "quality-store":
        quality.save.assert_not_awaited()
        parser.parse.assert_not_called()
    else:
        quality.save.assert_awaited_once()
        recorded = quality.save.await_args
        if failure != "quality-store":
            assert recorded.kwargs == {"outcome": outcome}
        actual_metadata = fetch.metadata if route == "handler" else harness.fetched[URL].metadata
        assert recorded.args[0] is actual_metadata
        parsed = recorded.args[1]
        if failure == "exception":
            assert parsed.listing is None
            assert parsed.issues == (ParseIssue("parser", "parser_exception", "RuntimeError"),)
            assert "secret-token" not in repr(parsed)
        else:
            assert parsed.issues[: len(result.issues)] == result.issues
        if failure == "canonical":
            assert parsed.issues[-1].code == "invalid_canonical_url"
    if outcome == "accepted":
        listings.save.assert_awaited_once()
        assert [c[0] for c in events.mock_calls] == ["quality", "listing"]
    else:
        listings.save.assert_not_awaited()


@pytest.mark.parametrize("field", ["source_id", "source_listing_id"])
async def test_collector_identity_rejection_retains_parser_issues(
    monkeypatch: pytest.MonkeyPatch, source_data: dict[str, Any], field: str
) -> None:
    harness = _collector(monkeypatch, source_data, {TEMPLATE.format(page=1): _page(_card())})
    quality = Mock(spec=ParseQualityStore)
    harness.collector.quality = quality
    original = ParseIssue("area", "invalid_value", "invalid area")
    harness.parser.parse.side_effect = None
    harness.parser.parse.return_value = ParseResult(
        "test", listing(**{field: "wrong"}), (original,)
    )
    with pytest.raises(ValueError, match="does not match"):
        await harness.collector.run()
    recorded = quality.save.await_args
    assert recorded.kwargs["outcome"] == "rejected"
    assert recorded.args[1].issues[0] == original
    assert recorded.args[1].issues[-1].code == "source_identity_mismatch"
    harness.listings.save.assert_not_awaited()


async def test_unchanged_only_catalogue_has_no_parse_observations(
    monkeypatch: pytest.MonkeyPatch, source_data: dict[str, Any]
) -> None:
    from test_freshness import NOW as CATALOGUE_NOW

    from real_estate_crawler.crawling.freshness import DetailState

    card = _card()
    harness = _collector(
        monkeypatch,
        source_data,
        {TEMPLATE.format(page=1): _page(card)},
        states={card.listing_id: DetailState(card.fingerprint, CATALOGUE_NOW, False)},
    )
    quality = Mock(spec=ParseQualityStore)
    harness.collector.quality = quality
    await harness.collector.run()
    quality.save.assert_not_awaited()
    harness.parser.parse.assert_not_called()
    harness.store.finish.assert_awaited_once()
    assert harness.collector.skipped == 1


@pytest.mark.parametrize("page_type", [PageType.SEED, PageType.PAGINATION, PageType.SITEMAP])
async def test_navigation_pages_do_not_emit_parse_diagnostics(
    source_data: dict[str, Any], page_type: PageType
) -> None:
    source = SourceConfig.model_validate(source_data)
    fetched = FetchResult(metadata(), b"page")
    quality = Mock(spec=ParseQualityStore)
    parser = Mock()
    handler = CrawlWorkHandler(
        source=source,
        frontier=Mock(spec=RedisFrontier),
        fetcher=Mock(fetch=AsyncMock(return_value=fetched)),
        discovery=Mock(discover=Mock(return_value=[])),
        parser=parser,
        listings=Mock(save=AsyncMock()),
        quality=quality,
    )
    await handler(WorkItem.create(job_id=fetched.metadata.job_id, url=URL, page_type=page_type))
    parser.parse.assert_not_called()
    quality.save.assert_not_awaited()
