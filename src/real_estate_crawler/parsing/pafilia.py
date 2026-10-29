"""Parser for observed Pafilia priced-unit detail pages."""

import math
import re
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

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

__all__ = ["PafiliaParser"]

_DETAIL_PATH = re.compile(
    r"/properties/all/(?P<district>[a-z0-9-]+)/(?P<project>[a-z0-9-]+)/(?P<unit>[a-z0-9-]+)/"
)
_DISTRICTS = {
    "nicosia": "Nicosia",
    "limassol": "Limassol",
    "larnaca": "Larnaca",
    "paphos": "Paphos",
    "famagusta": "Famagusta",
    "kyrenia": "Kyrenia",
}
_TYPES = {
    "apartments": PropertyType.APARTMENT,
    "apartment": PropertyType.APARTMENT,
    "villas": PropertyType.HOUSE,
    "villa": PropertyType.HOUSE,
    "townhouses": PropertyType.TOWNHOUSE,
    "townhouse": PropertyType.TOWNHOUSE,
    "houses": PropertyType.HOUSE,
    "land": PropertyType.LAND,
    "plots": PropertyType.LAND,
    "commercial": PropertyType.COMMERCIAL,
}
_PRICE = re.compile(r"€\s*([1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)(?:\s*(\+\s*VAT))?")
_AREA = re.compile(r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)\s*(?:sqm|m²|m2)")
_CHALLENGE = re.compile(
    r"just a moment|access denied|verify (?:that )?you are human|checking your browser|"
    r"captcha|attention required",
    re.IGNORECASE,
)


class _Rejected(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class PafiliaParser:
    source_id = "pafilia"

    def __init__(self, *, name: str = "pafilia") -> None:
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


def _path(url: str) -> re.Match[str]:
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise _Rejected("canonical_url", "invalid detail URL") from exc
    match = _DETAIL_PATH.fullmatch(parts.path)
    if parts.scheme != "https" or parts.netloc != "www.pafilia.com" or match is None:
        raise _Rejected("canonical_url", "not a verified Pafilia unit detail URL")
    if match.group("district") not in _DISTRICTS:
        raise _Rejected("address", "detail path is not a recognized Cyprus district")
    return match


def _details(soup: BeautifulSoup) -> dict[str, str]:
    root = _one(soup, ".detail-wrap", "page")
    details: dict[str, str] = {}
    for item in root.select(".list-lined-item"):
        name, value = item.select_one("strong"), item.select_one("span")
        if name is None or value is None:
            continue
        key, text = _text(name), _text(value)
        if key in details and details[key] != text:
            raise _Rejected(key.lower(), "conflicting property detail values")
        details[key] = text
    return details


def _price(text: str) -> tuple[Decimal, str | None]:
    match = _PRICE.fullmatch(text)
    if match is None:
        raise _Rejected("price", "expected one positive EUR price, not POA, from, or a range")
    return Decimal(match.group(1).replace(",", "")), "+VAT" if match.group(2) else None


def _area(text: str) -> Decimal | None:
    match = _AREA.fullmatch(text)
    if match is None:
        return None
    value = Decimal(match.group(1).replace(",", ""))
    return value if value > 0 and math.isfinite(float(value)) else None


def _rooms(value: str, field: str, issues: list[ParseIssue]) -> Decimal | int | None:
    if re.fullmatch(r"(?:0|[1-9][0-9]*)", value) is None:
        issues.append(ParseIssue(field, "non_exact_value", "room count is not exact"))
        return None
    number = Decimal(value)
    return int(number) if field == "bedrooms" else number


def _parse(document: ParserInput) -> tuple[NormalizedListing, list[ParseIssue]]:
    match = _path(document.url)
    url = document.url
    soup = BeautifulSoup(document.content, "html.parser")
    if _CHALLENGE.search(_text(soup.title)):
        raise _Rejected("page", "access challenge, not a property listing")
    canonical = _one(soup, 'link[rel="canonical"]', "canonical_url")
    canonical_path = _path(str(canonical.get("href", "")))
    canonical_unit = canonical_path.group("unit")
    requested_unit = match.group("unit")
    if canonical_path.group("district") != match.group("district") or (
        canonical_unit != requested_unit and not canonical_unit.startswith(requested_unit + "-")
    ):
        raise _Rejected("canonical_url", "canonical points at another unit or district")

    # Project marketing microsites use a different path, but the breadcrumb still
    # names the same project and links back to a slug matching the detail path.
    breadcrumb = _one(soup, ".breadcrumb", "page")
    project_link = [
        tag for tag in breadcrumb.select("a[href]") if tag is not breadcrumb.select_one("a")
    ]
    if len(project_link) != 1:
        raise _Rejected("page", "missing project breadcrumb")
    project = _text(project_link[0])
    project_href = urlsplit(str(project_link[0].get("href", ""))).path.rstrip("/")
    if not project or urlsplit(str(project_link[0].get("href", ""))).hostname != "www.pafilia.com":
        raise _Rejected("page", "missing project breadcrumb")
    project_slugs = (f"/{match.group('project')}", f"/{canonical_path.group('project')}")
    if not project_href.endswith(project_slugs):
        raise _Rejected("page", "project breadcrumb does not match detail URL")

    name = _text(_one(soup, "h1.property_title", "name"))
    if not name or re.search(r"\b(?:sold|rent|rental|reserved)\b", name, re.IGNORECASE):
        raise _Rejected("status", "missing available sale property title")

    details = _details(soup)
    if details.get("Property Status") != "For Sale":
        raise _Rejected("status", "expected explicit For Sale property status")
    category = details.get("Property Type", "")
    property_type = _TYPES.get(category.lower())
    if property_type is None:
        raise _Rejected("property_type", "missing or unsupported explicit property type")
    property_id = " ".join(details.get("Property ID", "").split())
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .-]{0,63}", property_id) is None:
        raise _Rejected("source_listing_id", "missing or invalid property ID")
    price, qualifier = _price(details.get("Price", ""))

    region_text = _text(soup.select_one(".hs-meta-widget-data"))
    region = _DISTRICTS.get(region_text.lower())
    if region is not None and region != _DISTRICTS[match.group("district")]:
        raise _Rejected("address", "visible district and detail path disagree")

    fields: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    issues: list[ParseIssue] = []
    if property_type != PropertyType.LAND and "Property Size" in details:
        area = _area(details["Property Size"])
        if area is None:
            issues.append(ParseIssue("living_area", "invalid_value", "invalid property size"))
        else:
            fields.update(living_area=area, living_area_unit=AreaUnit.SQUARE_METERS)
            metadata["area_label"] = "Property Size"
    if "Land Area" in details:
        # Unit pages report a share of project land; it is not the unit's own plot.
        if property_type in {PropertyType.APARTMENT, PropertyType.CONDO}:
            metadata["land_area_as_listed"] = details["Land Area"]
        else:
            plot_area = _area(details["Land Area"])
            if plot_area is None:
                issues.append(ParseIssue("plot_area_sqm", "invalid_value", "invalid land area"))
            else:
                metadata["plot_area_sqm"] = float(plot_area)
    if "Bedrooms" in details:
        fields["bedrooms"] = _rooms(details["Bedrooms"], "bedrooms", issues)
    listed_bathrooms = details.get("Bathrooms", details.get("Bathroom"))
    if listed_bathrooms:
        metadata["bathrooms_as_listed"] = listed_bathrooms
        fields["bathrooms"] = _rooms(listed_bathrooms, "bathrooms", issues)
    if qualifier:
        metadata["price_qualifier"] = qualifier

    address = PostalAddress(
        region=_DISTRICTS[match.group("district")],
        locality=None,
        country="CY",
    )
    payload: dict[str, Any] = {
        "name": f"{project} · {name}",
        "category": category,
        "property_details": metadata,
    }
    return NormalizedListing(
        source_id=PafiliaParser.source_id,
        source_listing_id=f"{match.group('project')}:{property_id}",
        canonical_url=AnyHttpUrl(url),
        property_type=property_type,
        status=ListingStatus.FOR_SALE,
        price=price,
        currency="EUR",
        address=address,
        source_payload=payload,
        **fields,
    ), issues
