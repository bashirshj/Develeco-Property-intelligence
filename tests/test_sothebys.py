from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from bs4 import BeautifulSoup, Tag

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.frontier import PageType
from real_estate_crawler.parsing.models import (
    AreaUnit,
    ListingStatus,
    ParseResult,
    ParserInput,
    PropertyType,
)
from real_estate_crawler.parsing.sothebys import SothebysParser

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "sothebys"
URLS = {
    "apartment": (
        "https://www.cyprus-sothebysrealty.com/property/1-Bedroom-Apartment-in-Kiti-Larnaca-f40202"
    ),
    "land": (
        "https://www.cyprus-sothebysrealty.com/property/"
        "Residential-Plot-in-Palaiometocho-Nicosia-f13900"
    ),
}


def _soup(kind: str) -> BeautifulSoup:
    return BeautifulSoup((FIXTURES / f"{kind}.html").read_bytes(), "html.parser")


def _parse(kind: str, soup: BeautifulSoup | None = None, url: str | None = None) -> ParseResult:
    return SothebysParser().parse(
        ParserInput(
            url=url or URLS[kind],
            content=str(soup or _soup(kind)).encode(),
        )
    )


def _set_cell(soup: BeautifulSoup, label: str, value: str) -> None:
    for cell in soup.select("td.pt-name"):
        if cell.get_text(strip=True) == label:
            target = cell.find_next_sibling("td")
            assert isinstance(target, Tag)
            target.clear()
            target.append(value)
            return
    raise AssertionError(f"missing table row {label}")


def test_apartment_uses_explicit_covered_area_and_dot_thousands_price() -> None:
    result = _parse("apartment")
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert (listing.source_id, listing.source_listing_id) == ("cyprus-sothebys", "f40202")
    assert listing.property_type == PropertyType.APARTMENT
    assert listing.status == ListingStatus.FOR_SALE
    assert (listing.price, listing.currency) == (Decimal("135000"), "EUR")
    assert (listing.bedrooms, listing.bathrooms) == (1, Decimal(1))
    assert (listing.living_area, listing.living_area_unit) == (
        Decimal("64.20"),
        AreaUnit.SQUARE_METERS,
    )
    assert listing.address is not None
    assert (listing.address.region, listing.address.locality, listing.address.country) == (
        "Larnaca",
        "Kiti",
        "CY",
    )
    assert listing.source_payload["property_details"] == {
        "area_label": "Covered Area",
        "bathrooms_as_listed": "1",
        "price_qualifier": "+VAT",
    }


def test_land_uses_plot_only_and_never_sets_building_area() -> None:
    result = _parse("land")
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert listing.property_type == PropertyType.LAND
    assert (listing.price, listing.currency) == (Decimal("99000"), "EUR")
    assert listing.living_area is None
    assert listing.bedrooms is None
    assert listing.source_payload["property_details"] == {"plot_area_sqm": 841.0}


@pytest.mark.parametrize(
    ("kind", "selector", "value"),
    [
        ("apartment", 'link[rel="canonical"]', URLS["land"]),
        ("land", 'link[rel="canonical"]', "https://www.cyprus-sothebysrealty.com/property"),
    ],
)
def test_rejects_canonical_for_another_listing_or_catalogue(
    kind: str, selector: str, value: str
) -> None:
    soup = _soup(kind)
    tag = soup.select_one(selector)
    assert tag is not None
    tag["href"] = value
    assert _parse(kind, soup).listing is None


@pytest.mark.parametrize(
    ("kind", "label", "value"),
    [
        ("apartment", "Price", "POA"),
        ("apartment", "Price", "€135,000 - €150,000"),
        ("apartment", "Status", "Sold"),
        ("apartment", "Status", "Under Offer"),
        ("apartment", "Type", "For Rent"),
        ("apartment", "Property Type", "Commercial Land"),
        ("land", "Address", "Greece, Kiti, Larnaca"),
        ("land", "Address", "Cyprus, Palaiometocho, Atlantis"),
    ],
)
def test_rejects_non_sale_foreign_or_ambiguous_values(kind: str, label: str, value: str) -> None:
    soup = _soup(kind)
    _set_cell(soup, label, value)
    assert _parse(kind, soup).listing is None


@pytest.mark.parametrize(
    ("kind", "label", "value", "field"),
    [
        ("land", "Plot Area", "841.00 acres", "plot_area_sqm"),
        ("apartment", "Bedrooms", "1+", "bedrooms"),
        ("apartment", "Covered Area", "64.20 sq ft", "living_area"),
    ],
)
def test_ambiguous_optional_values_are_never_guessed(
    kind: str, label: str, value: str, field: str
) -> None:
    soup = _soup(kind)
    _set_cell(soup, label, value)
    result = _parse(kind, soup)
    assert result.listing is not None
    if field == "plot_area_sqm":
        assert "plot_area_sqm" not in result.listing.source_payload["property_details"]
    else:
        assert getattr(result.listing, field) is None
    assert any(issue.field == field for issue in result.issues)


def test_visible_id_must_match_detail_url() -> None:
    soup = _soup("apartment")
    for paragraph in soup.select(".pd-hero-text .room-price p"):
        if paragraph.get_text(strip=True).startswith("ID:"):
            paragraph.string = "ID: f99999"
    assert _parse("apartment", soup).listing is None


def test_source_configuration_and_catalogue_discovery() -> None:
    config = SourceConfig.model_validate(
        yaml.safe_load(
            (ROOT / "config" / "sources" / "cyprus-sothebys.yaml").read_text(encoding="utf-8")
        )
    )
    assert config.enabled is True
    assert config.allowed_hosts == ("www.cyprus-sothebysrealty.com",)
    assert config.max_urls_per_crawl == 150
    assert config.max_depth == 2
    assert config.max_pagination_links_per_page == 10
    assert config.pagination_url_patterns
    assert config.request_delay_seconds == 6
    assert config.concurrency == 1
    assert config.crawl_interval_minutes == 1440
    assert config.enabled_parsers == ("sothebys",)

    links = PageDiscovery(config).discover(
        url=str(config.seed_urls[0]),
        page_type=PageType.SEED,
        content=(FIXTURES / "catalogue.html").read_bytes(),
    )
    expected = {
        "https://www.cyprus-sothebysrealty.com/property/Residential-Plot-in-Palaiometocho-Nicosia-f13900",
        "https://www.cyprus-sothebysrealty.com/property/Residential-Plot-in-Psematismenos-Larnaca-p91500",
        "https://www.cyprus-sothebysrealty.com/property/Residental-Plot-in-Armou-Paphos-pr9800",
        "https://www.cyprus-sothebysrealty.com/property/1-Bedroom-Apartment-in-Kiti-Larnaca-f40202",
        "https://www.cyprus-sothebysrealty.com/property/Residential-Plot-in-Tsada-Paphos-pr3300",
    }
    assert {link.url for link in links if link.page_type == PageType.LISTING} == expected
    pagination = [link for link in links if link.page_type == PageType.PAGINATION]
    assert [(link.url, link.page_type) for link in pagination] == [
        (f"https://www.cyprus-sothebysrealty.com/property?page={page}", PageType.PAGINATION)
        for page in (1, 2, 3)
    ]
