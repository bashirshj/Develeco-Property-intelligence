import csv
import io
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from real_estate_crawler.web.analytics import (
    Filters,
    dashboard_data,
    export_csv,
    listing_view,
    plot_square_meters,
    stored_metrics,
    summary,
    trend_points,
    view_from_metrics,
)

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)


def make_row(identifier: str = "one", **updates: Any) -> dict[str, Any]:
    data = {
        "source_id": "bazaraki",
        "source_listing_id": identifier,
        "canonical_url": f"https://www.bazaraki.com/adv/{identifier}_test/",
        "property_type": "apartment",
        "status": "for_sale",
        "price": "200000",
        "currency": "EUR",
        "bedrooms": 2,
        "bathrooms": None,
        "living_area": "100",
        "living_area_unit": "square_meters",
        "address": {"locality": "Limassol — Ekali"},
        "source_payload": {
            "name": "Apartment in Ekali",
            "category": "Real Estate for sale > Apartments",
            "bazaraki_html": {"details": {"bathrooms": "5+", "condition": "Resale"}},
        },
        **updates,
    }
    return listing_view(data, listing_id=identifier, observed_at=NOW)


def test_area_prices_use_valid_advertised_size_without_inventing_fields() -> None:
    row = make_row()
    assert row["price_per_sqm"] == 2000
    assert row["district"] == "Limassol"
    assert row["area"] == "Ekali"
    assert row["location"] == "Limassol — Ekali"
    assert row["condition"] == "Resale"
    assert row["bathrooms"] is None
    assert row["bathrooms_as_listed"] == "5+"
    assert row["area_basis"] == "advertised property"
    assert make_row(living_area="0")["price_per_sqm"] is None
    assert make_row(living_area_unit=None)["price_per_sqm"] is None
    assert make_row(price=None)["price_per_sqm"] is None


def test_land_uses_plot_area_and_never_building_area() -> None:
    row = make_row(
        property_type="land",
        living_area="999",
        source_payload={"bazaraki_html": {"details": {"plot area": "2000 m²"}}},
    )
    assert row["price_per_sqm"] == 100
    assert row["size_sqm"] == 2000
    assert row["area_basis"] == "plot"
    assert make_row(property_type="land")["price_per_sqm"] is None


@pytest.mark.parametrize("raw", ["1,234 m²", "-100 m²", "100", "100 acres", "nan m²", None])
def test_plot_area_does_not_guess_ambiguous_units_or_numbers(raw: Any) -> None:
    assert plot_square_meters(raw) is None


@pytest.mark.parametrize(
    "district", ["Nicosia", "Limassol", "Larnaca", "Paphos", "Famagusta", "Kyrenia"]
)
def test_generic_agency_apartment_uses_explicit_address_and_details(district: str) -> None:
    row = make_row(
        source_id="agency",
        canonical_url="https://agency.example/listings/one",
        address={"region": district, "locality": "Source-reported locality"},
        source_payload={
            "name": "Agency apartment",
            "category": "Apartments",
            "property_details": {
                "condition": "New build",
                "bathrooms_as_listed": "2+",
                "plot_area_sqm": 500,
            },
        },
    )
    assert row["source"] == "agency"
    assert row["title"] == "Agency apartment"
    assert row["source_category"] == "Apartments"
    assert row["district"] == district
    assert row["area"] == "Source-reported locality"
    assert row["location"] == f"{district} — Source-reported locality"
    assert row["condition"] == "New build"
    assert row["bathrooms_as_listed"] == "2+"
    assert row["bathrooms"] is None
    assert row["plot_sqm"] == 500
    assert row["size_sqm"] == 100
    assert row["price_per_sqm"] == 2000
    result = dashboard_data([row], [row], Filters(condition="New build"), now=NOW)
    assert result["summary"]["count"] == 1
    assert result["options"]["districts"] == [district]
    assert result["options"]["conditions"] == ["New build"]


def test_explicit_region_does_not_guess_missing_or_rewrite_separate_locality() -> None:
    row = make_row(address={"region": "Paphos", "locality": None})
    assert row["district"] == "Paphos"
    assert row["area"] is None
    assert row["location"] == "Paphos"
    row = make_row(address={"region": "Paphos", "locality": "Limassol — Ekali"})
    assert row["district"] == "Paphos"
    assert row["area"] == "Limassol — Ekali"
    assert row["location"] == "Paphos — Limassol — Ekali"


@pytest.mark.parametrize("region", ["Unknown district", "Limassol District", ["Limassol"], 123, {}])
def test_unknown_explicit_region_is_not_inferred_from_locality(region: Any) -> None:
    row = make_row(address={"region": region, "locality": "Limassol — Ekali"})
    assert row["district"] is None
    assert row["area"] == "Limassol — Ekali"
    assert row["location"] == "Limassol — Ekali"
    assert dashboard_data([row], [row], Filters(), now=NOW)["options"]["districts"] == []


@pytest.mark.parametrize("address", [None, {"region": None, "locality": "Limassol — Ekali"}])
def test_legacy_geography_with_missing_region_or_html_only_location(address: Any) -> None:
    row = make_row(
        address=address,
        source_payload={"bazaraki_html": {"location": "Limassol — Ekali"}},
    )
    assert (row["district"], row["area"], row["location"]) == (
        "Limassol",
        "Ekali",
        "Limassol — Ekali",
    )


@pytest.mark.parametrize("region", [None, "", "Unknown district"])
@pytest.mark.parametrize("locality", ["Limassol", "Limassol — Ekali", "Unverified place"])
def test_generic_geography_requires_an_explicit_known_district(region: Any, locality: str) -> None:
    row = make_row(
        source_id="agency",
        address={"region": region, "locality": locality},
        source_payload={"property_details": {}},
    )
    assert row["district"] is None
    assert row["area"] == row["location"] == locality


def test_generic_land_uses_only_explicit_normalized_plot_area() -> None:
    row = make_row(
        source_id="developer",
        property_type="land",
        living_area="999",
        source_payload={"property_details": {"plot_area_sqm": 2500.5}},
    )
    assert row["plot_sqm"] == row["size_sqm"] == 2500.5
    assert row["price_per_sqm"] == pytest.approx(200000 / 2500.5)
    assert row["area_basis"] == "plot"
    for property_details in ({}, {"plot_area_sqm": 0}):
        row = make_row(
            property_type="land",
            living_area="999",
            source_payload={"property_details": property_details},
        )
        assert row["size_sqm"] is None
        assert row["price_per_sqm"] is None
        assert row["plot_sqm"] == property_details.get("plot_area_sqm")


@pytest.mark.parametrize(
    "generic",
    [
        {"plot_area_sqm": 4000},
        {"condition": "New build"},
        {"bathrooms_as_listed": "2+"},
        {"plot_area_sqm": 4000, "condition": "New build", "bathrooms_as_listed": "2+"},
        {"plot_area_sqm": None, "condition": None, "bathrooms_as_listed": None},
        {"condition": "", "bathrooms_as_listed": ""},
    ],
)
def test_generic_fields_override_legacy_values_only_when_present(generic: dict[str, Any]) -> None:
    row = make_row(
        property_type="land",
        source_payload={
            "property_details": generic,
            "bazaraki_html": {
                "details": {"plot area": "2000 m²", "condition": "Resale", "bathrooms": "5+"}
            },
        },
    )
    assert row["plot_sqm"] == generic.get("plot_area_sqm", 2000)
    assert row["condition"] == generic.get("condition", "Resale")
    assert row["bathrooms_as_listed"] == generic.get("bathrooms_as_listed", "5+")


@pytest.mark.parametrize(
    "value",
    [None, True, -1, float("nan"), float("inf"), float("-inf"), 10**400, "2000", "2000 m²", [], {}],
)
def test_invalid_generic_plot_area_does_not_fall_back_to_legacy_or_building(value: Any) -> None:
    row = make_row(
        property_type="land",
        source_payload={
            "property_details": {"plot_area_sqm": value},
            "bazaraki_html": {"details": {"plot area": "2000 m²"}},
        },
    )
    assert row["plot_sqm"] is None
    assert row["size_sqm"] is None
    assert row["price_per_sqm"] is None


@pytest.mark.parametrize("value", [None, True, 123, ["Resale"], {"name": "Resale"}])
def test_invalid_generic_text_fields_do_not_fall_back_to_legacy(value: Any) -> None:
    row = make_row(
        source_payload={
            "property_details": {"condition": value, "bathrooms_as_listed": value},
            "bazaraki_html": {"details": {"condition": "Resale", "bathrooms": "5+"}},
        }
    )
    assert row["condition"] is None
    assert row["bathrooms_as_listed"] is None
    assert dashboard_data([row], [row], Filters(), now=NOW)["options"]["conditions"] == []


@pytest.mark.parametrize("value", [None, True, 123, "bad metadata", ["bad metadata"]])
@pytest.mark.parametrize(
    "field", ["source_payload", "bazaraki_html", "details", "property_details", "address"]
)
def test_malformed_metadata_containers_do_not_break_analytics(field: str, value: Any) -> None:
    if field in {"source_payload", "address"}:
        updates = {field: value}
    elif field == "details":
        updates = {"source_payload": {"bazaraki_html": {"details": value}}}
    else:
        updates = {"source_payload": {field: value}}
    row = make_row(**updates)
    assert dashboard_data([row], [row], Filters(), now=NOW)["summary"]["count"] == 1
    assert export_csv([row], Filters())


def test_malformed_metadata_values_do_not_break_api_serialization() -> None:
    row = make_row(
        property_type=[],
        price="1e400",
        living_area="1e400",
        address={"region": "Limassol", "locality": ["Ekali"]},
        source_payload={
            "name": {"text": "Not a string"},
            "bazaraki_html": {
                "location": ["Limassol"],
                "details": {"plot area": [], "condition": ["Resale"], "bathrooms": {}},
            },
        },
    )
    assert row["asset_type"] == "other"
    assert row["title"] == "Other · one"
    assert row["area"] is None
    assert row["price"] is row["size_sqm"] is row["price_per_sqm"] is None
    assert row["condition"] is row["bathrooms_as_listed"] is None
    result = dashboard_data([row], [row], Filters(), now=NOW)
    assert result["options"]["conditions"] == []
    json.dumps(result, allow_nan=False)


def test_extreme_generic_plot_size_does_not_produce_nonfinite_price_per_sqm() -> None:
    row = make_row(
        property_type="land",
        source_payload={"property_details": {"plot_area_sqm": 5e-324}},
    )
    assert row["plot_sqm"] == 5e-324
    assert row["price_per_sqm"] is None
    json.dumps(dashboard_data([row], [row], Filters(), now=NOW), allow_nan=False)


def test_square_feet_conversion() -> None:
    row = make_row(living_area="1000", living_area_unit="square_feet")
    assert row["size_sqm"] == pytest.approx(92.90304)


def test_unrecognized_geography_is_not_assigned_to_a_district() -> None:
    row = make_row(address={"locality": "Unverified place"})
    assert row["district"] is None
    assert row["area"] == "Unverified place"


def test_median_is_per_listing_not_ratio_of_totals_and_assets_are_not_mixed() -> None:
    rows = [make_row("one"), make_row("two", price="400000", living_area="400")]
    assert summary(rows)["median_price"] == 300000
    assert summary(rows)["median_price_per_sqm"] == 1500
    assert (
        summary([*rows, make_row("three", property_type="house")])["median_price_per_sqm"] is None
    )
    assert summary([])["median_price"] is None


def test_filters_grouping_pagination_and_currency() -> None:
    rows = [
        make_row("one"),
        make_row("two", price="350000"),
        make_row("three", address={"locality": "Paphos — Tala"}),
        make_row("four", currency="USD"),
    ]
    filters = Filters(
        district="Limassol",
        asset_type="apartment",
        min_price=100000,
        sort="price_desc",
        page_size=1,
    )
    result = dashboard_data(rows, rows, filters, now=NOW)
    assert result["summary"]["count"] == 2
    assert result["summary"]["small_sample"]
    assert result["listings"][0]["id"] == "two"
    assert result["pagination"]["total"] == 2
    assert result["areas"][0]["name"] == "Limassol"
    assert result["options"]["areas"] == ["Ekali"]
    assert result["summary"]["history_dates"] == 1


def test_empty_search_and_nullable_descending_sort() -> None:
    rows = [make_row("missing", price=None), make_row("valid")]
    sorted_result = dashboard_data(rows, [], Filters(sort="price_desc"), now=NOW)
    assert [r["id"] for r in sorted_result["listings"]] == ["valid", "missing"]
    result = dashboard_data(rows, [], Filters(q="not present"), now=NOW)
    assert result["summary"]["count"] == 0
    assert result["areas"] == result["listings"] == result["trends"] == []


def test_daily_history_deduplicates_using_historical_not_current_geography() -> None:
    older = make_row()
    older["observed_at"] = "2026-10-27T09:00:00+00:00"
    later = {**older, "price": 250000, "observed_at": "2026-10-27T14:00:00+00:00"}
    relocated = {
        **later,
        "district": "Paphos",
        "area": "Tala",
        "observed_at": "2026-10-28T09:00:00+00:00",
    }
    points = trend_points([later, older, relocated], Filters(district="Limassol"), NOW)
    assert len(points) == 1
    assert points[0]["date"] == "2026-10-27"
    assert points[0]["count"] == 1
    assert points[0]["median_price"] == 250000
    assert trend_points([older], Filters(days=1), NOW) == []


@pytest.mark.parametrize("category", [["Plots of land"], 123, {"name": "Apartments"}, None])
def test_non_text_source_categories_do_not_break_analytics(category: Any) -> None:
    row = make_row(source_payload={"category": category})
    assert row["asset_type"] == "apartment"
    assert row["source_category"] == ""
    assert dashboard_data([row], [row], Filters(), now=NOW)["summary"]["count"] == 1


def test_history_uses_sale_status_at_each_latest_daily_observation() -> None:
    sale = make_row("sale")
    rental = make_row("rental", status="for_rent", price="1000")
    points = trend_points([sale, rental], Filters(), NOW)
    assert points[0]["count"] == 1
    assert points[0]["median_price"] == 200000
    earlier_sale = {**sale, "observed_at": "2026-10-28T10:00:00+00:00"}
    later_rental = {**sale, "status": "for_rent", "observed_at": "2026-10-29T15:00:00+00:00"}
    points = trend_points([earlier_sale, sale, later_rental], Filters(), NOW)
    assert [point["date"] for point in points] == ["2026-10-28"]
    assert points[0]["median_price"] == 200000


def test_export_obeys_filters_and_escapes_spreadsheet_formulas() -> None:
    row = make_row()
    row["title"] = '=HYPERLINK("bad")'
    result = export_csv(
        [row, make_row("two", property_type="house")], Filters(asset_type="apartment")
    )
    exported = list(csv.DictReader(io.StringIO(result.lstrip("\ufeff"))))
    assert len(exported) == 1
    assert exported[0]["title"].startswith("'=")
    assert exported[0]["bathrooms_as_listed"] == "5+"
    assert exported[0]["source_listing_id"] == "one"
    assert exported[0]["source"] == "bazaraki"


def test_csv_and_history_keep_source_provenance_for_shared_source_listing_ids() -> None:
    rows = [
        make_row("one"),
        make_row("agency-one", source_id="agency", source_listing_id="one"),
    ]
    exported = list(csv.DictReader(io.StringIO(export_csv(rows, Filters()).lstrip("\ufeff"))))
    assert [(row["source"], row["source_listing_id"]) for row in exported] == [
        ("bazaraki", "one"),
        ("agency", "one"),
    ]
    assert trend_points(rows, Filters(), NOW)[0]["count"] == 2
    assert dashboard_data(rows, rows, Filters(), now=NOW)["summary"]["count"] == 2


@pytest.mark.parametrize(
    "values",
    [
        {"min_price": 100, "max_price": 1},
        {"min_area": 100, "max_area": 1},
        {"asset_type": "imaginary"},
        {"days": 0},
        {"page_size": 10000},
        {"min_price": float("nan")},
    ],
)
def test_rejects_invalid_filter_ranges(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Filters(**values)


def test_stored_metrics_round_trip_without_request_fields() -> None:
    row = make_row("stored")
    metrics = stored_metrics(row)
    assert set(metrics) == set(row) - {
        "id",
        "group_id",
        "duplicate_count",
        "agency_listings",
        "observed_at",
    }

    restored = view_from_metrics(metrics, listing_id="restored", observed_at=NOW)
    assert restored == {
        **metrics,
        "id": "restored",
        "group_id": "restored",
        "observed_at": NOW.isoformat(),
        "duplicate_count": 1,
        "agency_listings": [
            {
                "id": "restored",
                "source": "bazaraki",
                "source_listing_id": "stored",
                "title": "Apartment in Ekali",
                "url": "https://www.bazaraki.com/adv/stored_test/",
                "price": 200000.0,
                "currency": "EUR",
                "observed_at": NOW.isoformat(),
            }
        ],
    }
    assert dashboard_data([restored], [restored], Filters(), now=NOW)["summary"]["count"] == 1


def test_district_wrappers_merge_before_grouping() -> None:
    legacy = make_row("legacy", address={"locality": "Limassol — Germasogeia"})
    agency = make_row(
        "agency",
        source_id="agency",
        address={"region": "Limassol", "locality": "Germasogeia, Limassol"},
        source_payload={"name": "Agency flat", "category": "Apartments"},
    )
    assert (legacy["district"], legacy["area"]) == ("Limassol", "Germasogeia")
    assert (agency["district"], agency["area"]) == ("Limassol", "Germasogeia")
    result = dashboard_data([legacy, agency], [legacy, agency], Filters(), now=NOW)
    assert result["options"]["areas"] == ["Germasogeia"]
    assert [(group["name"], group["count"]) for group in result["areas"]] == [("Limassol", 2)]
