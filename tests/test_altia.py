import copy
import json
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
import yaml
from bs4 import BeautifulSoup, Tag

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.altia import AltiaDiscovery
from real_estate_crawler.discovery import DiscoveredLink
from real_estate_crawler.frontier import PageType, SourceUrlPolicy
from real_estate_crawler.parsing.altia import AltiaParser
from real_estate_crawler.parsing.models import (
    AreaUnit,
    ListingStatus,
    ParseResult,
    ParserInput,
    PropertyType,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "altia"
URLS = {
    1726: "https://www.altia.com.cy/property/1726/two-bedroom-apartment-in-agia-trias-limassol",
    831: "https://www.altia.com.cy/property/831/ground-floor-house-in-a-large-field-in-pera-nicosia",
    31296: "https://www.altia.com.cy/property/31296/field-in-gerakies-nicosia",
}


def _config() -> SourceConfig:
    return SourceConfig.model_validate(
        yaml.safe_load((ROOT / "config" / "sources" / "altia.yaml").read_text(encoding="utf-8"))
    )


def _soup(listing_id: int = 1726) -> BeautifulSoup:
    return BeautifulSoup(
        (FIXTURES / f"detail-{listing_id}.html").read_text(encoding="utf-8"),
        "html.parser",
    )


def _tag(root: Tag, selector: str) -> Tag:
    tag = root.select_one(selector)
    assert tag is not None, selector
    return tag


def _parse(soup: BeautifulSoup | None = None, listing_id: int = 1726) -> ParseResult:
    return AltiaParser().parse(
        ParserInput(
            URLS[listing_id], str(soup if soup is not None else _soup(listing_id)).encode()
        ),
    )


def _section(soup: BeautifulSoup, heading: str) -> Tag:
    return next(
        item
        for item in soup.select(".content-item")
        if (title := item.select_one(":scope > .headline > h3")) is not None
        and title.get_text(strip=True) == heading
    )


def _row(soup: BeautifulSoup, group: str, label: str) -> Tag:
    return next(
        row
        for row in _section(soup, group).select(".data-container li")
        if _tag(row, ".name").get_text(strip=True) == label
    )


def _set(soup: BeautifulSoup, group: str, label: str, value: str) -> None:
    _tag(_row(soup, group, label), ".value").string = value


def _rejected(result: ParseResult, *, excluded: bool = False) -> None:
    assert result.listing is None
    assert result.issues
    assert all((issue.code == "excluded_listing") == excluded for issue in result.issues)


def _catalogue(name: str = "available-page-1") -> BeautifulSoup:
    payload = json.loads((FIXTURES / f"{name}.json").read_bytes())
    return BeautifulSoup(payload["html"], "html.parser")


def _discover(
    soup: BeautifulSoup | None = None,
    *,
    page: int = 1,
    source: SourceConfig | None = None,
    content: bytes | None = None,
    url: str | None = None,
) -> tuple[DiscoveredLink, ...]:
    source = source or _config()
    if content is None:
        content = json.dumps({"html": str(soup if soup is not None else _catalogue())}).encode()
    return AltiaDiscovery(source).discover(
        url=url or str(source.seed_urls[0]).replace("p=1", f"p={page}"),
        page_type=PageType.SEED if page == 1 else PageType.PAGINATION,
        content=content,
    )


def test_apartment_preserves_actual_unit_measurements_and_source_cautions() -> None:
    result = _parse()
    assert result.parser_name == "altia" and result.issues == ()
    listing = result.listing
    assert listing is not None
    assert (listing.source_id, listing.source_listing_id) == ("altia", "1726")
    assert str(listing.canonical_url) == URLS[1726]
    assert listing.property_type == PropertyType.APARTMENT
    assert listing.status == ListingStatus.FOR_SALE
    assert (listing.price, listing.currency) == (Decimal(290000), "EUR")
    assert (listing.living_area, listing.living_area_unit) == (Decimal(76), AreaUnit.SQUARE_METERS)
    assert (listing.bedrooms, listing.bathrooms) == (2, Decimal(2))
    assert (listing.latitude, listing.longitude) == (Decimal("34.677971"), Decimal("33.048481"))
    assert listing.address is not None
    assert (listing.address.locality, listing.address.region, listing.address.country) == (
        "Agia Trias, Limassol (City)",
        "Limassol",
        "CY",
    )
    assert listing.source_payload["name"] == "Two-Bedroom Apartment in Agia Trias, Limassol"
    assert listing.source_payload["category"] == "Apartment"
    details = listing.source_payload["property_details"]
    assert "plot_area_sqm" not in details
    assert details["building_plot_area_sqm"] == 357
    assert details["source_sections"]["Unit"]["Covered veranda area"] == "14 m²"
    assert details["source_sections"]["Unit"]["Uncovered veranda area"] == "8 m²"
    assert "two separate sub-units" in details["description"]
    assert "Internal Layout (As per Approved Plans)" in details["description"]
    assert details["occupancy_status"] == "Vacant"
    assert details["area_label"] == "Unit / Covered area"


def test_house_does_not_infer_rooms_from_prose_or_auxiliary_area() -> None:
    result = _parse(listing_id=831)
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert listing.property_type == PropertyType.HOUSE
    assert listing.price == Decimal(150000)
    assert listing.living_area == Decimal(103)
    assert listing.bedrooms is None and listing.bathrooms is None
    details = listing.source_payload["property_details"]
    assert details["plot_area_sqm"] == 2850
    assert details["price_qualifier"] == "+VAT"
    assert "landlocked" in details["description"]
    assert "auxiliary building" in details["description"]
    assert "expired in 2009" in details["description"]


def test_field_keeps_exact_land_area_without_claiming_residential_zoning() -> None:
    result = _parse(listing_id=31296)
    assert result.issues == ()
    listing = result.listing
    assert listing is not None
    assert listing.property_type == PropertyType.LAND
    assert listing.price == Decimal(6000)
    assert listing.living_area is None and listing.living_area_unit is None
    assert listing.bedrooms is None and listing.bathrooms is None
    details = listing.source_payload["property_details"]
    assert details["plot_area_sqm"] == 9532
    assert details["land_kind"] == "Field"
    assert "Protection Zone Z1" in details["description"]
    assert "non-registered road" in details["description"]
    assert "residential" not in details.get("zoning", "").lower()


@pytest.mark.parametrize(
    "url",
    [
        URLS[1726].replace("www.altia.com.cy", "foreign.example"),
        URLS[1726].replace("https://", "http://"),
        URLS[1726] + "/",
        URLS[1726] + "?p=1",
        URLS[1726] + "#other",
        "https://www.altia.com.cy/property/1726",
        "https://www.altia.com.cy/properties",
        URLS[1726].replace("/1726/", "/01726/"),
        URLS[1726].replace("www.altia", "user@www.altia"),
    ],
)
def test_rejects_noncanonical_input_urls(url: str) -> None:
    _rejected(AltiaParser().parse(ParserInput(url, str(_soup()).encode())))


@pytest.mark.parametrize("href", [URLS[831], URLS[1726] + "?x=1", "https://foreign.example/a"])
def test_rejects_mismatched_canonical(href: str) -> None:
    soup = _soup()
    _tag(soup, 'link[rel="canonical"]')["href"] = href
    _rejected(_parse(soup))


@pytest.mark.parametrize(
    "selector,attribute,value",
    [
        (".reference", "text", "#999"),
        (".favorite", "data-ref", "999"),
        ("aside > a", "href", "/property/831/make-an-offer"),
    ],
)
def test_crosschecks_property_identity(selector: str, attribute: str, value: str) -> None:
    soup = _soup()
    tag = _tag(soup, selector)
    if attribute == "text":
        tag.string = value
    else:
        tag[attribute] = value
    _rejected(_parse(soup))


@pytest.mark.parametrize(
    "title",
    [
        "Mixed use semi-detached building in Omonia, Limassol",
        "Residential building in Limassol",
        "Apartment complex in Limassol",
        "Block of apartments in Limassol",
        "Whole building in Nicosia",
        "Set of properties in Nicosia",
        "Two houses in Nicosia",
        "Three plots in Nicosia",
        "Commercial plot in Limassol",
        "Industrial field in Nicosia",
        "Office in Nicosia",
        "(Share) Agricultural field in Alaminos, Larnaca",
        "1/2 house in Nicosia",
        "50% share of a field in Nicosia",
        "Fractional apartment in Limassol",
        "Apartment for rent in Limassol",
        "Rental house in Nicosia",
        "Sold house in Nicosia",
        "Reserved apartment in Limassol",
        "Offer accepted field in Nicosia",
        "Closed tender plot in Nicosia",
    ],
)
def test_excludes_explicit_out_of_scope_titles(title: str) -> None:
    soup = _soup()
    _tag(soup, ".property-header h1").string = title
    _rejected(_parse(soup), excluded=True)


@pytest.mark.parametrize(
    "status", ["Sold", "Reserved", "Offer accepted", "Closed tender", "For rent"]
)
def test_property_badges_override_offer_action(status: str) -> None:
    soup = _soup()
    tags = BeautifulSoup(f'<div class="tags"><div class="tag">{status}</div></div>', "html.parser")
    _tag(soup, ".property-header").append(tags)
    _rejected(_parse(soup), excluded=True)


@pytest.mark.parametrize(
    "selector",
    [
        'link[rel="canonical"]',
        ".property-header",
        ".property-header h1",
        ".reference",
        ".property-header .amount",
        "aside > a",
        ".panel-container > .main",
    ],
)
def test_missing_contract_is_not_a_deliberate_exclusion(selector: str) -> None:
    soup = _soup()
    _tag(soup, selector).decompose()
    _rejected(_parse(soup))


def test_vacancy_and_generic_navigation_are_not_sale_evidence() -> None:
    soup = _soup()
    offer = _tag(soup, "aside > a").extract()
    assert soup.body is not None
    nav = soup.new_tag("nav")
    nav.append(offer)
    soup.body.append(nav)
    _rejected(_parse(soup))


@pytest.mark.parametrize("value", ["POA", "Price on request", "Price upon application"])
def test_poa_is_deliberately_excluded(value: str) -> None:
    soup = _soup()
    _tag(soup, ".price > .amount").string = value
    _rejected(_parse(soup), excluded=True)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "€0",
        "€-100",
        "From €290.000",
        "€290.000 - €300.000",
        "€290,000",
        "€290.50",
        "$290.000",
        "€NaN",
        "€290.000 per month",
        "€290.000 +VAT",
    ],
)
def test_malformed_prices_are_failures_not_exclusions(value: str) -> None:
    soup = _soup()
    _tag(soup, ".price > .amount").string = value
    _rejected(_parse(soup))


@pytest.mark.parametrize(
    "extra",
    [
        " - €300.000",
        '<span class="text">From</span>',
        "<span>€300.000</span>",
    ],
)
def test_price_components_cannot_hide_a_range_or_from_qualifier(extra: str) -> None:
    soup = _soup()
    _tag(soup, ".price").append(BeautifulSoup(extra, "html.parser"))
    _rejected(_parse(soup))


def test_current_price_ignores_observed_original_price_container() -> None:
    catalogue = _catalogue("catalogue-offer-accepted")
    old = _tag(catalogue, ".price-tag-container").extract()
    soup = _soup()
    _tag(soup, ".price").append(old)
    result = _parse(soup)
    assert result.listing is not None and result.listing.price == 290000


@pytest.mark.parametrize(
    "selector", [".price > .amount", ".price", ".property-header", 'link[rel="canonical"]']
)
def test_ambiguous_required_evidence_fails(selector: str) -> None:
    soup = _soup()
    tag = _tag(soup, selector)
    tag.insert_after(copy.deepcopy(tag))
    _rejected(_parse(soup))


@pytest.mark.parametrize(
    "value", ["76.5 m²", "76,5 m²", "76-90 m²", "76 ft²", "0 m²", "-76 m²", "approx. 76 m²"]
)
def test_ambiguous_areas_never_fall_back(value: str) -> None:
    soup = _soup()
    _set(soup, "Unit", "Covered area", value)
    _rejected(_parse(soup))


@pytest.mark.parametrize("value", ["9.53 m²", "9,532 m²", "9.532 acres", "9532", "9532+ m²"])
def test_malformed_plot_areas_are_not_guessed(value: str) -> None:
    soup = _soup(31296)
    _set(soup, "Plot", "Land size", value)
    _rejected(_parse(soup, 31296))


def test_building_has_no_plot_veranda_or_summary_area_fallback() -> None:
    soup = _soup()
    _row(soup, "Unit", "Covered area").decompose()
    result = _parse(soup)
    assert result.listing is not None and result.listing.living_area is None
    assert result.listing.living_area_unit is None


def test_land_never_uses_building_area_or_rooms_even_if_unit_section_exists() -> None:
    soup = _soup(31296)
    general = _section(soup, "General")
    general.insert_after(copy.deepcopy(_section(_soup(), "Unit")))
    result = _parse(soup, 31296)
    assert result.listing is not None
    assert result.listing.living_area is None
    assert result.listing.bedrooms is None and result.listing.bathrooms is None
    _row(soup, "Plot", "Land size").decompose()
    result = _parse(soup, 31296)
    assert result.listing is not None
    assert "plot_area_sqm" not in result.listing.source_payload["property_details"]


@pytest.mark.parametrize(
    "label,value", [("Bedrooms", "2+"), ("Bathrooms", "1-2"), ("Bathrooms", "unknown")]
)
def test_non_exact_rooms_fail_without_parsing_description(label: str, value: str) -> None:
    soup = _soup()
    _set(soup, "Unit", label, value)
    _rejected(_parse(soup))


def test_repeated_values_must_agree_and_parent_sections_are_not_interchangeable() -> None:
    soup = _soup()
    row = _row(soup, "Unit", "Covered area")
    row.insert_after(copy.deepcopy(row))
    assert _parse(soup).listing is not None
    _tag(row, ".value").string = "77 m²"
    _rejected(_parse(soup))
    soup = _soup()
    duplicate = copy.deepcopy(_section(soup, "Unit"))
    _tag(duplicate, ".data-container .value").string = "78 m²"
    _section(soup, "Unit").insert_after(duplicate)
    _rejected(_parse(soup))


def test_summary_disagreement_fails() -> None:
    soup = _soup()
    _tag(soup, ".specifications-container .value .text").string = "90 m²"
    _rejected(_parse(soup))


def test_non_sibling_and_duplicate_value_nodes_are_invalid() -> None:
    soup = _soup()
    row = _row(soup, "Unit", "Covered area")
    value = _tag(row, ".value").extract()
    row.insert_after(value)
    _rejected(_parse(soup))
    soup = _soup()
    row = _row(soup, "Unit", "Covered area")
    row.append(copy.deepcopy(_tag(row, ".value")))
    _rejected(_parse(soup))


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("data-lat", "91"),
        ("data-lat", "-91"),
        ("data-lng", "181"),
        ("data-lng", "-181"),
        ("data-lng", "NaN"),
        ("data-lat", "1,5"),
        ("data-lat", ""),
    ],
)
def test_invalid_coordinates_fail(attribute: str, value: str) -> None:
    soup = _soup()
    _tag(soup, ".map")[attribute] = value
    _rejected(_parse(soup))


def test_coordinates_require_a_single_consistent_pair_but_are_optional() -> None:
    soup = _soup()
    del _tag(soup, ".map")["data-lat"]
    _rejected(_parse(soup))
    soup = _soup()
    clone = copy.deepcopy(_tag(soup, ".map"))
    clone["data-lat"] = "35"
    _tag(soup, ".map").insert_after(clone)
    _rejected(_parse(soup))
    soup = _soup()
    _tag(soup, ".map").decompose()
    result = _parse(soup)
    assert result.listing is not None
    assert result.listing.latitude is None and result.listing.longitude is None


@pytest.mark.parametrize(
    "location", ["Pera, Atlantis", "Athens, Greece", "Pera, Nicosia, Greece", "Pera,,Nicosia"]
)
def test_district_must_be_explicit_and_last(location: str) -> None:
    soup = _soup()
    _tag(soup, ".location").string = location
    _rejected(_parse(soup))


def test_parent_building_description_is_not_a_collective_sale() -> None:
    soup = _soup()
    description = _tag(soup, ".text-container p")
    description.append(" The apartment is on the first floor of a residential building.")
    assert _parse(soup).listing is not None
    description.append(" The sale concerns a 1/2 share of the property.")
    _rejected(_parse(soup), excluded=True)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("hidden", ""),
        ("aria-hidden", "true"),
        ("style", "display: none"),
        ("style", "visibility: hidden"),
    ],
)
def test_hidden_price_decoys_do_not_supply_or_override_evidence(attribute: str, value: str) -> None:
    soup = _soup()
    price = _tag(soup, ".price")
    clone = copy.deepcopy(price)
    clone[attribute] = value
    _tag(clone, ".amount").string = "€1"
    price.insert_after(clone)
    assert _parse(soup).listing is not None
    price.decompose()
    _rejected(_parse(soup))


def test_recommendation_and_script_decoys_cannot_replace_root_evidence() -> None:
    soup = _soup()
    root = _tag(soup, "section.page > .content")
    recommended = soup.new_tag("div", attrs={"class": "recommendations"})
    recommended.append(copy.deepcopy(root))
    _tag(soup, ".page-container").append(recommended)
    script = soup.new_tag("script", type="application/ld+json")
    script.string = json.dumps({"@type": "Apartment", "price": 1, "url": URLS[831]})
    assert soup.body is not None
    soup.body.append(script)
    result = _parse(soup)
    assert result.listing is not None and result.listing.price == 290000
    _tag(root, ".property-header .price").decompose()
    _rejected(_parse(soup))


def test_source_config_and_strict_url_policy() -> None:
    source = _config()
    assert source.enabled
    assert source.allowed_hosts == ("www.altia.com.cy",)
    assert source.enabled_parsers == ("altia",)
    assert source.sitemap_urls == ()
    assert source.request_delay_seconds == 3 and source.concurrency == 1
    assert source.crawl_interval_minutes == source.recrawl_interval_minutes == 1440
    assert source.max_urls_per_crawl == 500 and source.max_depth == 2
    assert source.max_response_bytes == 8000000
    policy = SourceUrlPolicy(source)
    canonical = policy.canonicalize(str(source.seed_urls[0]), PageType.SEED)
    assert canonical.startswith("https://www.altia.com.cy/properties?availability_status%5B%5D=")
    assert policy.canonicalize(canonical.replace("p=1", "p=2"), PageType.PAGINATION)
    assert policy.canonicalize(URLS[1726], PageType.LISTING) == URLS[1726]
    pairs = parse_qsl(urlsplit(canonical).query)
    assert [value for key, value in pairs if key == "type[]"] == [
        "x_apartment",
        "x_house",
        "x_plot",
        "x_field",
    ]


@pytest.mark.parametrize(
    "replacement",
    [
        ("main_category=buy", "main_category=rent"),
        ("x_available", "x_offer_accepted"),
        ("x_house", "x_office"),
        ("/properties?", "/search?"),
        ("&view=list", "&view=grid"),
        ("&view=list", "&view=list&main_category=rent"),
        ("&view=list", "&foo=bar"),
        ("p=1", "p=0"),
        ("p=1", "p=01"),
        ("p=1", "p=1&p=2"),
    ],
)
def test_pagination_policy_never_broadens_filters(replacement: tuple[str, str]) -> None:
    source = _config()
    url = str(source.seed_urls[0]).replace(*replacement)
    with pytest.raises(ValueError):
        SourceUrlPolicy(source).canonicalize(url, PageType.PAGINATION)
    with pytest.raises(ValueError):
        _discover(url=url)


def test_available_html_only_payload_excludes_mixed_building_and_follows_only_page_two() -> None:
    links = _discover(content=(FIXTURES / "available-page-1.json").read_bytes())
    listing_ids = [
        urlsplit(link.url).path.split("/")[2]
        for link in links
        if link.page_type == PageType.LISTING
    ]
    assert listing_ids == ["1726", "31296", "42294", "42094", "6226", "5806", "831"]
    next_links = [link for link in links if link.page_type == PageType.PAGINATION]
    assert len(next_links) == 1
    assert ("p", "2") in parse_qsl(urlsplit(next_links[0].url).query)
    before = [
        pair for pair in parse_qsl(urlsplit(str(_config().seed_urls[0])).query) if pair[0] != "p"
    ]
    after = [pair for pair in parse_qsl(urlsplit(next_links[0].url).query) if pair[0] != "p"]
    assert sorted(before) == sorted(after)


def test_observed_unfiltered_page_two_structure_advances_filters_to_three() -> None:
    # The only page-two capture is unfiltered; this tests its DOM, not filtered membership.
    links = _discover(_catalogue("catalogue-page-2"), page=2)
    assert not any("/6477/" in link.url for link in links)
    pagination = [link for link in links if link.page_type == PageType.PAGINATION]
    assert len(pagination) == 1 and ("p", "3") in parse_qsl(urlsplit(pagination[0].url).query)
    assert all("main_category=buy" in link.url for link in pagination)


def test_offer_accepted_cards_are_never_discovered() -> None:
    links = _discover(_catalogue("catalogue-offer-accepted"))
    assert all(link.page_type == PageType.PAGINATION for link in links)


def test_unclassifiable_card_does_not_abort_the_rest_of_the_catalogue() -> None:
    soup = _catalogue()
    heading = _tag(soup, ".properties-overview .item .details .headline h3")
    heading.string = "Solar Investment Opportunity in Pano Deftera, Nicosia"

    links = _discover(soup)

    listing_ids = [
        urlsplit(link.url).path.split("/")[2]
        for link in links
        if link.page_type == PageType.LISTING
    ]
    assert "1726" not in listing_ids
    assert listing_ids == ["31296", "42294", "42094", "6226", "5806", "831"]
    assert len([link for link in links if link.page_type == PageType.PAGINATION]) == 1


def test_discovery_ignores_map_records_and_unrelated_recommendations() -> None:
    soup = _catalogue()
    recommended = soup.new_tag("div", attrs={"class": "recommendations"})
    recommended.append(copy.deepcopy(_tag(soup, ".properties-overview")))
    soup.append(recommended)
    content = json.dumps({"html": str(soup), "data": [{"id": 999, "type": "house"}] * 486}).encode()
    assert _discover(content=content) == _discover()


def test_discovery_cap_and_listing_short_circuit() -> None:
    source = _config().model_copy(update={"max_pagination_links_per_page": 0})
    assert all(link.page_type == PageType.LISTING for link in _discover(source=source))
    assert (
        AltiaDiscovery(source).discover(url=URLS[1726], page_type=PageType.LISTING, content=b"bad")
        == ()
    )
    with pytest.raises(ValueError):
        AltiaDiscovery(source).discover(url=URLS[1726], page_type=PageType.SITEMAP, content=b"bad")


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not JSON",
        b"<html>shell</html>",
        b"{}",
        b"[]",
        b"null",
        b'{"html":null}',
        b'{"html":[]}',
        b'{"html":""}',
        b'{"data":[]}',
        b'{"html":"<html>shell</html>"}',
        b'{"html":"a","html":"b"}',
        b'{"html":"a","data":NaN}',
        b'{"html":"a","error":"failed"}',
        b'{"html":"\xff"}',
    ],
)
def test_invalid_ajax_contract_raises_instead_of_empty_success(content: bytes) -> None:
    with pytest.raises(ValueError):
        _discover(content=content)


@pytest.mark.parametrize(
    "selector",
    [
        ".title",
        ".properties-overview",
        ".properties-overview > .item",
        ".paging",
        ".paging .active",
        ".box > a.whole",
        ".box .reference",
        ".box .amount",
    ],
)
def test_partial_ajax_html_raises(selector: str) -> None:
    soup = _catalogue()
    _tag(soup, selector).decompose()
    with pytest.raises(ValueError):
        _discover(soup)


@pytest.mark.parametrize(
    "selector,attribute,value",
    [
        (".paging .active", "data-page", "2"),
        ('.paging a[data-page="2"]', "data-page", "NaN"),
        ('.paging a[data-page="2"]', "data-page", "999"),
        ('.paging a[data-page="2"]', "href", "/properties?main_category=rent&p=2"),
        ('.paging a[data-page="2"]', "aria-label", "Page 3"),
        (".box > a.whole", "href", URLS[831]),
        (".box > a.whole", "href", "https://foreign.example/property/1726/a"),
        (".box > a.whole", "href", "/property/1726/a?main_category=rent"),
        (".box .favorite", "data-ref", "999"),
    ],
)
def test_contradictory_catalogue_evidence_raises(selector: str, attribute: str, value: str) -> None:
    soup = _catalogue()
    _tag(soup, selector)[attribute] = value
    with pytest.raises(ValueError):
        _discover(soup)


def test_catalogue_duplicate_and_contradictory_count_fail() -> None:
    soup = _catalogue()
    cards = soup.select(".properties-overview > .item")
    cards[1].replace_with(copy.deepcopy(cards[0]))
    with pytest.raises(ValueError):
        _discover(soup)
    soup = _catalogue()
    _tag(soup, ".title .info").string = "0 properties"
    with pytest.raises(ValueError):
        _discover(soup)
    soup = _catalogue()
    _tag(soup, ".title h1").string = "Properties for rent"
    with pytest.raises(ValueError):
        _discover(soup)


def test_missing_next_is_not_fabricated_from_last_page() -> None:
    soup = _catalogue()
    for tag in soup.select('.paging a[data-page="2"]'):
        tag.decompose()
    with pytest.raises(ValueError):
        _discover(soup)


def test_zero_results_require_explicit_consistent_evidence() -> None:
    # No real zero-result capture exists; do not accept a blank or unrecognized empty state.
    soup = _catalogue()
    _tag(soup, ".properties-overview").clear()
    _tag(soup, ".title .info").string = "0 properties"
    _tag(soup, ".paging").decompose()
    assert _discover(soup) == ()
    with pytest.raises(ValueError):
        _discover(soup, page=2)
    _tag(soup, ".title .info").decompose()
    with pytest.raises(ValueError):
        _discover(soup)


def test_response_byte_limit_is_enforced() -> None:
    source = _config().model_copy(update={"max_response_bytes": 10})
    with pytest.raises(ValueError):
        _discover(source=source)


@pytest.mark.parametrize(
    "description",
    [
        "This property is reserved.",
        "The property has been sold.",
        "The apartment is for rent.",
        "The property comprises two residential fields.",
        "The property is a mixed-use building.",
        "The asset consists of three apartments.",
    ],
)
def test_description_can_explicitly_exclude_a_sale(description: str) -> None:
    soup = _soup()
    _tag(soup, ".text-container p").string = description
    _rejected(_parse(soup), excluded=True)


def test_occupancy_does_not_imply_unavailability() -> None:
    soup = _soup(831)
    _set(soup, "General", "Occupancy status", "Occupied")
    for row in soup.select(".specifications-container li"):
        if _tag(row, ".name").get_text(strip=True) == "Occupancy status":
            _tag(row, ".value .text").string = "Occupied"
    result = _parse(soup, 831)
    assert result.listing is not None and result.listing.status == ListingStatus.FOR_SALE


@pytest.mark.parametrize("price", ["€1 - €2", "From €100", "", "$100", "€100,000"])
def test_card_price_contract_errors_are_not_silently_skipped(price: str) -> None:
    soup = _catalogue()
    _tag(soup, ".box .price > .amount").string = price
    with pytest.raises(ValueError):
        _discover(soup)


@pytest.mark.parametrize(
    "title",
    [
        "(Share) Residential plot in Nicosia",
        "Reserved house in Nicosia",
        "Apartment for rent in Limassol",
        "Two houses in Nicosia",
        "Commercial field in Nicosia",
    ],
)
def test_excluded_cards_do_not_remove_other_valid_cards(title: str) -> None:
    soup = _catalogue()
    _tag(soup, ".box h3").string = title
    links = _discover(soup)
    assert not any("/1726/" in link.url for link in links)
    assert any("/31296/" in link.url for link in links)


def test_poa_card_is_skipped_and_old_price_does_not_override_current() -> None:
    soup = _catalogue()
    _tag(soup, ".box .price > .amount").string = "POA"
    assert not any("/1726/" in link.url for link in _discover(soup))
    soup = _catalogue()
    old = _tag(_catalogue("catalogue-offer-accepted"), ".price-tag-container").extract()
    _tag(soup, ".box .price").append(old)
    assert _discover(soup) == _discover()


def test_hidden_or_recommended_cards_cannot_fill_missing_catalogue_evidence() -> None:
    soup = _catalogue()
    clone = copy.deepcopy(_tag(soup, ".properties-overview"))
    clone["hidden"] = ""
    soup.append(clone)
    assert _discover(soup) == _discover()
    _tag(soup, ".properties-overview > .item")["hidden"] = ""
    with pytest.raises(ValueError):
        _discover(soup)


def test_terminal_catalogue_never_fabricates_next_page() -> None:
    soup = _catalogue()
    _tag(soup, ".title .info").string = "8 properties"
    _tag(soup, ".paging").decompose()
    assert all(link.page_type == PageType.LISTING for link in _discover(soup))


def test_fixtures_do_not_include_contacts_or_session_material() -> None:
    for fixture in FIXTURES.iterdir():
        text = fixture.read_text(encoding="utf-8").lower()
        assert all(
            word not in text
            for word in (
                "csrf",
                "cookie",
                "token",
                "mailto:",
                "tel:",
                "<form",
                "<script",
                "contact us",
            )
        )
