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
    default_url = PLOT_URL if name == "plot" else APARTMENT_URL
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


def test_unverified_property_layout_is_rejected() -> None:
    result = _parse("apartment")
    assert result.listing is None
    assert [(issue.field, issue.code) for issue in result.issues] == [
        ("property_type", "not_listing")
    ]


def test_apartment_rejection_happens_after_price_and_identity_checks() -> None:
    # The apartment page is a genuine listing, so rejection must come from the
    # unverified category rather than from an accidental identity mismatch.
    result = _parse("apartment")
    assert "asking price" not in str(result.issues)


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
    listings, pagination = _discover(
        "plots-catalogue", "https://index.cy/for-sale/plots-of-land/"
    )
    assert len(listings) == 24
    assert all(re.fullmatch(r"https://index\.cy/sale/[1-9][0-9]*-[a-z0-9-]+/", url) for url in listings)
    assert PLOT_URL in listings
    assert pagination[0] == "https://index.cy/for-sale/plots-of-land/?pg=2"


def test_second_catalogue_page_walks_forward_without_language_variants() -> None:
    listings, pagination = _discover(
        "plots-catalogue-page2", "https://index.cy/for-sale/plots-of-land/?pg=2"
    )
    assert len(listings) == 24
    assert pagination[0] == "https://index.cy/for-sale/plots-of-land/?pg=3"
    assert all("/el/" not in url and "/ru/" not in url and "/iw/" not in url for url in pagination)


def test_source_configuration_supports_cursor_backfill() -> None:
    source = _source()
    assert source.enabled
    assert source.backfill_url_templates == (
        "https://index.cy/for-sale/plots-of-land/?pg={page}",
    )
    assert source.enabled_parsers == ("index_cy",)
