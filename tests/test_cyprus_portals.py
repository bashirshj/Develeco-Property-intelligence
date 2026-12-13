import json
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from bs4 import BeautifulSoup, Tag

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.frontier import PageType
from real_estate_crawler.parsing.cyprus_portals import DomParser, HomeParser
from real_estate_crawler.parsing.models import (
    AreaUnit,
    ListingStatus,
    ParseResult,
    ParserInput,
    PropertyType,
)
from real_estate_crawler.parsing.registry import SourceParser

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "cyprus_portals"
URLS = {
    "dom": "https://dom.com.cy/en/catalog/sale/245262/",
    "home": "https://home.cy/real-estate-for-sale/villa-for-sale-in-paphos-278362",
}
PRIMARY = {"dom": "dom-commercial", "home": "home-villa"}


def _parser(source: str) -> SourceParser:
    return DomParser() if source == "dom" else HomeParser()


def _soup(source: str, fixture: str | None = None) -> BeautifulSoup:
    return BeautifulSoup(
        (FIXTURES / f"{fixture or PRIMARY[source]}.html").read_bytes(), "html.parser"
    )


def _tag(soup: BeautifulSoup, selector: str) -> Tag:
    tag = soup.select_one(selector)
    assert tag is not None
    return tag


def _parse(soup: BeautifulSoup, source: str, url: str | None = None) -> ParseResult:
    return _parser(source).parse(ParserInput(url=url or URLS[source], content=str(soup).encode()))


def _schema(soup: BeautifulSoup) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(_tag(soup, 'script[type="application/ld+json"]').text))


def _set_schema(soup: BeautifulSoup, schema: dict[str, Any]) -> None:
    _tag(soup, 'script[type="application/ld+json"]').string = json.dumps(schema)


def test_dom_commercial_uses_visible_type_and_reverses_source_address_labels() -> None:
    result = _parse(_soup("dom"), "dom")
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert (listing.source_id, listing.source_listing_id) == ("dom", "245262")
    assert str(listing.canonical_url) == URLS["dom"]
    assert listing.property_type == PropertyType.COMMERCIAL
    assert listing.status == ListingStatus.FOR_SALE
    assert (listing.price, listing.currency) == (Decimal("487000"), "EUR")
    assert (listing.bedrooms, listing.bathrooms) == (None, None)
    assert (listing.living_area, listing.living_area_unit) == (Decimal(169), AreaUnit.SQUARE_METERS)
    assert listing.address is not None
    assert (listing.address.region, listing.address.locality, listing.address.country) == (
        "Larnaca",
        "Spyrou Kyprianou",
        "CY",
    )
    assert listing.source_payload == {
        "name": "New office in Larnaca / Spyrou Kyprianou №245262",
        "category": "Commercial",
        "property_details": {"area_label": "living area", "price_qualifier": "+ VAT"},
    }


def test_home_villa_uses_listing_id_not_agency_reference_and_covered_area_only() -> None:
    result = _parse(_soup("home"), "home")
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert (listing.source_id, listing.source_listing_id) == ("home-cy", "278362")
    assert str(listing.canonical_url) == URLS["home"]
    assert listing.property_type == PropertyType.HOUSE
    assert listing.status == ListingStatus.FOR_SALE
    assert (listing.price, listing.currency) == (Decimal("2300000"), "EUR")
    assert (listing.bedrooms, listing.bathrooms) == (5, Decimal(6))
    assert listing.living_area == Decimal(364)
    assert listing.living_area_unit == AreaUnit.SQUARE_METERS
    assert listing.address is not None
    assert (listing.address.region, listing.address.locality) == ("Paphos", "Konia")
    assert listing.source_payload["property_details"] == {
        "condition": "Off plan",
        "plot_area_sqm": 863.0,
        "bathrooms_as_listed": "6",
        "area_label": "covered area",
        "price_qualifier": "plus VAT",
    }
    assert "24160" not in json.dumps(listing.source_payload)


@pytest.mark.parametrize(
    ("source", "fixture", "property_type", "price", "area", "bedrooms", "plot"),
    [
        ("dom", "dom-penthouse", PropertyType.APARTMENT, 444000, 80, 2, None),
        ("dom", "dom-house", PropertyType.HOUSE, 560000, 110, 3, 295),
        ("home", "home-maisonette", PropertyType.TOWNHOUSE, 230000, 75, 2, None),
        ("home", "home-penthouse", PropertyType.APARTMENT, 215000, 115, 3, 137),
    ],
)
def test_additional_verified_catalogue_detail_shapes(
    source: str,
    fixture: str,
    property_type: PropertyType,
    price: int,
    area: int,
    bedrooms: int,
    plot: int | None,
) -> None:
    soup = _soup(source, fixture)
    url = str(_tag(soup, 'link[rel="canonical"]').get("href"))
    result = _parse(soup, source, url)
    assert result.issues == ()
    assert result.listing is not None
    assert result.listing.property_type == property_type
    assert result.listing.price == price
    assert result.listing.living_area == area
    assert result.listing.bedrooms == bedrooms
    assert result.listing.source_payload["property_details"].get("plot_area_sqm") == plot


@pytest.mark.parametrize("source", ["dom", "home"])
@pytest.mark.parametrize("kind", ["rental", "catalogue", "foreign", "id", "http", "credentials"])
def test_rejects_wrong_request_identity(source: str, kind: str) -> None:
    url = URLS[source]
    if kind == "rental":
        url = url.replace("/sale/", "/rent/").replace(
            "real-estate-for-sale", "real-estate-for-rent"
        )
    elif kind == "catalogue":
        url = url.rsplit("/", 2)[0] + "/" if source == "dom" else url.rsplit("/", 1)[0]
    elif kind == "foreign":
        url = url.replace("dom.com.cy", "foreign.example").replace("home.cy", "foreign.example")
    elif kind == "id":
        url = url.replace("245262", "245263").replace("278362", "278363")
    elif kind == "http":
        url = url.replace("https:", "http:")
    else:
        url = url.replace("https://", "https://someone@")
    assert _parse(_soup(source), source, url).listing is None


@pytest.mark.parametrize("source", ["dom", "home"])
@pytest.mark.parametrize("kind", ["missing", "foreign", "id"])
def test_rejects_wrong_canonical(source: str, kind: str) -> None:
    soup = _soup(source)
    canonical = _tag(soup, 'link[rel="canonical"]')
    if kind == "missing":
        canonical.decompose()
    elif kind == "foreign":
        canonical["href"] = "https://foreign.example/property/123"
    else:
        canonical["href"] = URLS[source].replace("245262", "1").replace("278362", "1")
    assert _parse(soup, source).listing is None


@pytest.mark.parametrize("source", ["dom", "home"])
def test_rejects_visible_id_mismatch(source: str) -> None:
    soup = _soup(source)
    tag = _tag(soup, "h1" if source == "dom" else ".disclaimer li")
    tag.string = "New office №24160" if source == "dom" else "Listing ID: #24160"
    assert _parse(soup, source).listing is None


@pytest.mark.parametrize("source", ["dom", "home"])
def test_requires_visible_sale_evidence_not_generic_navigation_or_instock(source: str) -> None:
    soup = _soup(source)
    if source == "dom":
        _tag(soup, 'nav[aria-label="Breadcrumb"] a[href="/en/catalog/sale/"]').string = "Properties"
    else:
        _tag(soup, "h1").string = "Villa for rent in Paphos"
    _tag(soup, "body").append(BeautifulSoup("<footer>Property for sale</footer>", "html.parser"))
    assert _parse(soup, source).listing is None


@pytest.mark.parametrize("source", ["dom", "home"])
@pytest.mark.parametrize(
    "price",
    [
        "",
        "POA",
        "Price on request",
        "From €487,000",
        "€487,000 - €500,000",
        "€487,000–500,000",
        "€487,000 to 500,000",
        "€487,000+",
        "€0",
        "€NaN",
        "€Infinity",
        "€-487000",
        "€487,00",
        "€487,000/month",
        "Approx. €487,000",
        "€487,000 or €500,000",
    ],
)
def test_rejects_missing_nonfinite_zero_or_ambiguous_visible_prices(
    source: str, price: str
) -> None:
    soup = _soup(source)
    _tag(soup, ".items-baseline" if source == "dom" else ".price").string = price
    result = _parse(soup, source)
    assert result.listing is None
    assert result.issues[0].field == "price"


@pytest.mark.parametrize("source", ["dom", "home"])
@pytest.mark.parametrize("price", ["€487,000.50", "€487 000.50", "EUR 487000.50 plus VAT"])
def test_accepts_unambiguous_formatted_euro_asking_prices(source: str, price: str) -> None:
    soup = _soup(source)
    _tag(soup, ".items-baseline" if source == "dom" else ".price").string = price
    if source == "dom":
        schema = _schema(soup)
        schema["@graph"][0]["mainEntity"]["offers"]["price"] = "487000.50"
        _set_schema(soup, schema)
    result = _parse(soup, source)
    assert result.listing is not None
    assert result.listing.price == Decimal("487000.50")


@pytest.mark.parametrize(
    "price", [None, "from 487000", "487000-500000", 0, float("nan"), float("inf")]
)
def test_dom_rejects_invalid_schema_price_even_with_visible_price(price: object) -> None:
    soup = _soup("dom")
    schema = _schema(soup)
    schema["@graph"][0]["mainEntity"]["offers"]["price"] = price
    _set_schema(soup, schema)
    assert _parse(soup, "dom").listing is None


@pytest.mark.parametrize("node", ["page", "entity", "offer"])
@pytest.mark.parametrize("field", ["url", "@id"])
def test_dom_rejects_foreign_schema_identity(node: str, field: str) -> None:
    soup = _soup("dom")
    schema = _schema(soup)
    page = schema["@graph"][0]
    target = page if node == "page" else page["mainEntity"]
    if node == "offer":
        target = target["offers"]
    target[field] = "https://dom.com.cy/en/catalog/sale/999999/#listing"
    _set_schema(soup, schema)
    assert _parse(soup, "dom").listing is None


def test_dom_resolves_main_entity_and_offer_graph_references() -> None:
    soup = _soup("dom")
    schema = _schema(soup)
    page = schema["@graph"][0]
    entity = page["mainEntity"]
    offer = entity["offers"]
    page["mainEntity"] = {"@id": entity["@id"]}
    entity["offers"] = {"@id": offer["@id"]}
    schema["@graph"].extend([entity, offer])
    _set_schema(soup, schema)
    result = _parse(soup, "dom")
    assert result.listing is not None
    assert result.listing.price == 487000


@pytest.mark.parametrize("source", ["dom", "home"])
def test_does_not_classify_generic_product_or_missing_visible_type(source: str) -> None:
    soup = _soup(source)
    if source == "dom":
        soup = BeautifulSoup(str(soup).replace("Commercial", "Product"), "html.parser")
    else:
        _tag(soup, "h1").string = "Property for sale in Paphos"
    assert _parse(soup, source).listing is None


@pytest.mark.parametrize("source", ["dom", "home"])
def test_rejects_foreign_country(source: str) -> None:
    soup = _soup(source)
    if source == "dom":
        schema = _schema(soup)
        schema["@graph"][0]["mainEntity"]["address"]["addressCountry"] = "FR"
        _set_schema(soup, schema)
    else:
        _tag(soup, ".location").string = "Paris, France"
    assert _parse(soup, source).listing is None


@pytest.mark.parametrize("source", ["dom", "home"])
def test_does_not_guess_district_from_locality(source: str) -> None:
    soup = _soup(source)
    if source == "dom":
        _tag(soup, "button").string = "Konia"
    else:
        _tag(soup, ".location").string = "Konia"
    assert _parse(soup, source).listing is None


@pytest.mark.parametrize("source", ["dom", "home"])
@pytest.mark.parametrize("area", ["364", "364 ft²", "364 hectares", "364-400 m²", "0 m²", "NaN m²"])
def test_rejects_ambiguous_or_non_square_metre_building_area(source: str, area: str) -> None:
    soup = _soup(source)
    old = "169 m²" if source == "dom" else "364 m²"
    soup = BeautifulSoup(str(soup).replace(old, area), "html.parser")
    result = _parse(soup, source)
    assert result.listing is not None
    assert result.listing.living_area is None
    assert result.listing.living_area_unit is None
    assert any(issue.field == "living_area" for issue in result.issues)


@pytest.mark.parametrize("source", ["dom", "home"])
def test_missing_building_area_never_falls_back_to_plot_veranda_or_jsonld_total(
    source: str,
) -> None:
    soup = _soup(source)
    label = "Living area:" if source == "dom" else "Covered area"
    target = soup.find(string=label)
    assert target is not None and target.parent is not None and target.parent.parent is not None
    target.parent.parent.decompose()
    result = _parse(soup, source)
    assert result.listing is not None
    assert result.listing.living_area is None
    if source == "home":
        assert result.listing.source_payload["property_details"]["plot_area_sqm"] == 863


@pytest.mark.parametrize("source", ["dom", "home"])
def test_explicit_land_keeps_only_plot_measurement_and_ignores_template_rooms(source: str) -> None:
    soup = _soup(source)
    if source == "dom":
        soup = BeautifulSoup(str(soup).replace("Commercial", "Land"), "html.parser")
        _tag(soup, "main").append(
            BeautifulSoup("<div><span>Land area:</span><p>1,250 m²</p></div>", "html.parser")
        )
    else:
        _tag(soup, "h1").string = "Land for sale in Paphos"
    result = _parse(soup, source)
    assert result.listing is not None
    assert result.listing.property_type == PropertyType.LAND
    assert result.listing.living_area is None
    assert result.listing.bedrooms is None
    assert result.listing.bathrooms is None
    details = result.listing.source_payload["property_details"]
    assert details["plot_area_sqm"] == (1250 if source == "dom" else 863)
    assert "bathrooms_as_listed" not in details


@pytest.mark.parametrize("source", ["dom", "home"])
@pytest.mark.parametrize("field", ["bedrooms", "bathrooms"])
def test_preserves_lower_bound_room_counts_as_text_not_numbers(source: str, field: str) -> None:
    soup = _soup(source, "dom-house" if source == "dom" else None)
    label = (
        ("Bedrooms count:" if source == "dom" else "Bedrooms")
        if field == "bedrooms"
        else ("Bathrooms:" if source == "dom" else "Bathrooms")
    )
    target = soup.find(string=label)
    assert target is not None and target.parent is not None
    value = target.parent.find_next_sibling()
    assert isinstance(value, Tag)
    value.string = "5 +"
    url = str(_tag(soup, 'link[rel="canonical"]').get("href"))
    result = _parse(soup, source, url)
    assert result.listing is not None
    assert getattr(result.listing, field) is None
    assert result.listing.source_payload["property_details"][f"{field}_as_listed"] == "5 +"
    assert any(issue.field == field and issue.code == "non_exact_value" for issue in result.issues)


@pytest.mark.parametrize("source", ["dom", "home"])
def test_recognizes_explicit_residential_building_without_template_rooms(source: str) -> None:
    soup = _soup(source)
    if source == "dom":
        soup = BeautifulSoup(str(soup).replace("Commercial", "Residential building"), "html.parser")
    else:
        _tag(soup, "h1").string = "Residential building for sale in Paphos"
    result = _parse(soup, source)
    assert result.listing is not None
    assert result.listing.property_type == PropertyType.RESIDENTIAL_BUILDING
    assert result.listing.bedrooms is None
    assert result.listing.bathrooms is None


@pytest.mark.parametrize("source", ["dom", "home"])
def test_catalogue_and_http_200_challenge_bodies_are_not_listings(source: str) -> None:
    parser = _parser(source)
    for content in [
        (FIXTURES / f"{source}-catalogue.html").read_bytes(),
        b"<html><title>Just a moment...</title><h1>Verify you are human</h1></html>",
    ]:
        assert parser.parse(ParserInput(url=URLS[source], content=content)).listing is None


@pytest.mark.parametrize("source", ["dom", "home"])
def test_source_configuration_and_minimal_catalogue_discovery(source: str) -> None:
    source_id = "dom" if source == "dom" else "home-cy"
    config = SourceConfig.model_validate(
        yaml.safe_load(
            (ROOT / "config" / "sources" / f"{source_id}.yaml").read_text(encoding="utf-8")
        )
    )
    assert config.id == source_id
    # Enablement is an operator choice, not a config-correctness claim: home-cy is parked.
    assert isinstance(config.enabled, bool)
    assert config.allowed_hosts == (("dom.com.cy",) if source == "dom" else ("home.cy",))
    assert config.max_urls_per_crawl == (250 if source == "dom" else 150)
    assert config.max_depth == 2
    assert config.max_pagination_links_per_page == 10
    assert config.pagination_url_patterns
    assert config.request_delay_seconds == (3 if source == "dom" else 4)
    assert config.concurrency == 1
    assert config.crawl_interval_minutes == 1440
    assert set(config.required_fields) == {
        "source_listing_id",
        "canonical_url",
        "property_type",
        "status",
        "price",
        "currency",
    }
    assert config.enabled_parsers == (("dom",) if source == "dom" else ("home_cy",))
    links = PageDiscovery(config).discover(
        url=str(config.seed_urls[0]),
        page_type=PageType.SEED,
        content=(FIXTURES / f"{source}-catalogue.html").read_bytes(),
    )
    expected = [URLS[source]]
    expected.extend(
        ["https://dom.com.cy/en/catalog/sale/245260/", "https://dom.com.cy/en/catalog/sale/245235/"]
        if source == "dom"
        else [
            "https://home.cy/real-estate-for-sale/maisonette-for-sale-in-paphos-285815",
            "https://home.cy/real-estate-for-sale/penthouse-apartment-for-sale-in-larnaca-285812",
        ]
    )
    expected_links = [(url, PageType.LISTING) for url in expected]
    if source == "dom":
        expected_links.append(("https://dom.com.cy/en/catalog/sale/?page=2", PageType.PAGINATION))
    assert [(link.url, link.page_type) for link in links] == expected_links


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("priceCurrency", "USD"),
        ("businessFunction", "http://purl.org/goodrelations/v1#LeaseOut"),
        ("@type", "AggregateOffer"),
        ("lowPrice", 400000),
        ("price", 999999),
    ],
)
def test_dom_rejects_non_sale_non_euro_aggregate_and_conflicting_offers(
    field: str,
    value: object,
) -> None:
    soup = _soup("dom")
    schema = _schema(soup)
    schema["@graph"][0]["mainEntity"]["offers"][field] = value
    _set_schema(soup, schema)
    assert _parse(soup, "dom").listing is None


def test_dom_rejects_conflicting_outer_offer_reference() -> None:
    soup = _soup("dom")
    schema = _schema(soup)
    schema["@graph"][0]["offers"] = {"@id": "https://foreign.example/#offer"}
    _set_schema(soup, schema)
    assert _parse(soup, "dom").listing is None


@pytest.mark.parametrize("schema_text", ["not json", "null", "[]", '{"@type":"Product"}'])
def test_dom_rejects_missing_property_schema(schema_text: str) -> None:
    soup = _soup("dom")
    _tag(soup, 'script[type="application/ld+json"]').string = schema_text
    assert _parse(soup, "dom").listing is None


def test_dom_uses_breadcrumb_type_if_visible_type_label_is_absent() -> None:
    soup = _soup("dom")
    target = soup.find(string="Type:")
    assert target is not None and target.parent is not None and target.parent.parent is not None
    target.parent.parent.decompose()
    result = _parse(soup, "dom")
    assert result.listing is not None
    assert result.listing.property_type == PropertyType.COMMERCIAL


@pytest.mark.parametrize("source", ["dom", "home"])
def test_payload_is_allowlisted_and_excludes_unrelated_contact_content(source: str) -> None:
    soup = _soup(source)
    _tag(soup, "body").append(
        BeautifulSoup(
            '<aside><a href="mailto:agent@example.invalid">agent@example.invalid</a>'
            "<span>Phone: withheld</span><p>Reference: external-agent-id</p></aside>",
            "html.parser",
        )
    )
    result = _parse(soup, source)
    assert result.listing is not None
    payload = result.listing.source_payload
    assert set(payload) <= {"name", "category", "property_details"}
    assert set(payload.get("property_details", {})) <= {
        "plot_area_sqm",
        "condition",
        "bathrooms_as_listed",
        "bedrooms_as_listed",
        "area_label",
        "price_qualifier",
    }
    assert "example.invalid" not in json.dumps(payload)
    assert "external-agent-id" not in json.dumps(payload)


def test_home_does_not_accept_other_slug_with_same_id() -> None:
    url = URLS["home"].replace("villa-for-sale-in-paphos", "office-for-sale-in-paphos")
    assert _parse(_soup("home"), "home", url).listing is None


def test_parser_names_can_be_overridden() -> None:
    document = ParserInput(url="bad", content=b"")
    assert DomParser(name="dom_test").parse(document).parser_name == "dom_test"
    assert HomeParser(name="home_test").parse(document).parser_name == "home_test"
