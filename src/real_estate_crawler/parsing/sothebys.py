"""Conservative parser for the observed Cyprus Sotheby's public sale detail pages."""

import re
from decimal import Decimal
from typing import Any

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

__all__ = ["SothebysParser"]

_DETAIL_URL = re.compile(
    r"https://www\.cyprus-sothebysrealty\.com/property/"
    r"(?P<slug>[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)-(?P<id>(?:pr|f|p)[1-9][0-9]*)"
)
# The source uses dots for price thousands, but decimal points for areas.
_PRICE = re.compile(r"€\s*([1-9][0-9]{0,2}(?:\.[0-9]{3})+|[1-9][0-9]*)(?:\s*(\+\s*VAT))?")
_DECIMAL = r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?"
_TYPES = {
    "apartment": PropertyType.APARTMENT,
    "house": PropertyType.HOUSE,
    "land": PropertyType.LAND,
    "office": PropertyType.COMMERCIAL,
    "industrial": PropertyType.COMMERCIAL,
    "retail": PropertyType.COMMERCIAL,
    "hotel": PropertyType.COMMERCIAL,
    "residential building": PropertyType.RESIDENTIAL_BUILDING,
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
_LABELS = {
    "Price",
    "Property Type",
    "Type",
    "Status",
    "Address",
    "Bedrooms",
    "Bathrooms",
    "Plot Area",
    "Covered Area",
    "Internal Area",
    "Condition",
}
_UNAVAILABLE = re.compile(r"\b(?:rent|rental|sold|withdrawn|reserved)\b", re.IGNORECASE)
_CHALLENGE = re.compile(
    r"just a moment|access denied|verify (?:that )?you are human|checking your browser|"
    r"security check|captcha|attention required",
    re.IGNORECASE,
)


class _Rejected(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class SothebysParser:
    source_id = "cyprus-sothebys"

    def __init__(self, *, name: str = "sothebys") -> None:
        self.name = name

    def parse(self, document: ParserInput) -> ParseResult:
        try:
            listing, issues = _parse(document)
        except _Rejected as exc:
            return ParseResult(
                parser_name=self.name,
                issues=(ParseIssue(exc.field, "not_listing", str(exc)),),
            )
        return ParseResult(parser_name=self.name, listing=listing, issues=tuple(issues))


def _text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ", strip=True).split()) if tag is not None else ""


def _one(root: Tag, selector: str, field: str) -> Tag:
    tags = root.select(selector)
    if len(tags) != 1:
        raise _Rejected(field, "missing or ambiguous property detail evidence")
    return tags[0]


def _document(document: ParserInput) -> tuple[BeautifulSoup, str, str]:
    match = _DETAIL_URL.fullmatch(document.url)
    if match is None:
        raise _Rejected("canonical_url", "not an observed source detail URL")
    soup = BeautifulSoup(document.content, "html.parser")
    if _CHALLENGE.search(_text(soup.title)) or soup.select(
        "#challenge-form, #cf-challenge-running, #challenge-running"
    ):
        raise _Rejected("page", "access challenge, not a property listing")
    canonical = _one(soup, 'link[rel="canonical"]', "canonical_url")
    if canonical.get("href") != document.url:
        raise _Rejected("canonical_url", "canonical does not exactly match requested detail URL")
    # Do not treat script/template contents or explicitly hidden DOM as visible evidence.
    for tag in list(soup.find_all(True)):
        if tag.attrs is None:
            continue
        if (
            tag.name in {"script", "style", "template", "noscript"}
            or tag.has_attr("hidden")
            or tag.get("aria-hidden") == "true"
            or re.search(
                r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
                str(tag.get("style", "")),
                re.IGNORECASE,
            )
        ):
            tag.decompose()
    return soup, match.group("id"), match.group("slug")


def _details(soup: BeautifulSoup) -> dict[str, str]:
    root = _one(soup, ".property-details-section #tab-1", "page")
    details: dict[str, str] = {}
    for row in root.select("tr"):
        labels = row.select("td.pt-name")
        for label in labels:
            key = _text(label)
            if key not in _LABELS:
                continue
            value = label.find_next_sibling("td")
            if not isinstance(value, Tag) or "p-value" not in value.get("class", []):
                continue
            text = _text(value)
            if key in details and details[key] != text:
                raise _Rejected(key.lower(), "conflicting property detail values")
            details[key] = text
    return details


def _price(text: str) -> tuple[Decimal, str | None]:
    match = _PRICE.fullmatch(text)
    if match is None:
        raise _Rejected("price", "expected one positive EUR price, not POA, from, or a range")
    return Decimal(match.group(1).replace(".", "")), "+VAT" if match.group(2) else None


def _address(text: str) -> PostalAddress:
    parts = [part.strip() for part in text.split(",")]
    if (
        len(parts) < 3
        or any(not part for part in parts)
        or parts[0].lower() not in {"cyprus", "cy"}
    ):
        raise _Rejected("address", "expected an explicit Cyprus property address")
    region = _DISTRICTS.get(re.sub(r"\s+district$", "", parts[-1].lower()))
    if region is None:
        raise _Rejected("address", "missing recognized Cyprus district")
    return PostalAddress(country="CY", region=region, locality=", ".join(parts[1:-1]))


def _area(text: str) -> Decimal | None:
    match = re.fullmatch(rf"({_DECIMAL})\s*m\s*(?:2|²)", text)
    area = Decimal(match.group(1)) if match else None
    return area if area is not None and area > 0 else None


def _optional_fields(
    details: dict[str, str],
    property_type: PropertyType,
) -> tuple[dict[str, Any], dict[str, Any], list[ParseIssue]]:
    fields: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    issues: list[ParseIssue] = []
    if details.get("Condition"):
        metadata["condition"] = details["Condition"]
    if "Bathrooms" in details:
        metadata["bathrooms_as_listed"] = details["Bathrooms"]
    if "Plot Area" in details:
        plot_area = _area(details["Plot Area"])
        if plot_area is None:
            issues.append(
                ParseIssue("plot_area_sqm", "invalid_value", "invalid plot area or units")
            )
        else:
            metadata["plot_area_sqm"] = float(plot_area)
    if property_type != PropertyType.LAND:
        # No sum, no total/veranda/plot fallback, and no fallback past invalid Covered Area.
        label = "Covered Area" if "Covered Area" in details else "Internal Area"
        if label in details:
            area = _area(details[label])
            if area is None:
                issues.append(ParseIssue("living_area", "invalid_value", "invalid area or units"))
            else:
                fields.update(living_area=area, living_area_unit=AreaUnit.SQUARE_METERS)
                metadata["area_label"] = label
        for label, field in (("Bedrooms", "bedrooms"), ("Bathrooms", "bathrooms")):
            if label not in details:
                continue
            value = details[label]
            pattern = r"(?:0|[1-9][0-9]*)" if field == "bedrooms" else _DECIMAL
            if re.fullmatch(pattern, value) is None:
                issues.append(ParseIssue(field, "non_exact_value", "room count is not exact"))
            else:
                number = Decimal(value)
                fields[field] = int(number) if field == "bedrooms" else number
    return fields, metadata, issues


def _parse(document: ParserInput) -> tuple[NormalizedListing, list[ParseIssue]]:
    soup, listing_id, slug = _document(document)
    hero = _one(soup, ".pd-hero-text", "page")
    name = _text(_one(hero, "h1", "name"))
    if not name or _CHALLENGE.search(name):
        raise _Rejected("name", "missing property title or access challenge")
    if _UNAVAILABLE.search(name) or _UNAVAILABLE.search(slug):
        raise _Rejected("status", "property is not an available sale")
    if re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-") != slug:
        raise _Rejected("name", "visible property title does not match detail URL")
    ids = [_text(tag) for tag in hero.select(".room-price p") if _text(tag).startswith("ID:")]
    if ids != [f"ID: {listing_id}"]:
        raise _Rejected("source_listing_id", "visible property ID does not match detail URL")
    details = _details(soup)
    if details.get("Type") != "For Sale" or details.get("Status") != "Available":
        raise _Rejected("status", "expected explicit For Sale and Available property details")
    category = details.get("Property Type", "")
    property_type = _TYPES.get(category.lower())
    if property_type is None:
        raise _Rejected("property_type", "missing or unsupported explicit property type")
    price, qualifier = _price(details.get("Price", ""))
    hero_prices = [
        tag for tag in hero.select(".room-price") if _text(tag.select_one("span")) == "Price:"
    ]
    if len(hero_prices) != 1 or _price(_text(_one(hero_prices[0], "p", "price"))) != (
        price,
        qualifier,
    ):
        raise _Rejected("price", "hero and property table prices disagree")
    address = _address(details.get("Address", ""))
    for location in hero.select(".room-location"):
        if _address(_text(location)) != address:
            raise _Rejected("address", "hero and property table locations disagree")
    fields, metadata, issues = _optional_fields(details, property_type)
    if qualifier:
        metadata["price_qualifier"] = qualifier
    return NormalizedListing(
        source_id=SothebysParser.source_id,
        source_listing_id=listing_id,
        canonical_url=AnyHttpUrl(document.url),
        property_type=property_type,
        status=ListingStatus.FOR_SALE,
        price=price,
        currency="EUR",
        address=address,
        source_payload={"name": name, "category": category, "property_details": metadata},
        **fields,
    ), issues
