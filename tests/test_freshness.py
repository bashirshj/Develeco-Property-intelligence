from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling import freshness
from real_estate_crawler.crawling.freshness import CatalogueCollector, DetailState, FreshnessStore
from real_estate_crawler.fetching import FetchMetadata, FetchResult
from real_estate_crawler.frontier import PageType, WorkItem
from real_estate_crawler.parsing import NormalizedListing, ParserInput, ParserPipeline
from real_estate_crawler.parsing.models import ParseIssue, ParseResult
from real_estate_crawler.parsing.persistence import SQLAlchemyListingStore

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
INTERVAL = 24 * 60
TEMPLATE = "https://example.com/properties/apartments-flats?page={page}"
HOUSES = "https://example.com/properties/houses?page={page}"


def _card(listing_id: str = "1", fingerprint: str = "a" * 64) -> SimpleNamespace:
    # Only the collector's card contract matters here, not the catalogue parser.
    return SimpleNamespace(
        listing_id=listing_id,
        url=f"https://example.com/properties/{listing_id}",
        fingerprint=fingerprint,
    )


def _page(
    *cards: SimpleNamespace, page: int = 1, total_pages: int = 1, count: int | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        cards=cards,
        page=page,
        total_pages=total_pages,
        count=count if count is not None else len(cards) * total_pages,
    )


@pytest.mark.parametrize(
    ("fingerprint", "age", "inactive", "expected"),
    [
        pytest.param("a" * 64, timedelta(minutes=1), False, False, id="unchanged-recent"),
        pytest.param("b" * 64, timedelta(minutes=1), False, True, id="changed"),
        pytest.param(None, timedelta(minutes=1), False, True, id="unverified"),
        pytest.param("a" * 64, None, False, True, id="no-successful-detail"),
        pytest.param(None, None, False, True, id="unknown"),
        pytest.param("a" * 64, timedelta(minutes=1), True, True, id="inactive"),
        pytest.param("a" * 64, timedelta(minutes=INTERVAL), False, True, id="exact-stale-boundary"),
        pytest.param(
            "a" * 64,
            timedelta(minutes=INTERVAL) - timedelta(microseconds=1),
            False,
            False,
            id="just-before-stale-boundary",
        ),
        pytest.param("a" * 64, timedelta(days=2), False, True, id="stale"),
        pytest.param("a" * 64, timedelta(minutes=-1), False, False, id="newer-detail"),
    ],
)
def test_detail_state_needs_fetch(
    fingerprint: str | None, age: timedelta | None, inactive: bool, expected: bool
) -> None:
    state = DetailState(fingerprint, NOW - age if age is not None else None, inactive)

    assert state.needs_fetch(_card(), NOW, INTERVAL) is expected


@dataclass
class CollectorHarness:
    collector: CatalogueCollector
    fetcher: Mock
    parser: Mock
    listings: Mock
    store: Mock
    catalogue_parser: Mock
    writes: Mock
    fetched: dict[str, FetchResult]


def _collector(
    monkeypatch: pytest.MonkeyPatch,
    source_data: dict[str, Any],
    pages: dict[str, SimpleNamespace | Exception],
    *,
    states: dict[str, DetailState] | None = None,
    fetch_errors: dict[str, Exception] | None = None,
    redirects: dict[str, str] | None = None,
    **source_updates: Any,
) -> CollectorHarness:
    source = SourceConfig.model_validate(
        {
            **source_data,
            "pagination_url_patterns": [
                r"^https://example\.com/properties/(?:apartments-flats|houses)\?page=[0-9]+$"
            ],
            "backfill_url_templates": [TEMPLATE],
            "recrawl_interval_minutes": INTERVAL,
            "delist_after_days": 7,
            **source_updates,
        }
    )
    fetched: dict[str, FetchResult] = {}

    async def fetch(item: WorkItem) -> FetchResult:
        if item.url in (fetch_errors or {}):
            raise fetch_errors[item.url]
        result = FetchResult(
            metadata=FetchMetadata(
                source_id=source.id,
                job_id=item.job_id,
                work_item_id=item.id,
                requested_url=item.url,
                final_url=(redirects or {}).get(item.url, item.url),
                attempt=item.attempts,
                fetched_at=NOW,
                duration_ms=1,
                status_code=200,
                content_type="text/html",
            ),
            content=item.url.encode(),
        )
        fetched[item.url] = result
        return result

    def parse_catalogue(content: bytes, *, url: str, source: SourceConfig) -> SimpleNamespace:
        assert content == url.encode()
        page = pages[url]
        if isinstance(page, Exception):
            raise page
        return page

    def parse_detail(value: ParserInput) -> ParseResult:
        return ParseResult(
            parser_name="mock_listing",
            listing=NormalizedListing(
                source_id=source.id,
                source_listing_id=value.url.rsplit("/", 1)[-1],
                canonical_url=value.url,
                property_type="apartment",
                status="for_sale",
                price=200000,
                currency="EUR",
            ),
        )

    async def sight(cards: tuple[Any, ...], observed_at: datetime) -> dict[str, DetailState]:
        return {
            card.listing_id: (states or {}).get(card.listing_id, DetailState(None, None, False))
            for card in cards
        }

    fetcher = Mock(fetch=AsyncMock(side_effect=fetch))
    parser = Mock(spec=ParserPipeline)
    parser.parse.side_effect = parse_detail
    listings = Mock(spec=SQLAlchemyListingStore)
    store = Mock(spec=FreshnessStore)
    store.sight.side_effect = sight
    store.finish.return_value = 2
    catalogue_parser = Mock(side_effect=parse_catalogue)
    monkeypatch.setattr(freshness, "parse_bazaraki_catalogue", catalogue_parser)
    writes = Mock()
    writes.attach_mock(listings.save, "save")
    writes.attach_mock(store.verified, "verified")
    writes.attach_mock(store.finish, "finish")
    return CollectorHarness(
        collector=CatalogueCollector(
            source=source,
            job_id=uuid4(),
            fetcher=fetcher,
            parser=parser,
            listings=listings,
            freshness=store,
        ),
        fetcher=fetcher,
        parser=parser,
        listings=listings,
        store=store,
        catalogue_parser=catalogue_parser,
        writes=writes,
        fetched=fetched,
    )


async def test_complete_catalogue_skips_unchanged_and_verifies_only_saved_details(
    monkeypatch: pytest.MonkeyPatch, source_data: dict[str, Any]
) -> None:
    unknown, unchanged, changed, stale = (_card(str(i)) for i in range(1, 5))
    pages = {
        TEMPLATE.format(page=1): _page(unknown, unchanged, total_pages=2, count=3),
        TEMPLATE.format(page=2): _page(changed, page=2, total_pages=2, count=3),
        HOUSES.format(page=1): _page(stale, unknown),
    }
    harness = _collector(
        monkeypatch,
        source_data,
        pages,
        backfill_url_templates=[TEMPLATE, HOUSES],
        states={
            unchanged.listing_id: DetailState(unchanged.fingerprint, NOW, False),
            changed.listing_id: DetailState("b" * 64, NOW, False),
            stale.listing_id: DetailState(stale.fingerprint, NOW - timedelta(days=1), False),
        },
    )
    before = datetime.now(UTC)

    await harness.collector.run()

    after = datetime.now(UTC)
    harness.store.enroll.assert_awaited_once_with()
    assert [
        (entry.args[0].url, entry.args[0].page_type)
        for entry in harness.fetcher.fetch.await_args_list
    ] == [
        (TEMPLATE.format(page=1), PageType.PAGINATION),
        (TEMPLATE.format(page=2), PageType.PAGINATION),
        (HOUSES.format(page=1), PageType.PAGINATION),
        (unknown.url, PageType.LISTING),
        (changed.url, PageType.LISTING),
        (stale.url, PageType.LISTING),
    ]
    assert harness.store.sight.await_args_list == [call(page.cards, NOW) for page in pages.values()]
    assert harness.catalogue_parser.call_count == 3
    assert harness.parser.parse.call_args_list == [
        call(ParserInput(url=card.url, content=card.url.encode()))
        for card in (unknown, changed, stale)
    ]
    expected_writes = []
    for card, saved in zip(
        (unknown, changed, stale), harness.listings.save.await_args_list, strict=True
    ):
        assert saved.args[0].source_listing_id == card.listing_id
        assert saved.kwargs == {
            "fetch_id": harness.fetched[card.url].metadata.id,
            "observed_at": NOW,
        }
        expected_writes.extend([call.save(*saved.args, **saved.kwargs), call.verified(card, NOW)])
    harness.store.finish.assert_awaited_once()
    finish = harness.store.finish.await_args.kwargs
    assert finish["job_id"] == harness.collector.job_id
    assert before <= finish["started_at"] <= finish["finished_at"] <= after
    assert harness.writes.mock_calls == [*expected_writes, call.finish(**finish)]
    assert (harness.collector.completed, harness.collector.discovered) == (6, 6)
    assert (harness.collector.skipped, harness.collector.inactive) == (1, 2)


@pytest.mark.parametrize(
    ("failure", "message", "fetch_count"),
    [
        ("catalogue-fetch", "catalogue unavailable", 2),
        ("catalogue-parse", "invalid catalogue", 2),
        ("page-budget", "page budget", 1),
        ("url-budget", "URL budget", 1),
        ("repeated-page", "repeated a page", 2),
        ("wrong-page", "wrong page", 2),
        ("catalogue-redirect", "catalogue redirected", 2),
        ("second-template", "invalid catalogue", 2),
    ],
)
async def test_partial_or_failed_catalogue_never_finishes(
    monkeypatch: pytest.MonkeyPatch,
    source_data: dict[str, Any],
    failure: str,
    message: str,
    fetch_count: int,
) -> None:
    first, second = _card("1"), _card("2")
    first_url, second_url = TEMPLATE.format(page=1), TEMPLATE.format(page=2)
    pages = {
        first_url: _page(first, total_pages=2),
        second_url: _page(second, page=2, total_pages=2),
    }
    updates: dict[str, Any] = {}
    errors: dict[str, Exception] = {}
    redirects: dict[str, str] = {}
    if failure == "catalogue-fetch":
        errors[second_url] = RuntimeError("catalogue unavailable")
    elif failure == "catalogue-parse":
        pages[second_url] = ValueError("invalid catalogue")
    elif failure == "page-budget":
        updates["max_catalogue_pages"] = 1
    elif failure == "url-budget":
        updates["max_urls_per_crawl"] = 1
    elif failure == "repeated-page":
        pages[second_url] = _page(_card("1", "b" * 64), page=2, total_pages=2)
    elif failure == "wrong-page":
        pages[second_url] = _page(second, page=1, total_pages=2)
    elif failure == "catalogue-redirect":
        redirects[second_url] = first_url
    elif failure == "second-template":
        updates["backfill_url_templates"] = [TEMPLATE, HOUSES]
        pages[first_url] = _page(first)
        pages[HOUSES.format(page=1)] = ValueError("invalid catalogue")
    harness = _collector(
        monkeypatch,
        source_data,
        pages,
        states={first.listing_id: DetailState(first.fingerprint, NOW, False)},
        fetch_errors=errors,
        redirects=redirects,
        **updates,
    )

    with pytest.raises((RuntimeError, ValueError), match=message):
        await harness.collector.run()

    harness.store.enroll.assert_awaited_once_with()
    harness.store.sight.assert_awaited_once_with((first,), NOW)
    harness.store.finish.assert_not_awaited()
    harness.store.verified.assert_not_awaited()
    harness.listings.save.assert_not_awaited()
    harness.parser.parse.assert_not_called()
    assert harness.fetcher.fetch.await_count == fetch_count
    assert harness.collector.completed == 1
    assert harness.collector.inactive == 0


async def test_url_budget_includes_detail_requests(
    monkeypatch: pytest.MonkeyPatch, source_data: dict[str, Any]
) -> None:
    card = _card()
    harness = _collector(
        monkeypatch,
        source_data,
        {TEMPLATE.format(page=1): _page(card)},
        max_urls_per_crawl=1,
    )

    with pytest.raises(ValueError, match="URL budget"):
        await harness.collector.run()

    harness.fetcher.fetch.assert_awaited_once()
    harness.store.sight.assert_awaited_once_with((card,), NOW)
    harness.listings.save.assert_not_awaited()
    harness.store.verified.assert_not_awaited()
    harness.store.finish.assert_not_awaited()


@pytest.mark.parametrize(
    "failure",
    [
        "fetch",
        "parse",
        "no-listing",
        "required-field",
        "wrong-id",
        "wrong-source",
        "invalid-canonical",
        "save",
        "verify",
    ],
)
async def test_failed_detail_is_not_verified_or_used_to_finish_a_sweep(
    monkeypatch: pytest.MonkeyPatch, source_data: dict[str, Any], failure: str
) -> None:
    card = _card()
    harness = _collector(
        monkeypatch,
        source_data,
        {TEMPLATE.format(page=1): _page(card)},
        fetch_errors={card.url: RuntimeError("detail failed")} if failure == "fetch" else {},
    )
    if failure == "parse":
        harness.parser.parse.side_effect = ValueError("detail failed")
    elif failure in {
        "no-listing",
        "required-field",
        "wrong-id",
        "wrong-source",
        "invalid-canonical",
    }:
        result = harness.parser.parse.side_effect(ParserInput(url=card.url, content=b"detail"))
        listing = result.listing
        issues = ()
        if failure == "no-listing":
            listing = None
        elif failure == "required-field":
            issues = (ParseIssue(field="price", code="required_field_missing", message="missing"),)
        else:
            updates = {
                "wrong-id": {"source_listing_id": "different"},
                "wrong-source": {"source_id": "different"},
                "invalid-canonical": {"canonical_url": "https://example.com/not-a-listing"},
            }
            listing = listing.model_copy(update=updates[failure])
        harness.parser.parse.side_effect = None
        harness.parser.parse.return_value = ParseResult(
            parser_name="mock_listing", listing=listing, issues=issues
        )
    elif failure == "save":
        harness.listings.save.side_effect = RuntimeError("save failed")
    elif failure == "verify":
        harness.store.verified.side_effect = RuntimeError("verification failed")

    with pytest.raises((RuntimeError, ValueError)):
        await harness.collector.run()

    harness.store.finish.assert_not_awaited()
    if failure == "verify":
        harness.listings.save.assert_awaited_once()
        harness.store.verified.assert_awaited_once_with(card, NOW)
    else:
        harness.store.verified.assert_not_awaited()
        if failure == "save":
            harness.listings.save.assert_awaited_once()
        else:
            harness.listings.save.assert_not_awaited()
    assert harness.collector.completed == 1


async def test_later_detail_failure_keeps_verified_success_but_never_finishes(
    monkeypatch: pytest.MonkeyPatch, source_data: dict[str, Any]
) -> None:
    first, second = _card("1"), _card("2")
    harness = _collector(
        monkeypatch,
        source_data,
        {TEMPLATE.format(page=1): _page(first, second)},
        fetch_errors={second.url: RuntimeError("second detail failed")},
    )

    with pytest.raises(RuntimeError, match="second detail failed"):
        await harness.collector.run()

    harness.listings.save.assert_awaited_once()
    assert harness.listings.save.await_args.args[0].source_listing_id == first.listing_id
    harness.store.verified.assert_awaited_once_with(first, NOW)
    harness.store.finish.assert_not_awaited()
    assert harness.collector.completed == 2


@pytest.mark.parametrize("problem", ["overlap", "count-change", "short-coverage"])
async def test_uncertain_coverage_refreshes_seen_details_but_never_delists(
    monkeypatch: pytest.MonkeyPatch, source_data: dict[str, Any], problem: str
) -> None:
    first, second, third, fourth = (_card(str(i)) for i in range(1, 5))
    second_page = (second, third) if problem == "overlap" else (third, fourth)
    first_count = 5 if problem == "short-coverage" else 4
    last_count = 3 if problem == "count-change" else first_count
    harness = _collector(
        monkeypatch,
        source_data,
        {
            TEMPLATE.format(page=1): _page(first, second, total_pages=2, count=first_count),
            TEMPLATE.format(page=2): _page(*second_page, page=2, total_pages=2, count=last_count),
        },
    )
    with pytest.raises(ValueError, match="absence not evaluated"):
        await harness.collector.run()
    assert harness.listings.save.await_count == (3 if problem == "overlap" else 4)
    harness.store.finish.assert_not_awaited()
