from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from real_estate_crawler.parsing import (
    AreaUnit,
    JsonLdParser,
    ListingStatus,
    ParseResult,
    ParserInput,
    PropertyType,
)

FIXTURES = Path(__file__).parent / "fixtures" / "json_ld"


def parse_fixture(name: str, url: str) -> ParseResult:
    parser = JsonLdParser(source_id="example")
    return parser.parse(ParserInput(url=url, content=(FIXTURES / name).read_bytes()))


def test_extracts_residence_and_tolerates_malformed_block() -> None:
    result = parse_fixture("residence.html", "https://example.com/properties/home")

    assert result.listing is not None
    listing = result.listing
    assert listing.source_listing_id == "ABC-123"
    assert str(listing.canonical_url) == "https://example.com/properties/home"
    assert listing.property_type == PropertyType.HOUSE
    assert listing.status == ListingStatus.FOR_SALE
    assert listing.price == Decimal("540000")
    assert listing.currency == "USD"
    assert listing.bedrooms == 3
    assert listing.bathrooms == Decimal("2.5")
    assert listing.living_area == Decimal("1850")
    assert listing.living_area_unit == AreaUnit.SQUARE_FEET
    assert listing.address is not None
    assert listing.address.street_address == "10 Main Street"
    assert listing.address.unit == "4"
    assert listing.latitude == Decimal("39.7817")
    assert listing.longitude == Decimal("-89.6501")
    assert listing.source_updated_at == datetime(2026, 10, 20, 12, 30, tzinfo=UTC)
    assert any(issue.code == "invalid_json" for issue in result.issues)


def test_extracts_graph_references_and_nested_offer() -> None:
    result = parse_fixture("graph.html", "https://example.com/properties/graph")

    assert result.listing is not None
    listing = result.listing
    assert listing.source_listing_id == "APT-9"
    assert listing.property_type == PropertyType.APARTMENT
    assert listing.status == ListingStatus.SOLD
    assert listing.price == Decimal("275000")
    assert listing.currency == "EUR"
    assert listing.living_area == Decimal("92")
    assert listing.living_area_unit == AreaUnit.SQUARE_METERS
    assert listing.address is not None
    assert listing.address.street_address == "25 Harbor Road, Limassol"
    assert listing.source_updated_at == datetime(2026, 10, 1, 9, 0, tzinfo=UTC)


def test_returns_partial_record_with_field_level_errors() -> None:
    result = parse_fixture("invalid.html", "https://example.com/properties/partial")

    assert result.listing is not None
    listing = result.listing
    assert listing.price == Decimal("410000")
    assert listing.currency == "EUR"
    assert listing.bedrooms is None
    assert listing.latitude is None
    assert listing.longitude == Decimal("33")
    assert {(issue.field, issue.code) for issue in result.issues} >= {
        ("bedrooms", "invalid_value"),
        ("latitude", "validation_error"),
    }


def test_reports_missing_json_ld() -> None:
    parser = JsonLdParser(source_id="example")

    result = parser.parse(
        ParserInput(url="https://example.com/properties/home", content=b"<html></html>")
    )

    assert result.listing is None
    assert result.issues[0].code == "not_found"
