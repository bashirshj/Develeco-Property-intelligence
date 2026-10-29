import re
from decimal import Decimal
from typing import Any, NoReturn

from bs4 import BeautifulSoup, Tag
from pydantic import AnyHttpUrl

from real_estate_crawler.parsing.models import (
    AreaUnit,
    ListingStatus,
    NormalizedListing,
    ParseIssue,
    ParseResult,
    ParserInput,
    PostalAddress,
    PropertyType,
)

_DETAIL_URL = re.compile(
    r"https://www\.altia\.com\.cy/property/([1-9][0-9]*)/[a-z0-9]+(?:-[a-z0-9]+)*"
)
_INTEGER = r"(?:[1-9][0-9]{0,2}(?:\.[0-9]{3})+|[1-9][0-9]*)"
_UNAVAILABLE = re.compile(
    r"\b(?:rent|rental|sold|reserved|withdrawn|unavailable|offer[ -]+accepted|"
    r"under[ -]+offer|closed[ -]+tender|tender[ -]+closed)\b",
    re.I,
)
_OUT_OF_SCOPE = re.compile(
    r"\b(?:mixed[ -]use|commercial|industrial|office|shop|retail|warehouse|hotel|"
    r"complex(?:es)?|blocks?|buildings?(?!\s+plot)|apartments|houses|villas|plots|fields|"
    r"properties|shares?|fractional|undivided)\b|\b[0-9]+\s*/\s*[0-9]+\b|[0-9]+\s*%",
    re.I,
)
_SHARE_DESCRIPTION = re.compile(
    r"\b(?:undivided|fractional)\s+(?:share|interest)\b|"
    r"\b(?:[0-9]+\s*/\s*[0-9]+|[0-9]+(?:\.[0-9]+)?\s*%)\s*(?:share|interest)\b|"
    r"\bshare\s+(?:of|in)\s+(?:the\s+)?(?:property|field|plot|house|apartment)\b",
    re.I,
)
_COLLECTIVE_DESCRIPTION = re.compile(
    r"\b(?:the|this) (?:property|asset|sale) (?:comprises|consists of|includes) "
    r"(?:two|three|four|five|six|[2-9][0-9]*) (?:residential |agricultural )?"
    r"(?:apartments|houses|plots|fields|properties)\b|"
    r"\b(?:the|this) (?:property|asset) is (?:a |an )?"
    r"(?:mixed[ -]use|commercial|industrial|whole|entire) (?:building|complex)\b",
    re.I,
)
_DESCRIPTION_STATUS = re.compile(
    r"\b(?:the|this) (?:property|apartment|house|plot|field) "
    r"(?:is|has been) (?:currently )?(?:for rent|sold|reserved|withdrawn|unavailable)\b",
    re.I,
)
_TYPES = {
    "apartment": PropertyType.APARTMENT,
    "penthouse": PropertyType.APARTMENT,
    "studio": PropertyType.APARTMENT,
    "house": PropertyType.HOUSE,
    "home": PropertyType.HOUSE,
    "villa": PropertyType.HOUSE,
    "bungalow": PropertyType.HOUSE,
    "maisonette": PropertyType.HOUSE,
    "townhouse": PropertyType.HOUSE,
    "plot": PropertyType.LAND,
    "field": PropertyType.LAND,
}
_DISTRICTS = {
    "nicosia": "Nicosia",
    "lefkosia": "Nicosia",
    "limassol": "Limassol",
    "lemesos": "Limassol",
    "larnaca": "Larnaca",
    "larnaka": "Larnaca",
    "paphos": "Paphos",
    "pafos": "Paphos",
    "famagusta": "Famagusta",
    "ammochostos": "Famagusta",
    "kyrenia": "Kyrenia",
    "keryneia": "Kyrenia",
}


class _Rejected(ValueError):
    def __init__(self, field: str, message: str, code: str = "invalid_value") -> None:
        super().__init__(message)
        self.field = field
        self.code = code


class AltiaParser:
    source_id = "altia"

    def __init__(self, *, name: str = "altia") -> None:
        self.name = name

    def parse(self, document: ParserInput) -> ParseResult:
        try:
            listing = _parse(document)
        except _Rejected as exc:
            return ParseResult(
                parser_name=self.name,
                issues=(ParseIssue(exc.field, exc.code, str(exc)),),
            )
        except (UnicodeError, RecursionError) as exc:
            return ParseResult(
                parser_name=self.name,
                issues=(ParseIssue("page", "not_listing", str(exc)),),
            )
        return ParseResult(parser_name=self.name, listing=listing)


def _text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ", strip=True).split()) if tag is not None else ""


def _one(root: Tag, selector: str, field: str) -> Tag:
    tags = root.select(selector)
    if len(tags) != 1:
        raise _Rejected(field, "missing or ambiguous property evidence")
    return tags[0]


def _visible_soup(content: str) -> BeautifulSoup:
    soup = BeautifulSoup(content, "html.parser")
    for tag in list(soup.find_all(True)):
        if tag.attrs is None:
            continue
        if (
            tag.name in {"script", "style", "template", "noscript"}
            or tag.has_attr("hidden")
            or str(tag.get("aria-hidden", "")).lower() == "true"
            or re.search(
                r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
                str(tag.get("style", "")),
                re.I,
            )
        ):
            tag.decompose()
    return soup


def _identity(url: str) -> str:
    match = _DETAIL_URL.fullmatch(url)
    if match is None:
        raise _Rejected("canonical_url", "not an exact Altia detail URL", "not_listing")
    return match[1]


def _exclude(field: str, message: str) -> NoReturn:
    raise _Rejected(field, message, "excluded_listing")


def _category(title: str) -> tuple[str, PropertyType]:
    if not title:
        raise _Rejected("name", "missing property title")
    if _UNAVAILABLE.search(title):
        _exclude("status", "not an available sale")
    if _OUT_OF_SCOPE.search(title):
        _exclude("property_type", "commercial, collective or fractional property")
    match = re.search(r"\b(" + "|".join(_TYPES) + r")\b", title, re.I)
    if match is None:
        raise _Rejected("property_type", "title has no recognized property type", "not_listing")
    return match[0], _TYPES[match[0].lower()]


def _asking_price(root: Tag) -> tuple[Decimal, str | None]:
    price = _one(root, ".price", "price")
    for child in price.children:
        if isinstance(child, Tag):
            if not {"amount", "text", "price-tag-container"}.intersection(child.get("class", [])):
                raise _Rejected("price", "unrecognized price component")
        elif str(child).strip():
            raise _Rejected("price", "unexpected unlabelled price text")
    amount = _text(_one(price, ":scope > .amount", "price"))
    if re.fullmatch(r"(?:POA|price (?:on|upon) (?:request|application))", amount, re.I):
        _exclude("price", "price on application")
    match = re.fullmatch(rf"€\s*({_INTEGER})", amount)
    if match is None:
        raise _Rejected("price", "expected one current positive EUR price")
    qualifiers = [_text(tag) for tag in price.select(":scope > .text")]
    if len(qualifiers) > 1 or any(
        re.fullmatch(r"\+\s*(?:partial\s+)?VAT", text, re.I) is None for text in qualifiers
    ):
        raise _Rejected("price", "unsupported or ambiguous price qualifier")
    return Decimal(match[1].replace(".", "")), qualifiers[0] if qualifiers else None


def _pairs(root: Tag, selector: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for row in root.select(selector):
        name = _one(row, ":scope > .name", "property_details")
        value = name.find_next_sibling()
        if not isinstance(value, Tag) or "value" not in value.get("class", []):
            raise _Rejected("property_details", "detail name has no sibling value")
        if len(row.select(":scope > .value")) != 1:
            raise _Rejected("property_details", "ambiguous detail value")
        key, text = _text(name), _text(value)
        if not key or not text or (key in result and result[key] != text):
            raise _Rejected("property_details", "empty or inconsistent repeated detail")
        result[key] = text
    return result


def _sections(main: Tag) -> tuple[dict[str, dict[str, str]], str]:
    sections: dict[str, dict[str, str]] = {}
    descriptions: list[str] = []
    extras: list[Tag] = []
    for item in main.select(":scope > .content-item"):
        heading = _text(item.select_one(":scope > .headline > h2"))
        if heading == "Property description":
            descriptions.append(_text(_one(item, ":scope > .text-container", "description")))
        elif heading == "Extra information":
            extras.append(item)
    if len(extras) != 1 or len(descriptions) != 1 or not descriptions[0]:
        raise _Rejected("page", "missing or ambiguous description/extra information", "not_listing")
    for section in extras[0].select(":scope > .content-item"):
        heading = _text(_one(section, ":scope > .headline > h3", "property_details"))
        if heading not in {"General", "Plot", "Building", "Unit"}:
            raise _Rejected("property_details", "unrecognized property section")
        container = _one(section, ":scope > .data-container", "property_details")
        values = _pairs(container, ":scope > ul > li")
        previous = sections.setdefault(heading, {})
        for key, value in values.items():
            if key in previous and previous[key] != value:
                raise _Rejected("property_details", "conflicting repeated section values")
            previous[key] = value
    if not sections:
        raise _Rejected("property_details", "missing property sections")
    summary = _pairs(main, ":scope > .content-item > .specifications-container > ul > li")
    for group, key in (
        ("Unit", "Covered area"),
        ("Unit", "Bedrooms"),
        ("Unit", "Bathrooms"),
        ("Plot", "Land size"),
        ("Building", "Year built"),
        ("General", "Occupancy status"),
    ):
        summary_value = sections.get(group, {}).get(key)
        if key in summary and summary_value is not None and summary[key] != summary_value:
            raise _Rejected(key, "summary and labelled property detail disagree")
    return sections, descriptions[0]


def _area(value: str, field: str) -> Decimal:
    # Observed DOM areas use dot thousands; unverified decimal formats stay ambiguous.
    match = re.fullmatch(rf"({_INTEGER})\s*m²", value)
    if match is None:
        raise _Rejected(field, "invalid or ambiguous area; expected exact square metres")
    return Decimal(match[1].replace(".", ""))


def _address(location: str) -> PostalAddress:
    parts = [part.strip() for part in location.split(",")]
    if not all(parts):
        raise _Rejected("address", "missing property location")
    if parts[-1].lower() in {"cy", "cyprus"}:
        parts.pop()
    region = _DISTRICTS.get(re.sub(r"\s+district$", "", parts[-1].lower())) if parts else None
    if region is None:
        raise _Rejected("address", "last location component is not a known Cyprus district")
    return PostalAddress(region=region, locality=", ".join(parts[:-1]) or None, country="CY")


def _coordinates(main: Tag) -> dict[str, Decimal]:
    maps = main.select(":scope > .content-item > .map-container > .map")
    if not maps:
        return {}
    coordinates: set[tuple[Decimal, Decimal]] = set()
    for tag in maps:
        values: list[Decimal] = []
        for attribute, limit in (("data-lat", 90), ("data-lng", 180)):
            text = str(tag.get(attribute, ""))
            if re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", text) is None:
                raise _Rejected("coordinates", "missing or invalid coordinate pair")
            value = Decimal(text)
            if not -limit <= value <= limit:
                raise _Rejected("coordinates", "coordinate outside valid range")
            values.append(value)
        coordinates.add((values[0], values[1]))
    if len(coordinates) != 1:
        raise _Rejected("coordinates", "conflicting coordinate pairs")
    latitude, longitude = coordinates.pop()
    return {"latitude": latitude, "longitude": longitude}


def _parse(document: ParserInput) -> NormalizedListing:
    listing_id = _identity(document.url)
    soup = _visible_soup(document.content.decode("utf-8"))
    canonical = _one(soup, 'link[rel="canonical"]', "canonical_url")
    if canonical.get("href") != document.url:
        raise _Rejected("canonical_url", "canonical does not exactly match requested property")
    page = _one(soup, ".page-container", "page")
    content = _one(page, ":scope > section.page > .content", "page")
    header = _one(content, ":scope > .property-header", "page")
    title = _text(_one(header, ".headline > h1", "name"))
    if _text(_one(header, ".reference", "source_listing_id")) != f"#{listing_id}":
        raise _Rejected("source_listing_id", "visible reference does not match detail URL")
    for favorite in page.select(":scope > .gallery-container .favorite[data-ref]"):
        if favorite.get("data-ref") != listing_id:
            raise _Rejected("source_listing_id", "favorite reference disagrees with property")
    category, property_type = _category(title)
    main = _one(content, ":scope > .panel-container > .main", "page")
    aside = _one(content, ":scope > .panel-container > aside.sticky", "status")
    for tag in [
        *header.select(".tags .tag"),
        *aside.select(":scope > .tags .tag"),
        *main.select(":scope > .content-item > .tags .tag"),
        *page.select(":scope > .gallery-container .tags .tag"),
    ]:
        if _UNAVAILABLE.search(_text(tag)):
            _exclude("status", "explicit unavailable property badge")
    actions = aside.select(":scope > a[href]")
    offers = [tag for tag in actions if _text(tag).lower() == "make an offer"]
    if len(offers) != 1 or offers[0].get("href") not in {
        f"/property/{listing_id}/make-an-offer",
        f"https://www.altia.com.cy/property/{listing_id}/make-an-offer",
    }:
        raise _Rejected("status", "missing property-specific sale offer action", "not_listing")
    price, qualifier = _asking_price(header)
    sections, description = _sections(main)
    if _SHARE_DESCRIPTION.search(description) or _COLLECTIVE_DESCRIPTION.search(description):
        _exclude("property_type", "explicit fractional or collective sale in description")
    if _DESCRIPTION_STATUS.search(description):
        _exclude("status", "property description explicitly states an unavailable sale")
    for key, value in sections.get("General", {}).items():
        if key.lower() in {"status", "availability", "availability status", "transaction type"}:
            if _UNAVAILABLE.search(value):
                _exclude("status", "property details explicitly exclude an available sale")
    unit = sections.get("Unit", {})
    metadata: dict[str, Any] = {
        "source_sections": sections,
        "description": description,
    }
    if qualifier:
        metadata["price_qualifier"] = qualifier
    occupancy = sections.get("General", {}).get("Occupancy status")
    if occupancy:
        metadata["occupancy_status"] = occupancy
    fields: dict[str, Any] = _coordinates(main)
    plot = sections.get("Plot", {}).get("Land size")
    if plot is not None:
        area = _area(plot, "plot_area_sqm")
        if property_type == PropertyType.APARTMENT:
            metadata["building_plot_area_sqm"] = float(area)
        else:
            metadata["plot_area_sqm"] = float(area)
    if property_type == PropertyType.LAND:
        metadata["land_kind"] = category
    else:
        if "Covered area" in unit:
            fields["living_area"] = _area(unit["Covered area"], "living_area")
            fields["living_area_unit"] = AreaUnit.SQUARE_METERS
            metadata["area_label"] = "Unit / Covered area"
        for label, field in (("Bedrooms", "bedrooms"), ("Bathrooms", "bathrooms")):
            if label in unit:
                if re.fullmatch(r"[0-9]+", unit[label]) is None:
                    raise _Rejected(field, "room count is not an exact integer")
                fields[field] = int(unit[label]) if field == "bedrooms" else Decimal(unit[label])
    return NormalizedListing(
        source_id="altia",
        source_listing_id=listing_id,
        canonical_url=AnyHttpUrl(document.url),
        property_type=property_type,
        status=ListingStatus.FOR_SALE,
        price=price,
        currency="EUR",
        address=_address(_text(_one(header, ".location", "address"))),
        source_payload={"name": title, "category": category, "property_details": metadata},
        **fields,
    )
