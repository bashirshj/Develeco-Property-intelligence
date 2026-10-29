import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.robotparser import RobotFileParser

import pytest
import yaml
from bs4 import BeautifulSoup, Tag

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.discovery import PageDiscovery
from real_estate_crawler.frontier import PageType
from real_estate_crawler.parsing.foxrealty import FoxRealtyParser
from real_estate_crawler.parsing.models import (
    AreaUnit,
    ListingStatus,
    ParseResult,
    ParserInput,
    PropertyType,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "foxrealty"
URL = "https://foxrealty.com.cy/property/54571"


def _soup(listing_id: str = "54571") -> BeautifulSoup:
    return BeautifulSoup((FIXTURES / f"detail-{listing_id}.html").read_bytes(), "html.parser")


def _parse(soup: BeautifulSoup | None = None, url: str = URL) -> ParseResult:
    return FoxRealtyParser().parse(ParserInput(url, str(soup or _soup()).encode()))


def _tag(soup: Tag, selector: str) -> Tag:
    tag = soup.select_one(selector)
    assert tag is not None
    return tag


def _json(soup: BeautifulSoup) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(_tag(soup, 'script[type="application/ld+json"]').get_text())
    return data


def _listing(data: dict[str, Any]) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = data["@graph"]
    return next(node for node in nodes if node.get("@type") == "RealEstateListing")


def _save(soup: BeautifulSoup, data: dict[str, Any]) -> None:
    _tag(soup, 'script[type="application/ld+json"]').string = json.dumps(data)


def _row(soup: BeautifulSoup, label: str) -> Tag:
    return next(
        row
        for row in soup.select(".property-inform .information-list li")
        if (span := row.find("span", recursive=False)) is not None
        and span.get_text(strip=True) == label
    )


def _set_row(soup: BeautifulSoup, label: str, value: str) -> None:
    row = _row(soup, label)
    span = _tag(row, "span")
    for child in list(span.next_siblings):
        child.extract()
    row.append(value)


def _excluded(result: ParseResult) -> None:
    assert result.listing is None
    assert len(result.issues) == 1
    assert result.issues[0].code == "excluded_listing"


@pytest.mark.parametrize(
    ("listing_id", "kind", "price", "area", "locality", "bathrooms"),
    [
        ("54571", PropertyType.APARTMENT, "126000", "103", "Strovolos", None),
        ("54566", PropertyType.HOUSE, "303000", "162.7", "Kokkinotrimithia", Decimal(2)),
        ("54565", PropertyType.LAND, "30000", None, "Platanistasa", None),
    ],
)
def test_actual_detail_models(
    listing_id: str,
    kind: PropertyType,
    price: str,
    area: str | None,
    locality: str,
    bathrooms: Decimal | None,
) -> None:
    result = _parse(_soup(listing_id), f"https://foxrealty.com.cy/property/{listing_id}/")
    assert result.parser_name == "foxrealty"
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert (listing.source_id, listing.source_listing_id) == ("foxrealty", listing_id)
    assert str(listing.canonical_url) == f"https://foxrealty.com.cy/property/{listing_id}"
    assert listing.property_type == kind
    assert listing.status == ListingStatus.FOR_SALE
    assert (listing.price, listing.currency) == (Decimal(price), "EUR")
    assert listing.bathrooms == bathrooms
    assert listing.address is not None
    assert (listing.address.region, listing.address.locality, listing.address.country) == (
        "Nicosia",
        locality,
        "CY",
    )
    assert listing.latitude is not None and listing.longitude is not None
    assert set(listing.source_payload) == {"name", "category", "property_details"}
    assert listing.source_updated_at is None
    if area:
        assert (listing.living_area, listing.living_area_unit) == (
            Decimal(area),
            AreaUnit.SQUARE_METERS,
        )
        assert listing.bedrooms == 3
        assert listing.price is not None and listing.living_area is not None
        assert listing.price / listing.living_area == Decimal(price) / Decimal(area)
        assert listing.source_payload["property_details"]["area_label"] == "Internal Area"
        assert listing.source_payload["property_details"]["price_qualifier"] == "+VAT"
    else:
        assert listing.living_area is None and listing.living_area_unit is None
        assert listing.bedrooms is None
        assert listing.source_payload["property_details"] == {
            "plot_area_sqm": 3345.0,
            "plot_area_label": "Plot Area",
        }


def test_metadata_does_not_sum_verandas_plot_or_guest_wc() -> None:
    apartment = _parse().listing
    house = _parse(_soup("54566"), "https://foxrealty.com.cy/property/54566").listing
    assert apartment is not None and house is not None
    assert apartment.source_payload["property_details"] == {
        "condition": "Good condition",
        "area_label": "Internal Area",
        "covered_veranda_sqm": 14.0,
        "covered_veranda_label": "Covered veranda",
        "price_qualifier": "+VAT",
    }
    assert house.source_payload["property_details"] == {
        "condition": "Under construction",
        "area_label": "Internal Area",
        "plot_area_sqm": 371.0,
        "plot_area_label": "Plot Area",
        "uncovered_veranda_sqm": 22.0,
        "uncovered_veranda_label": "Uncovered veranda",
        "guest_wc": 1,
        "price_qualifier": "+VAT",
    }
    assert house.bathrooms == 2 and house.living_area == Decimal("162.7")


def test_missing_visible_rooms_remain_unknown_despite_schema_defaults() -> None:
    soup = _soup()
    _row(soup, "Bedrooms:").decompose()
    for icon in soup.select(".prop-main-inf .listing-icons li"):
        if _tag(icon, "p").get_text(strip=True) == "Bedrooms":
            icon.decompose()
    listing = _parse(soup).listing
    assert listing is not None
    assert listing.bedrooms is None and listing.bathrooms is None


def test_explicit_zero_bathroom_is_distinct_from_absent_template_zero() -> None:
    soup = _soup()
    row = deepcopy(_row(_soup("54566"), "Full Bathroom:"))
    _tag(soup, ".property-inform .information-list").append(row)
    _set_row(soup, "Full Bathroom:", "0")
    listing = _parse(soup).listing
    assert listing is not None and listing.bathrooms == Decimal(0)


@pytest.mark.parametrize("category", ["Plot", "Field", "Agricultural"])
def test_observed_land_categories_use_land_size_not_living_area(category: str) -> None:
    soup = _soup("54565")
    data = _json(soup)
    node = _listing(data)
    assert "landSize" in node and "floorSize" not in node
    node["name"] = node["name"].replace("Agricultural", category)
    _save(soup, data)
    for title in soup.select(".prop-main-inf h1, .property-title h2"):
        title.string = node["name"]
    result = _parse(soup, "https://foxrealty.com.cy/property/54565")
    assert result.issues == ()
    assert result.listing is not None and result.listing.living_area is None
    assert result.listing.source_payload["property_details"]["plot_area_sqm"] == 3345


@pytest.mark.parametrize(
    "url",
    [
        "https://foreign.example/property/54571",
        "http://foxrealty.com.cy/property/54571",
        "https://foxrealty.com.cy/property/0",
        "https://foxrealty.com.cy/property/54571/download-pdf",
        "https://foxrealty.com.cy/property/54571?x=1",
        "https://foxrealty.com.cy/for_sale-properties",
    ],
)
def test_non_detail_input_urls_are_not_listings(url: str) -> None:
    result = _parse(url=url)
    assert result.listing is None and result.issues[0].code == "not_listing"


@pytest.mark.parametrize(
    "href",
    [
        "https://foreign.example/property/54571",
        "https://foxrealty.com.cy/property/54566",
        "https://foxrealty.com.cy/for_sale-properties",
        URL + "#listing",
    ],
)
def test_canonical_identity_is_mandatory(href: str) -> None:
    soup = _soup()
    _tag(soup, 'link[rel="canonical"]')["href"] = href
    assert _parse(soup).listing is None


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("@id",), URL + "#other"),
        (("url",), "https://foreign.example/property/54571"),
        (("mainEntity", "@id"), URL.replace("54571", "54566") + "#listing"),
        (("offers", "url"), "https://foreign.example/property/54571"),
        (("offers", "@id"), URL.replace("54571", "54566") + "#offer"),
        (("offers", "itemOffered", "@id"), URL.replace("54571", "54566") + "#listing"),
        (("address", "addressCountry"), "GR"),
        (("address", "addressRegion"), "Limassol"),
        (("address", "addressLocality"), "Other locality"),
        (("name",), "House, For Sale, Nicosia, Strovolos"),
        (("offers", "price"), "126001"),
        (("offers", "priceCurrency"), "USD"),
    ],
)
def test_mismatched_json_identity_and_core_values(path: tuple[str, ...], value: object) -> None:
    soup = _soup()
    data = _json(soup)
    node = _listing(data)
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    _save(soup, data)
    result = _parse(soup)
    assert result.listing is None
    assert result.issues[0].code != "excluded_listing"


@pytest.mark.parametrize("value", [None, ""])
def test_missing_locality_does_not_copy_or_infer_district(value: object) -> None:
    soup = _soup()
    data = _json(soup)
    _listing(data)["address"]["addressLocality"] = value
    _save(soup, data)
    listing = _parse(soup).listing
    assert listing is not None and listing.address is not None
    assert listing.address.locality is None and listing.address.region == "Nicosia"


@pytest.mark.parametrize(
    "raw",
    [
        "{bad JSON",
        "null",
        "[]",
        '{"@graph": {}}',
        '{"@graph": [null]}',
        '{"@graph": [], "@graph": []}',
        '{"@graph": [{"@type": "Apartment"}]}',
    ],
)
def test_bad_json_contract_has_no_dom_or_generic_fallback(raw: str) -> None:
    soup = _soup()
    _tag(soup, 'script[type="application/ld+json"]').string = raw
    result = _parse(soup)
    assert result.listing is None and result.issues[0].code == "invalid_schema"


def test_missing_json_has_no_dom_fallback() -> None:
    soup = _soup()
    _tag(soup, 'script[type="application/ld+json"]').decompose()
    assert _parse(soup).listing is None


@pytest.mark.parametrize("key", ["price", "availability"])
@pytest.mark.parametrize("value", [True, {}, [], "unrecognized"])
def test_malformed_offer_values_are_contract_errors(key: str, value: object) -> None:
    soup = _soup()
    data = _json(soup)
    _listing(data)["offers"][key] = value
    _save(soup, data)
    result = _parse(soup)
    assert result.listing is None and result.issues[0].code.startswith("invalid_")


@pytest.mark.parametrize("key", ["lowPrice", "highPrice"])
def test_explicit_offer_ranges_are_excluded(key: str) -> None:
    soup = _soup()
    data = _json(soup)
    _listing(data)["offers"][key] = "126000"
    _save(soup, data)
    _excluded(_parse(soup))


def test_rental_offer_and_explicit_unavailable_detail_status_are_excluded() -> None:
    soup = _soup()
    data = _json(soup)
    _listing(data)["offers"]["businessFunction"] = "http://purl.org/goodrelations/v1#LeaseOut"
    _save(soup, data)
    _excluded(_parse(soup))
    soup = _soup()
    row = deepcopy(_row(soup, "Condition:"))
    _tag(row, "span").string = "Status:"
    _tag(soup, ".property-inform .information-list").append(row)
    _set_row(soup, "Status:", "Reserved")
    _excluded(_parse(soup))


@pytest.mark.parametrize("attribute", ["hidden", "style"])
def test_hidden_hero_is_not_visible_evidence(attribute: str) -> None:
    soup = _soup()
    _tag(soup, ".prop-main-inf")[attribute] = "display: none" if attribute == "style" else ""
    assert _parse(soup).listing is None


@pytest.mark.parametrize("variant", ["property", "offer", "offers_list", "foreign_webpage"])
def test_multiple_conflicting_entities_are_never_first_match(variant: str) -> None:
    soup = _soup()
    data = _json(soup)
    node = _listing(data)
    if variant == "property":
        other = deepcopy(node)
        other["url"] = URL.replace("54571", "54566")
        data["@graph"].insert(0, other)
    elif variant == "offer":
        other = deepcopy(node["offers"])
        other["price"] = "1"
        data["@graph"][0]["offers"] = other
    elif variant == "offers_list":
        node["offers"] = [node["offers"], dict(node["offers"], price="1")]
    else:
        data["@graph"][0]["mainEntity"] = {"@id": URL.replace("54571", "54566") + "#listing"}
    _save(soup, data)
    result = _parse(soup)
    assert result.listing is None and result.issues[0].code == "invalid_schema"


@pytest.mark.parametrize(
    "category",
    [
        "Shop",
        "Office",
        "Commercial",
        "Residential Building",
        "Whole Building",
        "Unknown",
    ],
)
def test_explicit_out_of_scope_or_unknown_types_are_excluded(category: str) -> None:
    soup = _soup()
    data = _json(soup)
    node = _listing(data)
    node["name"] = node["name"].replace("Apartment", category)
    _save(soup, data)
    for title in soup.select(".prop-main-inf h1, .property-title h2"):
        title.string = node["name"]
    _excluded(_parse(soup))


@pytest.mark.parametrize("status", ["FOR RENT", "RESERVED", "SOLD", "NOT AVAILABLE", "UNDER OFFER"])
@pytest.mark.parametrize("selector", [".prop-main-inf .property-badges", ".property-title h2"])
def test_unavailable_header_evidence_excludes_even_when_other_header_says_sale(
    status: str,
    selector: str,
) -> None:
    soup = _soup()
    _tag(soup, selector).string = status
    _excluded(_parse(soup))


@pytest.mark.parametrize("availability", ["OutOfStock", "SoldOut", "Discontinued", "Reserved"])
def test_unavailable_offer_is_excluded(availability: str) -> None:
    soup = _soup()
    data = _json(soup)
    _listing(data)["offers"]["availability"] = f"https://schema.org/{availability}"
    _save(soup, data)
    _excluded(_parse(soup))


@pytest.mark.parametrize(
    "text",
    [
        "1/2 share for sale",
        "50% share of a field",
        "Undivided share in this property",
        "Fractional ownership",
        "Share of a residential plot",
    ],
)
@pytest.mark.parametrize("location", ["title", "description", "schema"])
def test_fractional_shares_are_excluded(text: str, location: str) -> None:
    soup = _soup()
    if location == "schema":
        data = _json(soup)
        _listing(data)["description"] = text
        _save(soup, data)
    else:
        _tag(
            soup, ".prop-main-inf h1" if location == "title" else ".property-details"
        ).string = text
    _excluded(_parse(soup))


@pytest.mark.parametrize(
    "value", ["POA", "Price on request", "€ 0", "€ 126.000 - € 140.000", "From € 126.000"]
)
def test_no_exact_visible_price_is_excluded(value: str) -> None:
    soup = _soup()
    _tag(soup, ".property-price .proprice").string = value
    _excluded(_parse(soup))


@pytest.mark.parametrize("value", [None, "POA", "0", "126000-140000"])
def test_no_exact_schema_price_is_excluded(value: object) -> None:
    soup = _soup()
    data = _json(soup)
    _listing(data)["offers"]["price"] = value
    _save(soup, data)
    _excluded(_parse(soup))


@pytest.mark.parametrize(
    ("selector", "value"),
    [
        (".property-title .ref-num", "Ref: 54566"),
        (".property-title h2", "Apartment, For Sale, Nicosia, Another place"),
        (".property-title .proprice", "€ 127.000 + VAT"),
        (".property-title .proprice", "€ 126.000"),
        (".property-title .property-badges", "UNKNOWN"),
    ],
)
def test_duplicate_header_mismatch_is_not_arbitrarily_accepted(selector: str, value: str) -> None:
    soup = _soup()
    assert len(soup.select(".property-price .proprice")) == 2
    _tag(soup, selector).string = value
    result = _parse(soup)
    assert result.listing is None and result.issues[0].code != "excluded_listing"


@pytest.mark.parametrize(
    ("label", "value", "field"),
    [
        ("Bedrooms:", "3+", "bedrooms"),
        ("Full Bathroom:", "2-3", "bathrooms"),
        ("Internal Area:", "162.7 sq ft", "living_area"),
        ("Plot Area:", "371 acres", "plot_area_sqm"),
        ("Uncovered veranda:", "22-30 m²", "uncovered_veranda_sqm"),
    ],
)
def test_bad_optional_fields_are_omitted_not_guessed(label: str, value: str, field: str) -> None:
    soup = _soup("54566")
    _set_row(soup, label, value)
    result = _parse(soup, "https://foxrealty.com.cy/property/54566")
    assert result.listing is not None
    assert any(issue.field == field and issue.code == "invalid_value" for issue in result.issues)
    if field in {"bedrooms", "bathrooms", "living_area"}:
        assert getattr(result.listing, field) is None
    else:
        assert field not in result.listing.source_payload["property_details"]


def test_optional_duplicate_label_conflict_and_exact_child_labels() -> None:
    soup = _soup()
    original = _row(soup, "Internal Area:")
    original.insert_after(deepcopy(original))
    _set_row(soup, "Internal Area:", "117 m²")
    result = _parse(soup)
    assert result.listing is not None and result.listing.living_area is None
    assert any(issue.field == "living_area" for issue in result.issues)
    soup = _soup()
    _row(soup, "Internal Area:").decompose()
    for icon in soup.select(".prop-main-inf .listing-icons li"):
        if _tag(icon, "p").get_text(strip=True) == "Internal Area":
            icon.decompose()
    _tag(_row(soup, "Covered veranda:"), "span").string = "Total Internal Area:"
    result = _parse(soup)
    assert result.listing is not None and result.listing.living_area is None


@pytest.mark.parametrize(
    ("key", "value", "field"),
    [
        (
            "floorSize",
            {"@type": "QuantitativeValue", "value": 117, "unitCode": "MTK"},
            "living_area",
        ),
        (
            "floorSize",
            {"@type": "QuantitativeValue", "value": 103, "unitCode": "FTK"},
            "living_area",
        ),
        ("numberOfBedrooms", "4", "bedrooms"),
    ],
)
def test_conflicting_optional_schema_does_not_override_dom(
    key: str, value: object, field: str
) -> None:
    soup = _soup()
    data = _json(soup)
    _listing(data)[key] = value
    _save(soup, data)
    result = _parse(soup)
    assert result.listing is not None and getattr(result.listing, field) is None
    assert any(issue.field == field for issue in result.issues)


@pytest.mark.parametrize(
    "geo",
    [
        None,
        {"@type": "GeoCoordinates", "latitude": "35"},
        {"@type": "GeoCoordinates", "latitude": "91", "longitude": "33"},
        {"@type": "GeoCoordinates", "latitude": "35", "longitude": "181"},
        {"@type": "GeoCoordinates", "latitude": "NaN", "longitude": "33"},
        {"@type": "GeoCoordinates", "latitude": True, "longitude": "33"},
    ],
)
def test_invalid_optional_coordinates_drop_both_members(geo: object) -> None:
    soup = _soup()
    data = _json(soup)
    _listing(data)["geo"] = geo
    _save(soup, data)
    result = _parse(soup)
    assert result.listing is not None
    assert result.listing.latitude is None and result.listing.longitude is None
    assert any(issue.field == "coordinates" for issue in result.issues)


@pytest.mark.parametrize(
    "filename",
    [
        "for-sale-properties-page1.html",
        "plots-nicosia-page1.html",
        "homepage.html",
    ],
)
def test_actual_catalogues_and_recommendations_are_not_details(filename: str) -> None:
    soup = BeautifulSoup((FIXTURES / filename).read_bytes(), "html.parser")
    _tag(soup, 'link[rel="canonical"]')["href"] = URL
    result = _parse(soup)
    assert result.listing is None
    assert result.issues[0].code != "excluded_listing"


def test_recommendation_does_not_supply_missing_detail_evidence() -> None:
    soup = _soup()
    _tag(soup, ".prop-main-inf").decompose()
    catalogue = BeautifulSoup(
        (FIXTURES / "for-sale-properties-page1.html").read_bytes(), "html.parser"
    )
    _tag(soup, "body").append(deepcopy(_tag(catalogue, '.listing-item[data-id="54571"]')))
    assert _parse(soup).listing is None


def test_source_stays_disabled_and_generic_discovery_uses_actual_paths() -> None:
    config = SourceConfig.model_validate(
        yaml.safe_load((ROOT / "config/sources/foxrealty.yaml").read_text(encoding="utf-8"))
    )
    assert config.id == "foxrealty" and config.enabled is False
    assert config.allowed_hosts == ("foxrealty.com.cy",)
    assert tuple(map(str, config.seed_urls)) == ("https://foxrealty.com.cy/for_sale-properties",)
    assert config.sitemap_urls == () and config.pagination_url_patterns == ()
    assert config.backfill_url_templates == ()
    assert config.render_mode == "http" and config.user_agent == "RealEstateCrawler/0.1"
    assert config.request_delay_seconds == 3 and config.concurrency == 1
    assert config.crawl_interval_minutes == config.recrawl_interval_minutes == 1440
    assert config.max_depth == 1 and config.max_urls_per_crawl == 50
    assert config.enabled_parsers == ("foxrealty",)
    robots = RobotFileParser()
    robots.parse((FIXTURES / "robots.txt").read_text(encoding="utf-8").splitlines())
    assert not robots.can_fetch(config.user_agent, str(config.seed_urls[0]))
    for filename, expected_ids in (
        (
            "for-sale-properties-page1.html",
            {
                "54565",
                "54566",
                "54568",
                "54569",
                "54570",
                "54571",
                "54572",
                "54574",
                "54576",
                "54577",
                "54578",
                "54585",
            },
        ),
        (
            "plots-nicosia-page1.html",
            {
                "54586",
                "54587",
                "54563",
                "54561",
                "54521",
                "54484",
                "54486",
                "54489",
                "54469",
                "54470",
                "54474",
                "54478",
            },
        ),
    ):
        soup = BeautifulSoup((FIXTURES / filename).read_bytes(), "html.parser")
        for href in (
            "https://foreign.example/property/54571/",
            URL + "/download-pdf",
            URL + ".pdf",
            "https://foxrealty.com.cy/property/0/",
            "https://foxrealty.com.cy/for_sale-properties/page-2",
        ):
            _tag(soup, "body").append(soup.new_tag("a", href=href))
        links = PageDiscovery(config).discover(
            url=str(config.seed_urls[0]),
            page_type=PageType.SEED,
            content=str(soup).encode(),
        )
        assert all(link.page_type == PageType.LISTING for link in links)
        assert {link.url for link in links} == {
            f"https://foxrealty.com.cy/property/{listing_id}/" for listing_id in expected_ids
        }


def test_fixtures_keep_json_and_visible_evidence_without_contacts_or_other_scripts() -> None:
    for path in FIXTURES.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert not any(word in text.lower() for word in ("tel:", "mailto:", "csrf", "data-cfemail"))
        soup = BeautifulSoup(text, "html.parser")
        assert soup.select('script[type="application/ld+json"]')
        assert all(script.get("type") == "application/ld+json" for script in soup.select("script"))
        assert not soup.select("form, input")
