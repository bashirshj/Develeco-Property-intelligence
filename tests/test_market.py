import csv
import io
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from real_estate_crawler.geography import MarketGeography
from real_estate_crawler.market import (
    MarketFilters,
    market_csv,
    market_listing_view,
    market_report,
)

NOW = datetime(2026, 11, 23, 12, tzinfo=UTC)


def make_row(identifier: str, **updates: Any) -> dict[str, Any]:
    data = {
        "source_id": "example",
        "source_listing_id": identifier,
        "canonical_url": "https://example.com/" + identifier,
        "property_type": "apartment",
        "status": "for_sale",
        "price": "200000",
        "currency": "EUR",
        "bedrooms": 2,
        "living_area": "100",
        "living_area_unit": "square_meters",
        "address": {"region": "Limassol", "locality": "Test Quarter"},
        "source_payload": {"property_details": {"condition": "Resale"}},
        **updates,
    }
    return market_listing_view(data, listing_id=identifier, observed_at=NOW)


def registry() -> MarketGeography:
    return MarketGeography.model_validate(
        {
            "version": "test-v1",
            "reviewed_by": "Fixture reviewer",
            "reviewed_at": "2026-11-22T10:00:00Z",
            "places": [
                {
                    "id": "city:test",
                    "name": "Test City",
                    "kind": "city",
                    "district": "Limassol",
                    "source_reference": "Fixture city evidence",
                },
                {
                    "id": "area:test",
                    "name": "Test Area",
                    "kind": "area",
                    "district": "Limassol",
                    "parent_id": "city:test",
                    "source_reference": "Fixture area evidence",
                },
                {
                    "id": "neighbourhood:test",
                    "name": "Test Neighbourhood",
                    "kind": "neighbourhood",
                    "district": "Limassol",
                    "parent_id": "area:test",
                    "source_reference": "Fixture neighbourhood evidence",
                },
            ],
            "aliases": [
                {
                    "district": "Limassol",
                    "locality": "Test Quarter",
                    "source_id": "example",
                    "place_id": "neighbourhood:test",
                    "source_reference": "Fixture source-label review",
                }
            ],
        }
    )


def test_current_statistics_have_independent_metric_sample_counts() -> None:
    rows = [make_row(str(i), price=str(100000 + i * 20000)) for i in range(5)]
    rows[0]["size_sqm"] = None
    report = market_report(rows, MarketFilters(min_samples=5), now=NOW)
    cell = report["statistics"][0]
    assert cell["asking_price"]["median"] == 140000
    assert cell["asking_price"]["p25"] == 120000
    assert cell["asking_price"]["p75"] == 160000
    assert cell["asking_price_per_sqm"]["sample_count"] == 4
    assert cell["asking_price_per_sqm"]["median"] is None
    assert cell["asking_price_per_sqm"]["suppressed_reason"] == "insufficient_samples"
    assert cell["missing_size_count"] == 1
    assert report["coverage"]["property_group_count"] == 5


def test_advertised_assets_bedrooms_and_conditions_are_not_pooled() -> None:
    rows = [
        make_row("apartment"),
        make_row("house", property_type="house"),
        make_row("three", bedrooms=3),
        make_row("unknown", bedrooms=None),
        make_row("new", source_payload={"property_details": {"condition": "New build"}}),
        make_row(
            "land",
            property_type="land",
            source_payload={"property_details": {"plot_area_sqm": 2000}},
        ),
    ]
    report = market_report(rows, MarketFilters(), now=NOW)
    assert len(report["statistics"]) == 6
    assert all(cell["asking_price"]["median"] is None for cell in report["statistics"])
    assert {cell["area_basis"] for cell in report["statistics"]} == {"plot", "advertised property"}


def test_freshness_is_per_ad_and_includes_cutoff_but_not_future() -> None:
    rows = [make_row("fresh"), make_row("old"), make_row("boundary"), make_row("future")]
    rows[1]["observed_at"] = (NOW - timedelta(days=31)).isoformat()
    rows[2]["observed_at"] = (NOW - timedelta(days=30)).isoformat()
    rows[3]["observed_at"] = (NOW + timedelta(seconds=1)).isoformat()
    report = market_report(rows, MarketFilters(), now=NOW)
    assert report["coverage"]["fresh_ad_count"] == 2
    assert report["coverage"]["raw_filter_stale_ad_count"] == 1
    assert report["coverage"]["raw_filter_future_observation_ad_count"] == 1
    assert report["statistics"][0]["oldest_detail_observed_at"] == rows[2]["observed_at"]


def test_confirmed_duplicates_count_once_and_unreviewed_ads_remain_separate() -> None:
    rows = [
        make_row("first", price="100000"),
        make_row("second", source_id="other", price="300000"),
        make_row("third", price="300000"),
    ]
    rows[0]["observed_at"] = (NOW - timedelta(days=1)).isoformat()
    rows[0]["group_id"] = rows[1]["group_id"] = "confirmed"
    report = market_report(rows, MarketFilters(), now=NOW)
    assert report["coverage"]["property_group_count"] == 2
    assert report["coverage"]["confirmed_duplicate_ads_removed"] == 1
    assert report["coverage"]["multi_ad_group_count"] == 1
    cell = report["statistics"][0]
    assert cell["ad_count"] == 3
    assert cell["asking_price"]["sample_count"] == 2
    assert cell["source_ad_counts"] == {"example": 2, "other": 1}


@pytest.mark.parametrize("group_by", ["city", "neighbourhood"])
def test_unreviewed_city_or_neighbourhood_is_not_invented(group_by: str) -> None:
    rows = [make_row(str(i)) for i in range(10)]
    report = market_report(rows, MarketFilters(group_by=group_by), now=NOW)
    cell = report["statistics"][0]
    assert cell["place_id"] is None
    assert cell["name"] == "Unresolved"
    assert cell["asking_price"]["suppressed_reason"] == "unresolved_geography"
    assert report["coverage"]["unresolved_geography_group_count"] == 10
    assert report["location_review_queue"][0]["ad_count"] == 10


@pytest.mark.parametrize(
    "group_by, name",
    [("city", "Test City"), ("area", "Test Area"), ("neighbourhood", "Test Neighbourhood")],
)
def test_reviewed_lineage_and_provenance_are_used(group_by: str, name: str) -> None:
    rows = [make_row(str(i)) for i in range(10)]
    report = market_report(rows, MarketFilters(group_by=group_by), geography=registry(), now=NOW)
    cell = report["statistics"][0]
    assert cell["name"] == name
    assert cell["geography_basis"] == "reviewed_source_label"
    assert cell["asking_price"]["median"] == 200000
    assert "Fixture source-label review" in cell["source_references"]
    assert report["location_review_queue"] == []
    assert report["geography_registry"]["version"] == "test-v1"
    assert len(report["geography_registry"]["sha256"]) == 64


def test_homonymous_areas_in_different_districts_do_not_merge() -> None:
    rows = [
        make_row("one"),
        make_row("two", address={"region": "Nicosia", "locality": "Test Quarter"}),
    ]
    report = market_report(rows, MarketFilters(), now=NOW)
    assert len(report["statistics"]) == 2
    assert len({cell["place_id"] for cell in report["statistics"]}) == 2


def test_raw_places_do_not_inherit_legacy_potentially_ambiguous_aliases() -> None:
    rows = [
        make_row("one", address={"region": "Nicosia", "locality": "Potami"}),
        make_row("two", address={"region": "Nicosia", "locality": "Potamia"}),
    ]
    report = market_report(rows, MarketFilters(), now=NOW)
    assert len(report["statistics"]) == 2
    assert {cell["name"] for cell in report["statistics"]} == {"Potami", "Potamia"}


def test_unknown_district_has_no_geographic_price_estimate() -> None:
    rows = [
        make_row(str(i), address={"region": "Not a district", "locality": "Test Quarter"})
        for i in range(10)
    ]
    report = market_report(rows, MarketFilters(group_by="district"), now=NOW)
    assert report["statistics"][0]["asking_price"]["suppressed_reason"] == "unresolved_geography"


def test_prices_do_not_use_stored_ratios_or_invent_missing_sizes() -> None:
    rows = [
        make_row(str(i), property_type="land", living_area="400", price="500000") for i in range(10)
    ]
    for row in rows:
        row["price_per_sqm"] = 999999
    report = market_report(rows, MarketFilters(), now=NOW)
    cell = report["statistics"][0]
    assert cell["asking_price"]["median"] == 500000
    assert cell["asking_price_per_sqm"]["sample_count"] == 0
    assert cell["advertised_size_sqm"]["sample_count"] == 0


def test_nonpositive_prices_are_excluded_but_ads_are_counted() -> None:
    rows = [
        make_row("zero", price="0"),
        make_row("missing", price=None),
        make_row("ok", price="200000"),
    ]
    report = market_report(rows, MarketFilters(), now=NOW)
    cell = report["statistics"][0]
    assert cell["asking_price"]["sample_count"] == 1
    assert cell["missing_price_count"] == 2
    assert cell["ad_count"] == 3


def test_outliers_are_flagged_not_silently_removed() -> None:
    rows = [make_row(str(i), price="200000") for i in range(9)] + [
        make_row("outlier", price="9000000")
    ]
    cell = market_report(rows, MarketFilters(), now=NOW)["statistics"][0]
    assert cell["asking_price"]["sample_count"] == 10
    assert cell["asking_price"]["iqr_outlier_count"] == 1
    assert cell["asking_price"]["median"] == 200000


def test_sale_currency_district_asset_filters_do_not_mix_populations() -> None:
    rows = [
        make_row("yes"),
        make_row("rent", status="for_rent"),
        make_row("sold", status="sold"),
        make_row("usd", currency="USD"),
        make_row("house", property_type="house"),
        make_row("nicosia", address={"region": "Nicosia", "locality": "Test Quarter"}),
    ]
    filters = MarketFilters(district="Limassol", asset_type="apartment")
    report = market_report(rows, filters, now=NOW)
    assert report["coverage"]["raw_filter_matching_ad_count"] == 1
    assert report["coverage"]["property_group_count"] == 1


@pytest.mark.parametrize(
    "updates",
    [
        {"min_samples": 4},
        {"max_age_days": 0},
        {"currency": "eur"},
        {"district": "Invented"},
        {"status": "for_rent"},
        {"group_by": "municipality"},
    ],
)
def test_invalid_options_are_rejected(updates: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        MarketFilters(**updates)


def test_csv_is_standalone_and_spreadsheet_safe() -> None:
    rows = [make_row("one", address={"region": "Limassol", "locality": "=DANGEROUS()"})]
    report = market_report(rows, MarketFilters(), now=NOW)
    text = market_csv(report)
    assert text.startswith("\ufeff")
    record = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))[0]
    assert record["name"] == "'=DANGEROUS()"
    assert record["asking_price_sample_count"] == "1"
    assert record["asking_price_median"] == ""
    assert record["asking_price_suppressed_reason"] == "insufficient_samples"
    assert record["as_of"] == NOW.isoformat()
    assert "not verified completed transactions" in record["price_basis"]
    assert "representativeness" in record["sampling_basis"]
    json.dumps(report, allow_nan=False)


def test_empty_report_is_valid() -> None:
    report = market_report([], MarketFilters(), now=NOW)
    assert report["statistics"] == []
    assert report["coverage"]["property_group_count"] == 0
    assert len(market_csv(report).splitlines()) == 1


def test_html_only_legacy_places_are_kept_raw_and_separate() -> None:
    rows = [
        make_row(
            f"{place}-{i}",
            source_id="bazaraki",
            address=None,
            source_payload={"bazaraki_html": {"location": f"Nicosia — {place}"}},
        )
        for place in ("Potami", "Potamia")
        for i in range(5)
    ]
    report = market_report(rows, MarketFilters(), now=NOW)
    assert len(report["statistics"]) == 2
    assert {cell["name"] for cell in report["statistics"]} == {
        "Nicosia — Potami",
        "Nicosia — Potamia",
    }
    assert all(cell["asking_price"]["median"] is None for cell in report["statistics"])


def test_district_filter_does_not_resurrect_an_older_duplicate_location() -> None:
    old = make_row("old", price="100000")
    old["observed_at"] = (NOW - timedelta(days=1)).isoformat()
    new = make_row("new", price="300000", address={"region": "Nicosia", "locality": "Test Quarter"})
    old["group_id"] = new["group_id"] = "confirmed"
    rows = [old, new]
    all_districts = market_report(rows, MarketFilters(group_by="district"), now=NOW)
    assert all_districts["statistics"][0]["district"] == "Nicosia"
    limassol = market_report(rows, MarketFilters(district="Limassol"), now=NOW)
    assert limassol["coverage"]["property_group_count"] == 0
    assert limassol["coverage"]["fresh_ad_count"] == 0
    nicosia = market_report(rows, MarketFilters(district="Nicosia"), now=NOW)
    assert nicosia["coverage"]["property_group_count"] == 1
    assert nicosia["coverage"]["fresh_ad_count"] == 2


def test_city_only_assignment_stays_in_neighbourhood_review_queue() -> None:
    data = registry().model_dump()
    data["aliases"][0]["place_id"] = "city:test"
    geography = MarketGeography.model_validate(data)
    report = market_report(
        [make_row(str(i)) for i in range(10)],
        MarketFilters(group_by="neighbourhood"),
        geography=geography,
        now=NOW,
    )
    assert report["coverage"]["unresolved_geography_group_count"] == 10
    assert report["location_review_queue"][0]["ad_count"] == 10
    assert report["statistics"][0]["asking_price"]["median"] is None
