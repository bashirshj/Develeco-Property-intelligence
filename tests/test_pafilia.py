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
from real_estate_crawler.parsing.pafilia import PafiliaParser

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "pafilia"
URL = "https://www.pafilia.com/properties/all/paphos/konia-green/3-bedroom-villa/"
CANONICAL = "https://www.pafilia.com/properties/all/paphos/konia-green/3-bedroom-villa-konia/"


def _soup() -> BeautifulSoup:
    return BeautifulSoup((FIXTURES / "detail.html").read_bytes(), "html.parser")


def _tag(soup: BeautifulSoup, selector: str) -> Tag:
    tag = soup.select_one(selector)
    assert tag is not None
    return tag


def _set_detail(soup: BeautifulSoup, label: str, value: str) -> None:
    for strong in soup.select(".detail-wrap strong"):
        if strong.get_text(strip=True) == label:
            span = strong.find_next_sibling("span")
            assert isinstance(span, Tag)
            span.string = value
            return
    raise AssertionError(f"missing detail {label}")


def _parse(soup: BeautifulSoup, url: str = URL) -> ParseResult:
    return PafiliaParser().parse(ParserInput(url=url, content=str(soup).encode()))


def test_priced_unit_page_is_normalized_without_marketing_project_price() -> None:
    result = _parse(_soup())
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert (listing.source_id, listing.source_listing_id) == ("pafilia", "konia-green:V25")
    assert str(listing.canonical_url) == URL
    assert listing.property_type == PropertyType.HOUSE
    assert listing.status == ListingStatus.FOR_SALE
    assert (listing.price, listing.currency) == (Decimal("725000"), "EUR")
    assert (listing.bedrooms, listing.bathrooms) == (3, Decimal(1))
    assert (listing.living_area, listing.living_area_unit) == (Decimal(158), AreaUnit.SQUARE_METERS)
    assert listing.address is not None
    assert (listing.address.region, listing.address.locality, listing.address.country) == (
        "Paphos",
        None,
        "CY",
    )
    assert listing.source_payload == {
        "name": "Konia Green · 3-Bedroom Villa",
        "category": "Villas",
        "property_details": {
            "area_label": "Property Size",
            "plot_area_sqm": 295.0,
            "bathrooms_as_listed": "1",
        },
    }


def test_canonical_alias_with_the_same_unit_slug_is_accepted() -> None:
    soup = _soup()
    canonical = _tag(soup, 'link[rel="canonical"]')
    assert canonical["href"] == CANONICAL
    canonical["href"] = (
        "https://www.pafilia.com/properties/all/paphos/minthis/3-bedroom-villa-konia/"
    )
    assert _parse(soup).listing is not None


def test_project_microsite_breadcrumb_is_accepted_when_it_names_the_project() -> None:
    soup = _soup()
    project = [
        tag for tag in soup.select(".breadcrumb a") if tag.get_text(strip=True) == "Konia Green"
    ][0]
    project["href"] = "https://www.pafilia.com/konia-green/konia-green/"
    assert _parse(soup).listing is not None


def test_unit_ids_with_descriptive_type_and_comma_areas_are_normalized() -> None:
    soup = _soup()
    _set_detail(soup, "Property ID", "14  Type A")
    _set_detail(soup, "Land Area", "1,234.5 sqm")
    listing = _parse(soup).listing
    assert listing is not None
    assert listing.source_listing_id == "konia-green:14 Type A"
    assert listing.source_payload["property_details"]["plot_area_sqm"] == 1234.5


def test_apartment_land_share_is_not_presented_as_its_own_plot() -> None:
    soup = _soup()
    _set_detail(soup, "Property Type", "Apartment")
    listing = _parse(soup).listing
    assert listing is not None
    assert listing.property_type == PropertyType.APARTMENT
    details = listing.source_payload["property_details"]
    assert "plot_area_sqm" not in details
    assert details["land_area_as_listed"] == "295 sqm"


def test_lower_bound_bathroom_count_is_never_treated_as_exact() -> None:
    soup = _soup()
    _set_detail(soup, "Bathroom", "From 3")
    result = _parse(soup)
    assert result.listing is not None
    assert result.listing.bathrooms is None
    assert any(issue.field == "bathrooms" for issue in result.issues)


@pytest.mark.parametrize(
    ("selector", "attribute", "value"),
    [
        (
            'link[rel="canonical"]',
            "href",
            "https://www.pafilia.com/properties/all/paphos/other/1-bed/",
        ),
        (
            'link[rel="canonical"]',
            "href",
            "https://www.pafilia.com/properties/all/limassol/konia-green/3-bedroom-villa/",
        ),
        (".breadcrumb", None, "no project"),
        (".hs-meta-widget-data", None, "Limassol"),
    ],
)
def test_rejects_foreign_canonical_project_or_mismatched_district(
    selector: str, attribute: str | None, value: str
) -> None:
    soup = _soup()
    if selector == ".breadcrumb":
        _tag(soup, selector).decompose()
    else:
        tag = _tag(soup, selector)
        if attribute:
            tag[attribute] = value
        else:
            tag.string = value
    result = _parse(soup)
    assert result.listing is None


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("Property ID", ""),
        ("Price", "POA"),
        ("Price", "From €725,000"),
        ("Price", "€700,000 - €750,000"),
        ("Property Status", "Sold"),
        ("Property Status", "For Rent"),
        ("Property Type", "Commercial land package"),
    ],
)
def test_rejects_incomplete_or_rental_values(label: str, value: str) -> None:
    soup = _soup()
    _set_detail(soup, label, value)
    assert _parse(soup).listing is None


@pytest.mark.parametrize(
    ("label", "value", "field"),
    [
        ("Bedrooms", "3+", "bedrooms"),
        ("Property Size", "158", "living_area"),
        ("Land Area", "-5 sqm", "plot_area_sqm"),
    ],
)
def test_ambiguous_optional_values_are_never_guessed(label: str, value: str, field: str) -> None:
    soup = _soup()
    _set_detail(soup, label, value)
    result = _parse(soup)
    assert result.listing is not None
    if field == "plot_area_sqm":
        assert "plot_area_sqm" not in result.listing.source_payload["property_details"]
    else:
        assert getattr(result.listing, field) is None
    assert any(issue.field == field for issue in result.issues)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.pafilia.com/properties/all/paphos/konia-green/",
        "https://www.pafilia.com/luxury-properties-cyprus/",
        "https://www.pafilia.com/properties/all/paphos/konia-green/3-bedroom-villa",
        "https://www.pafilia.com/properties/all/athens/project/unit/",
        "https://pafilia.com/properties/all/paphos/konia-green/3-bedroom-villa/",
    ],
)
def test_rejects_non_detail_and_non_cyprus_urls(url: str) -> None:
    assert _parse(_soup(), url=url).listing is None


def test_source_configuration_and_catalogue_discovery() -> None:
    config = SourceConfig.model_validate(
        yaml.safe_load((ROOT / "config" / "sources" / "pafilia.yaml").read_text(encoding="utf-8"))
    )
    assert config.enabled is False
    assert config.allowed_hosts == ("www.pafilia.com",)
    assert config.max_urls_per_crawl == 31
    assert config.max_depth == 1
    assert config.request_delay_seconds == 3
    assert config.concurrency == 1
    assert config.crawl_interval_minutes == 1440
    assert config.enabled_parsers == ("pafilia",)

    links = PageDiscovery(config).discover(
        url=str(config.seed_urls[0]),
        page_type=PageType.SEED,
        content=(FIXTURES / "catalogue.html").read_bytes(),
    )
    urls = {link.url for link in links}
    assert URL in urls
    limassol = "https://www.pafilia.com/properties/all/limassol/other-project/2-bedroom-apartment/"
    assert limassol in urls
    assert "https://www.pafilia.com/contact/" not in urls
    assert all(link.page_type == PageType.LISTING for link in links)
