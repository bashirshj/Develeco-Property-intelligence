import json
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from bs4 import BeautifulSoup

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.discovery import PageDiscovery, page_number
from real_estate_crawler.frontier import PageType
from real_estate_crawler.parsing.index_cy import IndexCyParser
from real_estate_crawler.parsing.models import (
    AreaUnit,
    ListingStatus,
    ParseResult,
    ParserInput,
    PropertyType,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "index-cy"
PLOT_URL = "https://index.cy/sale/10030329-2635sqm-plot-for-sale-in-germasogeia-limassol-district/"
APARTMENT_URL = (
    "https://index.cy/sale/"
    "10439160-3-bedroom-apartment-for-sale-in-livadia-larnakas-larnaca-district/"
)


def _soup(name: str) -> BeautifulSoup:
    return BeautifulSoup((FIXTURES / f"{name}.html").read_bytes(), "html.parser")


def _parse(name: str, soup: BeautifulSoup | None = None, url: str | None = None) -> ParseResult:
    default_url = {
        "plot": PLOT_URL,
        "apartment-parking-count": "https://index.cy/sale/10426157-1-bedroom-apartment-for-sale-in-tersefanou-larnaca-district/",
        "plot-district": "https://index.cy/sale/10029527-511sqm-plot-for-sale-in-nicosia-district/",
        "plot-no-location": "https://index.cy/sale/10036684-644sqm-plot-for-sale/",
        "apartment": APARTMENT_URL,
        "apartments-detail": "https://index.cy/sale/11949744-2-bedroom-apartment-for-sale-in-livadia-larnakas-larnaca-district/",
        "houses-detail": "https://index.cy/sale/11754014-3-bedroom-house-for-sale-in-pegeia-paphos-district/",
    }[name]
    return IndexCyParser().parse(
        ParserInput(url=url or default_url, content=str(soup or _soup(name)).encode())
    )


def _source() -> SourceConfig:
    return SourceConfig.model_validate(
        yaml.safe_load((ROOT / "config" / "sources" / "index-cy.yaml").read_text(encoding="utf-8"))
    )


def _discover(name: str, url: str) -> tuple[list[str], list[str]]:
    links = PageDiscovery(_source()).discover(
        url=url, page_type=PageType.PAGINATION, content=(FIXTURES / f"{name}.html").read_bytes()
    )
    listings = [link.url for link in links if link.page_type == PageType.LISTING]
    pagination = [link.url for link in links if link.page_type == PageType.PAGINATION]
    return listings, pagination


def test_plot_detail_parses_verified_fields() -> None:
    result = _parse("plot")
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert (listing.source_id, listing.source_listing_id) == ("index-cy", "10030329")
    assert str(listing.canonical_url) == PLOT_URL
    assert listing.property_type == PropertyType.LAND
    assert listing.status == ListingStatus.FOR_SALE
    assert (listing.price, listing.currency) == (Decimal("1318000"), "EUR")
    assert listing.address is not None
    assert (listing.address.region, listing.address.locality, listing.address.country) == (
        "Limassol",
        "Germasogeia",
        "CY",
    )
    assert (listing.latitude, listing.longitude) == (Decimal("34.725563"), Decimal("33.06814"))
    assert listing.source_updated_at == datetime.fromisoformat("2026-05-30T09:12:03+03:00")
    assert listing.living_area is None
    assert listing.source_payload["property_details"] == {
        "reference": "31241",
        "plot_area_sqm": 2635.0,
    }


def test_apartment_detail_parses_verified_fields() -> None:
    result = _parse("apartment")
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert listing.property_type == PropertyType.APARTMENT
    assert listing.price == Decimal("422000")
    assert listing.bedrooms == 3
    assert listing.bathrooms == Decimal("3")
    assert listing.living_area == Decimal("118")
    assert listing.living_area_unit == AreaUnit.SQUARE_METERS
    assert listing.source_payload["property_details"] == {
        "reference": "bui008n3",
        "bathrooms_as_listed": "3",
        "condition": "Brand New",
        "covered_area_sqm": 118.0,
        "building_area_basis": "covered",
    }


@pytest.mark.parametrize(
    (
        "name",
        "property_type",
        "price",
        "bedrooms",
        "bathrooms",
        "covered",
        "internal",
        "veranda",
        "plot",
    ),
    [
        ("apartments-detail", PropertyType.APARTMENT, "275000", 2, "4", "100.5", 76, 24.5, None),
        ("houses-detail", PropertyType.HOUSE, "415000", 3, "3", "147", 140, 7, 401),
    ],
)
def test_housing_area_definitions_are_preserved_without_summing(
    name: str,
    property_type: PropertyType,
    price: str,
    bedrooms: int,
    bathrooms: str,
    covered: str,
    internal: float,
    veranda: float,
    plot: float | None,
) -> None:
    result = _parse(name)
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert listing.property_type == property_type
    assert listing.price == Decimal(price)
    assert listing.bedrooms == bedrooms
    assert listing.bathrooms == Decimal(bathrooms)
    assert listing.living_area == Decimal(covered)
    assert listing.living_area_unit == AreaUnit.SQUARE_METERS
    metadata = listing.source_payload["property_details"]
    assert metadata["building_area_basis"] == "covered"
    assert metadata["covered_area_sqm"] == float(covered)
    assert metadata["internal_area_sqm"] == internal
    assert metadata["covered_veranda_sqm"] == veranda
    assert metadata.get("plot_area_sqm") == plot
    assert metadata.get("uncovered_veranda_sqm") == (54 if name == "apartments-detail" else None)


def test_parking_summary_is_not_confused_with_full_detail_value() -> None:
    result = _parse("apartment-parking-count")
    assert result.issues == ()
    assert result.listing is not None
    assert result.listing.bedrooms == 1
    assert result.listing.bathrooms == Decimal("1")
    assert result.listing.living_area == Decimal("52")


def test_unsupported_commercial_property_is_rejected() -> None:
    soup = _soup("apartment")
    for row in soup.select("dl.lv2-details div"):
        if row.select_one("dt").get_text(strip=True) == "Property type":
            row.select_one("dd").string = "Office"
    result = _parse("apartment", soup)
    assert result.listing is None
    assert result.issues[0].field == "property_type"


@pytest.mark.parametrize(
    ("selector", "value", "field"),
    [
        (".lv2-price", "€1,318,001", "price"),
        ("h1.lv2-title", "2,635m² Plot for Rent in Germasogeia, Limassol District", "name"),
        (".lv2-meta-id", "ID 10030330", "source_listing_id"),
    ],
)
def test_visible_evidence_mismatch_is_rejected(selector: str, value: str, field: str) -> None:
    soup = _soup("plot")
    for tag in soup.select(selector):
        tag.clear()
        tag.append(value)
    result = _parse("plot", soup)
    assert result.listing is None
    assert result.issues[0].field == field


def test_canonical_mismatch_is_rejected() -> None:
    soup = _soup("plot")
    canonical = soup.select_one('link[rel="canonical"]')
    assert canonical is not None
    canonical["href"] = APARTMENT_URL
    result = _parse("plot", soup)
    assert result.listing is None
    assert result.issues[0].field == "canonical_url"


@pytest.mark.parametrize(
    ("key", "value", "field"),
    [
        ("priceCurrency", "USD", "price"),
        ("availability", "http://schema.org/OutOfStock", "status"),
        ("price", 0, "price"),
    ],
)
def test_schema_offer_must_be_single_available_eur_price(
    key: str, value: object, field: str
) -> None:
    soup = _soup("plot")
    for script in soup.select('script[type="application/ld+json"]'):
        data = json.loads(script.get_text())
        if isinstance(data, dict) and data.get("@type") == "RealEstateListing":
            data["offers"][key] = value
            script.string = json.dumps(data)
    result = _parse("plot", soup)
    assert result.listing is None
    assert result.issues[0].field == field


def test_missing_plot_area_is_not_invented() -> None:
    soup = _soup("plot")
    for row in soup.select("dl.lv2-details div"):
        if row.select_one("dt").get_text(strip=True) == "Plot area":
            row.decompose()
    for fact in soup.select(".lv2-fact"):
        label = fact.select_one("span")
        if label is not None and label.get_text(strip=True) == "Plot":
            fact.decompose()
    result = _parse("plot", soup)
    assert result.listing is not None
    assert result.listing.source_payload["property_details"] == {"reference": "31241"}


def test_title_area_must_agree_with_plot_area() -> None:
    soup = _soup("plot")
    title = soup.select_one("h1.lv2-title")
    title.clear()
    title.append("9,999m² Plot for Sale in Germasogeia, Limassol District")
    for script in soup.select('script[type="application/ld+json"]'):
        data = json.loads(script.get_text())
        if isinstance(data, dict) and data.get("@type") == "RealEstateListing":
            data["name"] = "9,999m² Plot for Sale in Germasogeia, Limassol District"
            script.string = json.dumps(data)
    result = _parse("plot", soup)
    assert result.listing is None
    assert result.issues[0].field == "plot_area_sqm"


def test_page_number_supports_index_pagination_parameter() -> None:
    assert page_number("https://index.cy/for-sale/plots-of-land/?pg=2") == 2
    assert page_number("https://index.cy/for-sale/plots-of-land/") is None


def test_catalogue_discovers_only_english_plot_listings_and_next_page() -> None:
    listings, pagination = _discover("plots-catalogue", "https://index.cy/for-sale/plots-of-land/")
    assert len(listings) == 24
    assert all(
        re.fullmatch(r"https://index\.cy/sale/[1-9][0-9]*-[a-z0-9-]+/", url) for url in listings
    )
    assert PLOT_URL in listings
    assert pagination[0] == "https://index.cy/for-sale/plots-of-land/?pg=2"


def test_second_catalogue_page_walks_forward_without_language_variants() -> None:
    listings, pagination = _discover(
        "plots-catalogue-page2", "https://index.cy/for-sale/plots-of-land/?pg=2"
    )
    assert len(listings) == 24
    assert pagination[0] == "https://index.cy/for-sale/plots-of-land/?pg=3"
    assert all("/el/" not in url and "/ru/" not in url and "/iw/" not in url for url in pagination)


def test_district_only_metadata_is_accepted_without_inventing_locality() -> None:
    result = _parse("plot-district")
    assert result.issues == ()
    assert result.listing is not None
    assert result.listing.address is not None
    assert result.listing.address.region == "Nicosia"
    assert result.listing.address.locality is None
    assert result.listing.source_payload["property_details"]["plot_area_sqm"] == 511


def test_missing_location_is_still_rejected() -> None:
    result = _parse("plot-no-location")
    assert result.listing is None
    assert result.issues[0].field == "address"


@pytest.mark.parametrize("district", ["Unknown district", "Posted yesterday"])
def test_unverified_plain_metadata_is_not_a_location(district: str) -> None:
    soup = _soup("plot-district")
    soup.select_one(".lv2-meta > span").string = district
    result = _parse("plot-district", soup)
    assert result.listing is None
    assert result.issues[0].field == "address"


def test_conflicting_locations_are_rejected() -> None:
    soup = _soup("plot")
    extra = soup.new_tag("span")
    extra.string = "Nicosia district"
    soup.select_one(".lv2-meta").append(extra)
    result = _parse("plot", soup)
    assert result.listing is None
    assert result.issues[0].field == "address"


@pytest.mark.parametrize("replacement", [None, "100 sq ft", "from 100 m²", "0 m²"])
def test_missing_or_invalid_covered_area_is_not_derived(replacement: str | None) -> None:
    soup = _soup("apartments-detail")
    fact = next(
        fact
        for fact in soup.select(".lv2-fact")
        if fact.select_one("span").get_text(strip=True) == "Covered area"
    )
    if replacement is None:
        fact.decompose()
    else:
        fact.select_one("strong").string = replacement
    result = _parse("apartments-detail", soup)
    assert result.listing is not None
    assert result.listing.living_area is None
    metadata = result.listing.source_payload["property_details"]
    assert "covered_area_sqm" not in metadata
    assert "building_area_basis" not in metadata
    assert metadata["internal_area_sqm"] == 76
    assert metadata["covered_veranda_sqm"] == 24.5


@pytest.mark.parametrize("label,field", [("Bedrooms", "bedrooms"), ("Bathrooms", "bathrooms")])
def test_ambiguous_room_counts_are_not_coerced(label: str, field: str) -> None:
    soup = _soup("apartment")
    fact = next(
        fact
        for fact in soup.select(".lv2-fact")
        if fact.select_one("span").get_text(strip=True) == label
    )
    fact.select_one("strong").string = "2+"
    result = _parse("apartment", soup)
    assert result.listing is not None
    assert getattr(result.listing, field) is None
    assert any(issue.field == field for issue in result.issues)


def test_conflicting_plot_facts_are_rejected() -> None:
    soup = _soup("houses-detail")
    fact = next(
        fact
        for fact in soup.select(".lv2-fact")
        if fact.select_one("span").get_text(strip=True) == "Plot"
    )
    fact.select_one("strong").string = "999 m²"
    result = _parse("houses-detail", soup)
    assert result.listing is None
    assert result.issues[0].field == "plot area"


@pytest.mark.parametrize(
    "name,path", [("apartments-catalogue", "apartments-flats"), ("houses-catalogue", "houses")]
)
def test_housing_catalogue_discovery_stays_in_its_category(name: str, path: str) -> None:
    url = f"https://index.cy/for-sale/{path}/"
    listings, pagination = _discover(name, url)
    assert len(listings) == 24
    assert pagination[0] == url + "?pg=2"
    assert all(
        link.startswith(url + "?pg=") for link in pagination if page_number(link) is not None
    )


def test_source_configuration_supports_cursor_backfill() -> None:
    source = _source()
    assert source.enabled
    assert source.backfill_url_templates == (
        "https://index.cy/for-sale/plots-of-land/?pg={page}",
        "https://index.cy/for-sale/apartments-flats/?pg={page}",
        "https://index.cy/for-sale/houses/?pg={page}",
    )
    assert source.enabled_parsers == ("index_cy",)
