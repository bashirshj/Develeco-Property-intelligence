import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from real_estate_crawler.parsing import (
    AreaUnit,
    BazarakiParser,
    ListingStatus,
    ParserInput,
    PropertyType,
)

FIXTURE = Path(__file__).parent / "fixtures" / "json_ld" / "bazaraki.html"
URL = "https://www.bazaraki.com/adv/5617599_2-bedroom-apartment-for-sale/"


def test_enriches_json_ld_with_bazaraki_property_details() -> None:
    result = BazarakiParser().parse(ParserInput(url=URL, content=FIXTURE.read_bytes()))

    assert result.listing is not None
    listing = result.listing
    assert listing.source_id == "bazaraki"
    assert listing.source_listing_id == "5617599"
    assert listing.property_type == PropertyType.APARTMENT
    assert listing.status == ListingStatus.FOR_SALE
    assert listing.price == Decimal("445000")
    assert listing.currency == "EUR"
    assert listing.bedrooms == 2
    assert listing.bathrooms == Decimal("2")
    assert listing.living_area == Decimal("87")
    assert listing.living_area_unit == AreaUnit.SQUARE_METERS
    assert listing.address is not None
    assert listing.address.locality == "Limassol — Ekali"
    assert listing.source_updated_at == datetime(2026, 10, 22, tzinfo=UTC)
    assert listing.source_payload["bazaraki_html"] == {
        "details": {
            "property area": "87 m²",
            "bedrooms": "2",
            "bathrooms": "2",
            "parking": "Covered",
        },
        "location": "Limassol — Ekali",
    }


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("Real Estate for sale > Plots of land", PropertyType.LAND),
        ("Real Estate for sale > Prefabricated houses", PropertyType.HOUSE),
        ("Real Estate for sale > Commercial property", PropertyType.OTHER),
        ("Real Estate for sale > Residential buildings", PropertyType.OTHER),
        ("Real Estate for sale > Unrecognized category", PropertyType.UNKNOWN),
        (None, PropertyType.UNKNOWN),
        (["Plots of land"], PropertyType.UNKNOWN),
    ],
)
def test_classifies_generic_products_from_source_category(
    category: object, expected: PropertyType
) -> None:
    payload = {"@type": "Product", "sku": "123", "category": category}
    content = f'<script type="application/ld+json">{json.dumps(payload)}</script>'.encode()

    result = BazarakiParser().parse(ParserInput(url=URL, content=content))

    assert result.listing is not None
    assert result.listing.property_type == expected
    assert result.listing.source_payload["category"] == category


def test_category_does_not_override_specific_schema_type() -> None:
    payload = {
        "@type": ["Product", "Apartment"],
        "sku": "123",
        "category": "Real Estate for sale > Plots of land",
    }
    content = f'<script type="application/ld+json">{json.dumps(payload)}</script>'.encode()

    result = BazarakiParser().parse(ParserInput(url=URL, content=content))

    assert result.listing is not None
    assert result.listing.property_type == PropertyType.APARTMENT


@pytest.mark.parametrize("field", ["bedrooms", "bathrooms"])
@pytest.mark.parametrize("value", ["5+", "5 +"])
def test_does_not_convert_lower_bound_room_counts_to_exact_values(field: str, value: str) -> None:
    payload = {"@type": ["Product", "House"], "sku": "123"}
    content = (
        f'<script type="application/ld+json">{json.dumps(payload)}</script>'
        f"<dl><dt>{field}</dt><dd>{value}</dd></dl>"
    ).encode()

    result = BazarakiParser().parse(ParserInput(url=URL, content=content))

    assert result.listing is not None
    assert getattr(result.listing, field) is None
    assert result.listing.source_payload["bazaraki_html"]["details"][field] == value
    assert len(result.issues) == 1
    assert result.issues[0].field == field
    assert result.issues[0].code == "non_exact_value"
