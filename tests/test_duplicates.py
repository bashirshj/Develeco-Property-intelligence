import csv
import io
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from real_estate_crawler.web.analytics import (
    Filters,
    dashboard_data,
    export_csv,
    listing_view,
    trend_points,
)
from real_estate_crawler.web.duplicates import (
    candidates,
    group_map,
    group_rows,
    match_features,
    member,
)

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
LONG_TEXT = "Spacious apartment with verified sea views and covered parking. " * 4
IMAGES = (
    "https://cdn1.bazaraki.com/media/cache1/aa/bb/one.webp",
    "https://cdn1.bazaraki.com/media/cache1/cc/dd/two.webp",
)


def decision(left: int, right: int, value: str = "same_property") -> SimpleNamespace:
    return SimpleNamespace(
        left_id=UUID(int=left),
        right_id=UUID(int=right),
        decision=value,
        reviewed_at=NOW,
    )


def listing(
    identifier: str,
    *,
    source: str = "bazaraki",
    source_listing_id: str | None = None,
    observed_at: datetime = NOW,
    price: str | None = "200000",
    size: str = "100",
    images: tuple[str, ...] = (),
    description: str = "",
    details: dict[str, Any] | None = None,
    address: dict[str, Any] | None = None,
    property_type: str = "apartment",
    bedrooms: int | None = 2,
    title: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": title or f"Ad {identifier}",
        "category": "Apartments",
        "image": [{"url": url} for url in images],
        "bazaraki_html": {"details": details or {}},
        "property_details": {},
    }
    if description:
        payload["description"] = description
    data = {
        "source_id": source,
        "source_listing_id": source_listing_id or identifier,
        "canonical_url": f"https://www.bazaraki.com/adv/{identifier}/",
        "property_type": property_type,
        "status": "for_sale",
        "price": price,
        "currency": "EUR",
        "bedrooms": bedrooms,
        "bathrooms": None,
        "living_area": size,
        "living_area_unit": "square_meters",
        "address": address or {"locality": "Limassol — Ekali"},
        "source_payload": payload,
    }
    view = listing_view(data, listing_id=identifier, observed_at=observed_at)
    view["_match"] = match_features(data)
    return view


def apply_groups(rows: list[dict[str, Any]], mapping: dict[str, str]) -> list[dict[str, Any]]:
    for row in rows:
        row["group_id"] = mapping.get(row["id"], row["id"])
    return rows


def test_group_map_is_transitive_and_ignores_different_property_edges() -> None:
    mapping = group_map([decision(1, 2), decision(2, 3), decision(4, 5, "different_property")])
    assert mapping[str(UUID(int=1))] == mapping[str(UUID(int=2))] == mapping[str(UUID(int=3))]
    assert mapping[str(UUID(int=4))] == str(UUID(int=4))
    assert mapping[str(UUID(int=5))] == str(UUID(int=5))


def test_group_rows_uses_latest_observation_and_keeps_every_ad() -> None:
    older = listing("a", price="200000")
    newer = {**listing("b", price="250000"), "observed_at": "2026-10-29T13:00:00+00:00"}
    older["group_id"] = newer["group_id"] = str(UUID(int=1))
    [group] = group_rows([older, newer])
    assert group["id"] == "b"
    assert group["price"] == 250000
    assert group["duplicate_count"] == 2
    assert [ad["id"] for ad in group["agency_listings"]] == ["a", "b"]
    assert "group_id" in group and "_match" not in group
    assert older["price"] == 200000


def test_group_representative_ties_break_on_identifier() -> None:
    first = listing("a")
    second = listing("b")
    first["group_id"] = second["group_id"] = str(UUID(int=1))
    [group] = group_rows([second, first])
    assert group["id"] == "b"


def test_dashboard_counts_confirmed_group_once_but_reports_raw_ads() -> None:
    rows = apply_groups(
        [listing("a"), listing("b", price="250000"), listing("c", price="300000")],
        {"b": "a"},
    )
    result = dashboard_data(rows, rows, Filters(), now=NOW)
    assert result["summary"]["count"] == 2
    assert result["summary"]["raw_listing_count"] == 3
    assert result["summary"]["duplicates_removed"] == 1
    assert result["summary"]["median_price"] == 275000
    assert result["coverage"]["total_listings"] == 3
    assert result["coverage"]["unique_properties"] == 2
    assert result["coverage"]["duplicates_removed"] == 1
    assert "administrator-confirmed" in result["coverage"]["duplication_basis"]
    assert result["pagination"]["total"] == 2


def test_filters_search_and_export_see_all_group_ads_but_one_representative() -> None:
    rows = apply_groups(
        [
            listing("a", price="200000", title="Sea view flat"),
            listing("b", price="250000", title="Seafront apartment"),
            listing("c", price="90000", title="Other flat"),
        ],
        {"b": "a"},
    )
    assert dashboard_data(rows, [], Filters(min_price=240000), now=NOW)["summary"]["count"] == 1
    searched = dashboard_data(rows, [], Filters(q="Sea view"), now=NOW)
    assert [row["id"] for row in searched["listings"]] == ["b"]
    assert searched["listings"][0]["price"] == 250000
    exported = list(
        csv.DictReader(io.StringIO(export_csv(rows, Filters(q="Seaview, Ekali")).lstrip("\ufeff")))
    )
    assert exported == []
    exported = list(
        csv.DictReader(io.StringIO(export_csv(rows, Filters(q="Seafront")).lstrip("\ufeff")))
    )
    assert len(exported) == 1
    assert exported[0]["group_id"] == "a"
    assert exported[0]["duplicate_count"] == "2"
    assert exported[0]["agency_listings"] == "bazaraki:a; bazaraki:b"


def test_history_keeps_latest_genuine_observation_per_ad_then_one_per_property() -> None:
    day = "2026-10-28T09:00:00+00:00"
    rows = apply_groups(
        [
            {**listing("a", price="200000"), "observed_at": day},
            {**listing("b", price="240000"), "observed_at": "2026-10-28T15:00:00+00:00"},
        ],
        {"b": "a"},
    )
    points = trend_points(rows, Filters(), NOW)
    assert len(points) == 1
    assert points[0]["count"] == 1
    assert points[0]["raw_listing_count"] == 2
    assert points[0]["median_price"] == 240000


def test_candidates_do_not_merge_on_weak_resemblance() -> None:
    rows = [listing("a"), listing("b", price="210000")]
    assert candidates(rows, [])["candidate_count"] == 0


def test_candidates_do_not_treat_shared_marketing_copy_as_enough() -> None:
    rows = [
        listing("a", description=LONG_TEXT, images=IMAGES[:1]),
        listing("b", price="205000", description=LONG_TEXT, images=IMAGES[1:]),
    ]
    assert candidates(rows, [])["candidate_count"] == 0


def test_candidates_require_a_shared_photo_set_not_a_few_renders() -> None:
    unique_a = tuple(f"https://cdn1.bazaraki.com/media/cache1/aa/bb/a-{i}.webp" for i in range(4))
    unique_b = tuple(f"https://cdn1.bazaraki.com/media/cache1/cc/dd/b-{i}.webp" for i in range(4))
    rows = [
        listing("a", images=IMAGES + unique_a),
        listing("b", price="205000", images=IMAGES + unique_b),
    ]
    assert candidates(rows, [])["candidate_count"] == 0


def test_candidates_keep_description_with_a_matching_floor_as_possible() -> None:
    rows = [
        listing("a", description=LONG_TEXT, details={"floor": "3"}),
        listing("b", price="205000", description=LONG_TEXT, details={"floor": "3"}),
    ]
    [candidate] = candidates(rows, [])["candidates"]
    assert candidate["confidence"] == "possible"


def test_candidates_use_shared_images_as_strong_evidence() -> None:
    rows = [
        listing("a", images=IMAGES),
        listing("b", price="210000", images=IMAGES, observed_at=NOW),
    ]
    result = candidates(rows, [])
    assert result["candidate_count"] == 1
    [candidate] = result["candidates"]
    assert candidate["confidence"] == "strong"
    assert any("two identical source image URLs" in item for item in candidate["evidence"])
    assert "_match" not in candidate["left"] and "_match" not in candidate["right"]


def test_candidates_accept_possible_matches_with_two_weaker_signals() -> None:
    shared = {"reference number": "REF-9", "floor": "2"}
    rows = [
        listing("a", images=IMAGES[:1], details=shared),
        listing("b", price="205000", images=IMAGES[:1], details=shared),
    ]
    [candidate] = candidates(rows, [])["candidates"]
    assert candidate["confidence"] == "possible"
    assert [item.split(" (")[0] for item in candidate["evidence"]] == [
        "Same locality, property type and near-equal advertised area",
        "Same advertised agency reference",
        "Same stated floor",
    ]


@pytest.mark.parametrize(
    "conflict",
    [
        {"district": "Paphos"},
        {"asset_type": "house"},
        {"bedrooms": 3},
        {"details": {"floor": "5"}},
    ],
)
def test_candidates_respect_known_conflicts(conflict: dict[str, Any]) -> None:
    other: dict[str, Any] = {"images": IMAGES}
    first: dict[str, Any] = {"images": IMAGES}
    if "district" in conflict:
        other["address"] = {"region": "Paphos", "locality": "Tala"}
    if "asset_type" in conflict:
        other["property_type"] = "house"
    if "bedrooms" in conflict:
        other["bedrooms"] = 3
    if "details" in conflict:
        first["details"] = {"floor": "2"}
        other["details"] = conflict["details"]
    rows = [listing("a", **first), listing("b", **other)]
    assert candidates(rows, [])["candidate_count"] == 0


def test_reviewed_pairs_are_not_proposed_again() -> None:
    rows = [listing(str(UUID(int=1)), images=IMAGES), listing(str(UUID(int=2)), images=IMAGES)]
    pair = decision(1, 2, "different_property")
    result = candidates(rows, [pair])
    assert result["candidate_count"] == 0
    assert len(result["reviews"]) == 1


def test_candidate_limit_keeps_full_count() -> None:
    rows = [listing(f"{index:02d}", images=IMAGES) for index in range(6, 11)]
    result = candidates(rows, [], limit=3)
    assert result["candidate_count"] == 10
    assert len(result["candidates"]) == 3


def test_match_features_ignore_unsafe_images_and_short_descriptions() -> None:
    data = {
        "source_payload": {
            "image": [
                "javascript:alert(1)",
                "https://user:pass@example.com/one.jpg",
                "https://example.com/ok.jpg",
                {"url": "not a url"},
            ],
            "description": "short",
        },
        "address": {"street_address": "  "},
    }
    features = match_features(data)
    assert len(features["images"]) == 1
    assert features["description"] == ""
    assert features["street"] == ""


def test_group_member_exposes_only_public_asking_fields() -> None:
    assert set(member(listing("a"))) == {
        "id",
        "source",
        "source_listing_id",
        "title",
        "url",
        "price",
        "currency",
        "observed_at",
    }
