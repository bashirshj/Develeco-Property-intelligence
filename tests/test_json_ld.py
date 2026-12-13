import json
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
from real_estate_crawler.parsing.quality import is_excluded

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


TITLE_URL = "https://example.com/property/1"


def title_page(name: str, about: dict | None = None) -> ParseResult:
    node: dict = {
        "@context": "https://schema.org",
        "@type": "RealEstateListing",
        "url": TITLE_URL,
        "name": name,
        "identifier": "1",
        "offers": {"@type": "Offer", "price": 100000, "priceCurrency": "EUR"},
    }
    if about is not None:
        node["about"] = about
    content = (
        f'<html><head><script type="application/ld+json">{json.dumps(node)}</script>'
        "</head><body></body></html>"
    ).encode()
    return JsonLdParser(source_id="example").parse(ParserInput(url=TITLE_URL, content=content))


def test_title_supplies_the_type_when_the_graph_has_no_about_node() -> None:
    result = title_page("House Agios Dometios, Nicosia")

    assert result.listing is not None
    assert result.listing.property_type == PropertyType.HOUSE


def test_title_type_word_is_found_after_leading_adjectives() -> None:
    result = title_page(
        "Residential Plot, Mazotos, Larnaca",
        {
            "@type": "Place",
            "additionalProperty": [
                {"@type": "PropertyValue", "name": "Plot size", "value": 500, "unitCode": "MTK"}
            ],
        },
    )

    assert result.listing is not None
    assert result.listing.property_type == PropertyType.LAND
    assert result.listing.source_payload["property_details"]["plot_area_sqm"] == 500.0


def test_graph_type_wins_over_a_bedroom_count_title() -> None:
    result = title_page("2 Bedroom Apartment, Nicosia", {"@type": "House"})

    assert result.listing is not None
    assert result.listing.property_type == PropertyType.HOUSE


def test_title_without_a_type_word_stays_unknown() -> None:
    result = title_page("Investment Opportunity, Nicosia")

    assert result.listing is not None
    assert result.listing.property_type == PropertyType.UNKNOWN


def test_commercial_titles_are_excluded_from_the_residential_scope() -> None:
    for name in (
        "Shop with Mezzanine, Metropolis Mall Area, Larnaca",
        "Restaurant, For Sale, Paphos, Coral Bay",
    ):
        result = title_page(name)

        assert result.listing is None, name
        assert is_excluded(result), name
        assert result.issues[0].field == "property_type"


def test_commercial_is_excluded_even_when_a_plot_size_is_present() -> None:
    result = title_page(
        "Shop with Mezzanine, Larnaca",
        {
            "@type": "Place",
            "additionalProperty": [
                {"@type": "PropertyValue", "name": "Plot size", "value": 500, "unitCode": "MTK"}
            ],
        },
    )

    assert result.listing is None
    assert is_excluded(result)


def test_residential_title_word_before_a_commercial_one_is_kept() -> None:
    result = title_page("House with Shop, Nicosia")

    assert result.listing is not None
    assert result.listing.property_type == PropertyType.HOUSE
