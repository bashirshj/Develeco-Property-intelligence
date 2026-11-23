from datetime import UTC, datetime, timedelta, timezone
from typing import Any, get_args

import pytest
from pydantic import ValidationError

from real_estate_crawler.geography import (
    QUARTER_ALIASES,
    MarketAlias,
    MarketGeography,
    MarketPlace,
    PlaceKind,
    canonical_area,
)


# All places and crosswalks here are fictional reviewed market groupings.
def _place(
    place_id: str = "sample:city",
    kind: PlaceKind = "city",
    parent_id: str | None = None,
    district: str = "Limassol",
) -> dict[str, Any]:
    return {
        "id": place_id,
        "name": f"  Fictional {place_id}  ",
        "kind": kind,
        "district": district,
        "parent_id": parent_id,
        "source_reference": "  Fictional market review, table 1  ",
    }


def _alias(
    locality: str = "Sample City Label",
    place_id: str = "sample:city",
    source_id: str | None = None,
    district: str = "Limassol",
    source_reference: str = "  Fictional crosswalk, table 2  ",
) -> dict[str, Any]:
    return {
        "district": district,
        "locality": locality,
        "source_id": source_id,
        "place_id": place_id,
        "source_reference": source_reference,
    }


@pytest.fixture
def reviewed_data() -> dict[str, Any]:
    return {
        "version": "  fictional-v1  ",
        "reviewed_by": "  Fictional reviewer  ",
        "reviewed_at": datetime(2026, 10, 23, tzinfo=UTC),
        "places": [
            _place(),
            _place("sample:area", "area", "sample:city"),
            _place("sample:neighbourhood", "neighbourhood", "sample:area"),
        ],
        "aliases": [
            _alias(),
            _alias("Sample Basin Label", "sample:area"),
            _alias("  Sample Lantern Label  ", "sample:neighbourhood"),
        ],
    }


@pytest.mark.parametrize(
    ("locality", "expected"),
    [
        ("Sample City Label", {"city": "sample:city"}),
        ("Sample Basin Label", {"area": "sample:area", "city": "sample:city"}),
        (
            "  SÁMPLE  LANTERN\tLABEL  ",
            {
                "neighbourhood": "sample:neighbourhood",
                "area": "sample:area",
                "city": "sample:city",
            },
        ),
    ],
)
def test_resolves_only_reviewed_lineage(reviewed_data, locality, expected) -> None:
    geography = MarketGeography.model_validate(reviewed_data)
    result = geography.resolve(district="  LIMÁSSOL  ", locality=locality, source_id="sample-feed")
    assert {kind: place.id for kind, place in result.items()} == expected
    assert (
        geography.assignment_reference(
            district="Limassol", locality=locality, source_id="sample-feed"
        )
        == "Fictional crosswalk, table 2"
    )
    result.clear()
    assert geography.resolve(district="Limassol", locality=locality, source_id="sample-feed")


def test_models_strip_text_use_tuples_and_rebuild_private_indexes(reviewed_data) -> None:
    geography = MarketGeography.model_validate(reviewed_data)
    assert set(get_args(PlaceKind)) == {"city", "area", "neighbourhood"}
    assert geography.version == "fictional-v1"
    assert geography.reviewed_by == "Fictional reviewer"
    assert geography.places[0].name == "Fictional sample:city"
    assert geography.places[0].source_reference == "Fictional market review, table 1"
    assert geography.aliases[-1].locality == "Sample Lantern Label"
    assert geography.aliases[0].source_id is None
    assert isinstance(geography.places, tuple)
    assert isinstance(geography.aliases, tuple)
    assert set(geography.model_dump()) == {
        "version",
        "reviewed_by",
        "reviewed_at",
        "places",
        "aliases",
    }
    restored = MarketGeography.model_validate_json(geography.model_dump_json())
    assert restored.resolve(
        district="Limassol", locality="Sample Basin Label", source_id="sample-feed"
    ) == {"area": geography.places[1], "city": geography.places[0]}


@pytest.mark.parametrize(
    ("district", "locality", "source_id"),
    [
        (None, "Sample City Label", "sample-feed"),
        ("", "Sample City Label", "sample-feed"),
        ("  ", "Sample City Label", "sample-feed"),
        ("Unknown district", "Sample City Label", "sample-feed"),
        ("Larnaca", "Sample City Label", "sample-feed"),
        ("Limassol", None, "sample-feed"),
        ("Limassol", "", "sample-feed"),
        ("Limassol", " \t ", "sample-feed"),
        ("Limassol", "Sample City Labl", "sample-feed"),
        ("Limassol", "Fictional sample:city", "sample-feed"),
        ("Limassol", "Limassol", "sample-feed"),
        ("Limassol", "Sample City Label", ""),
        ("Limassol", "Sample City Label", " \t "),
    ],
)
def test_missing_unknown_or_ambiguous_labels_do_not_infer_places(
    reviewed_data, district, locality, source_id
) -> None:
    geography = MarketGeography.model_validate(reviewed_data)
    assert geography.resolve(district=district, locality=locality, source_id=source_id) == {}
    assert (
        geography.assignment_reference(district=district, locality=locality, source_id=source_id)
        is None
    )


def test_district_homonyms_remain_separate(reviewed_data) -> None:
    reviewed_data["places"].append(_place("other:area", "area", district="Larnaca"))
    reviewed_data["aliases"].append(_alias("Sample Basin Label", "other:area", district="Larnaca"))
    geography = MarketGeography.model_validate(reviewed_data)
    assert (
        geography.resolve(
            district="Limassol", locality="Sample Basin Label", source_id="sample-feed"
        )["area"].id
        == "sample:area"
    )
    assert geography.resolve(
        district="Larnaca", locality="Sample Basin Label", source_id="sample-feed"
    ) == {"area": geography.places[-1]}
    assert (
        geography.resolve(district=None, locality="Sample Basin Label", source_id="sample-feed")
        == {}
    )


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("Limassol - Sample Spelling", "Sample Canonical"),
        ("Sample Spelling", "Sample Canonical"),
    ],
)
def test_raw_aliases_do_not_use_generic_area_transformations(
    reviewed_data, monkeypatch, raw, canonical
) -> None:
    monkeypatch.setitem(QUARTER_ALIASES, "sample spelling", "Sample Canonical")
    reviewed_data["aliases"] = [_alias(raw)]
    geography = MarketGeography.model_validate(reviewed_data)
    assert canonical_area(raw, "Limassol") == canonical
    assert geography.resolve(district="Limassol", locality=raw, source_id="sample-feed")
    assert geography.resolve(district="Limassol", locality=canonical, source_id="sample-feed") == {}
    if raw != "Sample Spelling":
        assert (
            geography.resolve(
                district="Limassol", locality="Sample Spelling", source_id="sample-feed"
            )
            == {}
        )


def test_source_specific_aliases_can_disambiguate_identical_raw_labels(reviewed_data) -> None:
    reviewed_data["aliases"] = [
        _alias("Shared Sample Label", "sample:city", "sample-feed-a"),
        _alias("Shared Sample Label", "sample:area", "sample-feed-b"),
    ]
    geography = MarketGeography.model_validate(reviewed_data)
    assert set(
        geography.resolve(
            district="Limassol", locality="Shared Sample Label", source_id="sample-feed-a"
        )
    ) == {"city"}
    assert set(
        geography.resolve(
            district="Limassol", locality="Shared Sample Label", source_id="sample-feed-b"
        )
    ) == {"area", "city"}
    for source_id in ("sample-feed-c", "SAMPLE-FEED-A"):
        assert (
            geography.resolve(
                district="Limassol", locality="Shared Sample Label", source_id=source_id
            )
            == {}
        )
        assert (
            geography.assignment_reference(
                district="Limassol", locality="Shared Sample Label", source_id=source_id
            )
            is None
        )


def test_global_and_agreeing_source_aliases_use_specific_provenance(reviewed_data) -> None:
    reviewed_data["aliases"] = [
        _alias(source_reference="Fictional global citation"),
        _alias(source_id="sample-feed", source_reference="https://example.invalid/review"),
    ]
    geography = MarketGeography.model_validate(reviewed_data)
    for source_id, citation in (
        ("sample-feed", "https://example.invalid/review"),
        ("another-feed", "Fictional global citation"),
    ):
        assert geography.resolve(
            district="Limassol", locality="Sample City Label", source_id=source_id
        ) == {"city": geography.places[0]}
        assert (
            geography.assignment_reference(
                district="Limassol", locality="Sample City Label", source_id=source_id
            )
            == citation
        )


@pytest.mark.parametrize("source_id", [None, "sample-feed"])
@pytest.mark.parametrize("place_id", ["sample:city", "sample:area"])
def test_duplicate_normalized_aliases_are_rejected(reviewed_data, source_id, place_id) -> None:
    reviewed_data["aliases"] = [
        _alias("Sample Label", source_id=source_id),
        _alias("  SÁMPLE\tLABEL ", place_id, source_id),
    ]
    with pytest.raises(ValidationError, match="Duplicate normalized"):
        MarketGeography.model_validate(reviewed_data)


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_global_and_source_aliases_are_rejected(reviewed_data, reverse) -> None:
    reviewed_data["aliases"] = [
        _alias("Sample Label"),
        _alias("Sámple Label", "sample:area", "sample-feed"),
    ][:: -1 if reverse else 1]
    with pytest.raises(ValidationError, match="Conflicting global"):
        MarketGeography.model_validate(reviewed_data)


@pytest.mark.parametrize(
    ("problem", "error"),
    [
        ("duplicate", "Duplicate market place ID"),
        ("missing_parent", "Missing parent"),
        ("missing_alias_place", "Missing alias market place"),
        ("cross_district_parent", "Cross-district parent"),
        ("cross_district_alias", "Cross-district alias"),
    ],
)
def test_invalid_references_are_rejected(reviewed_data, problem, error) -> None:
    if problem == "duplicate":
        reviewed_data["places"].append(dict(reviewed_data["places"][0]))
    elif problem == "missing_parent":
        reviewed_data["places"][1]["parent_id"] = "sample:missing"
    elif problem == "missing_alias_place":
        reviewed_data["aliases"][0]["place_id"] = "sample:missing"
    elif problem == "cross_district_parent":
        reviewed_data["places"][1]["district"] = "Larnaca"
    else:
        reviewed_data["aliases"][0]["district"] = "Larnaca"
    with pytest.raises(ValidationError, match=error):
        MarketGeography.model_validate(reviewed_data)


@pytest.mark.parametrize("cycle", ["self", "two", "three"])
def test_parent_cycles_are_rejected(reviewed_data, cycle) -> None:
    if cycle == "self":
        reviewed_data["places"][0]["parent_id"] = "sample:city"
    elif cycle == "two":
        reviewed_data["places"][0]["parent_id"] = "sample:area"
    else:
        reviewed_data["places"][0]["parent_id"] = "sample:neighbourhood"
    with pytest.raises(ValidationError, match="Parent cycle"):
        MarketGeography.model_validate(reviewed_data)


@pytest.mark.parametrize(
    ("kind", "parent_id", "error"),
    [
        ("city", "sample:city", "city must have no parent"),
        ("city", "sample:area", "city must have no parent"),
        ("area", "sample:area", "area parent must be a city"),
        ("area", "sample:neighbourhood", "area parent must be a city"),
        ("neighbourhood", None, "neighbourhood needs an area or city parent"),
        ("neighbourhood", "sample:neighbourhood", "neighbourhood needs an area or city parent"),
    ],
)
def test_bad_hierarchy_levels_are_rejected(reviewed_data, kind, parent_id, error) -> None:
    reviewed_data["places"].append(_place("sample:bad-level", kind, parent_id))
    with pytest.raises(ValidationError, match=error):
        MarketGeography.model_validate(reviewed_data)


@pytest.mark.parametrize(
    ("kind", "parent_id", "expected_kinds"),
    [("area", None, {"area"}), ("neighbourhood", "sample:city", {"neighbourhood", "city"})],
)
def test_partial_reviewed_hierarchies_do_not_invent_missing_levels(
    reviewed_data, kind, parent_id, expected_kinds
) -> None:
    reviewed_data["places"].append(_place("sample:partial", kind, parent_id))
    reviewed_data["aliases"].append(_alias("Sample Partial Label", "sample:partial"))
    geography = MarketGeography.model_validate(reviewed_data)
    assert (
        set(
            geography.resolve(
                district="Limassol", locality="Sample Partial Label", source_id="sample-feed"
            )
        )
        == expected_kinds
    )


@pytest.mark.parametrize(
    ("model", "field", "value"),
    [
        (MarketPlace, "id", ""),
        (MarketPlace, "id", "UPPER"),
        (MarketPlace, "id", "sample_underscore"),
        (MarketPlace, "id", "sámple"),
        (MarketPlace, "id", " sample "),
        (MarketPlace, "id", "x" * 129),
        (MarketPlace, "name", " \t "),
        (MarketPlace, "name", None),
        (MarketPlace, "kind", "municipality"),
        (MarketPlace, "district", "limassol"),
        (MarketPlace, "district", "Unknown district"),
        (MarketPlace, "parent_id", ""),
        (MarketPlace, "source_reference", " \t "),
        (MarketAlias, "district", "Unknown district"),
        (MarketAlias, "locality", " \t "),
        (MarketAlias, "locality", None),
        (MarketAlias, "source_id", ""),
        (MarketAlias, "source_id", "UPPER"),
        (MarketAlias, "source_id", "sample_feed"),
        (MarketAlias, "source_id", "x" * 64),
        (MarketAlias, "place_id", ""),
        (MarketAlias, "place_id", "INVALID"),
        (MarketAlias, "source_reference", " \t "),
        (MarketGeography, "version", " \t "),
        (MarketGeography, "reviewed_by", " \t "),
        (MarketGeography, "reviewed_at", datetime(2026, 10, 23)),
        (MarketGeography, "reviewed_at", "2026-10-23T00:00:00"),
    ],
)
def test_empty_or_invalid_values_are_rejected(reviewed_data, model, field, value) -> None:
    data = _place() if model is MarketPlace else _alias() if model is MarketAlias else reviewed_data
    data[field] = value
    with pytest.raises(ValidationError):
        model.model_validate(data)


@pytest.mark.parametrize("model", [MarketPlace, MarketAlias, MarketGeography])
def test_models_are_frozen_and_forbid_extra_fields(reviewed_data, model) -> None:
    data = _place() if model is MarketPlace else _alias() if model is MarketAlias else reviewed_data
    instance = model.model_validate(data)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        model.model_validate({**data, "official_boundary": True})
    field = next(iter(model.model_fields))
    with pytest.raises(ValidationError, match="frozen_instance"):
        setattr(instance, field, getattr(instance, field))


def test_empty_reviewed_catalogue_and_non_utc_aware_review_are_valid(reviewed_data) -> None:
    reviewed_data.update(
        places=(),
        aliases=(),
        reviewed_at=datetime(2026, 10, 23, tzinfo=timezone(timedelta(hours=2))),
    )
    geography = MarketGeography.model_validate(reviewed_data)
    assert geography.reviewed_at.utcoffset() == timedelta(hours=2)
    assert (
        geography.resolve(
            district="Limassol", locality="Sample City Label", source_id="sample-feed"
        )
        == {}
    )
