"""Conservative adapters for the verified English DOM and HOME sale detail pages."""

import json
import math
import re
from collections.abc import Iterator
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

__all__ = ["DomParser", "HomeParser"]

_DOM_PATH = re.compile(r"/en/catalog/sale/([1-9][0-9]*)/")
_HOME_PATH = re.compile(r"/real-estate-for-sale/[a-z0-9-]+-for-sale-in-[a-z0-9-]+-([1-9][0-9]*)/?")
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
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
_TYPES = {
    "apartment": PropertyType.APARTMENT,
    "penthouse": PropertyType.APARTMENT,
    "penthouse apartment": PropertyType.APARTMENT,
    "studio": PropertyType.APARTMENT,
    "house": PropertyType.HOUSE,
    "villa": PropertyType.HOUSE,
    "house / villa": PropertyType.HOUSE,
    "bungalow": PropertyType.HOUSE,
    "detached house": PropertyType.HOUSE,
    "semi-detached house": PropertyType.HOUSE,
    "townhouse": PropertyType.TOWNHOUSE,
    "maisonette": PropertyType.TOWNHOUSE,
    "land": PropertyType.LAND,
    "plot": PropertyType.LAND,
    "plot of land": PropertyType.LAND,
    "commercial": PropertyType.COMMERCIAL,
    "commercial property": PropertyType.COMMERCIAL,
    "office": PropertyType.COMMERCIAL,
    "shop": PropertyType.COMMERCIAL,
    "warehouse": PropertyType.COMMERCIAL,
    "residential building": PropertyType.RESIDENTIAL_BUILDING,
}
_RESIDENTIAL = {
    PropertyType.HOUSE,
    PropertyType.APARTMENT,
    PropertyType.CONDO,
    PropertyType.TOWNHOUSE,
}


class _Rejected(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class DomParser:
    source_id = "dom"

    def __init__(self, *, name: str = "dom") -> None:
        self.name = name

    def parse(self, document: ParserInput) -> ParseResult:
        try:
            listing, issues = _parse_dom(document)
        except _Rejected as exc:
            return _rejected(self.name, exc)
        return ParseResult(parser_name=self.name, listing=listing, issues=tuple(issues))


class HomeParser:
    source_id = "home-cy"

    def __init__(self, *, name: str = "home_cy") -> None:
        self.name = name

    def parse(self, document: ParserInput) -> ParseResult:
        try:
            listing, issues = _parse_home(document)
        except _Rejected as exc:
            return _rejected(self.name, exc)
        return ParseResult(parser_name=self.name, listing=listing, issues=tuple(issues))


def _rejected(name: str, exc: _Rejected) -> ParseResult:
    return ParseResult(
        parser_name=name,
        issues=(ParseIssue(exc.field, "not_listing", str(exc)),),
    )


def _text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ", strip=True).split()) if tag is not None else ""


def _detail_url(url: object, host: str, pattern: re.Pattern[str]) -> tuple[str, str]:
    if not isinstance(url, str):
        raise _Rejected("canonical_url", "missing detail URL")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise _Rejected("canonical_url", "invalid detail URL") from exc
    match = pattern.fullmatch(parts.path)
    if parts.scheme != "https" or parts.netloc != host or match is None:
        raise _Rejected("canonical_url", "not a verified source sale detail URL")
    return f"https://{host}{parts.path}", match.group(1)


def _document(
    document: ParserInput, host: str, pattern: re.Pattern[str]
) -> tuple[BeautifulSoup, str, str]:
    url, listing_id = _detail_url(document.url, host, pattern)
    soup = BeautifulSoup(document.content, "html.parser")
    title = _text(soup.title).lower()
    if any(
        phrase in title for phrase in ("just a moment", "access denied", "verify you are human")
    ):
        raise _Rejected("page", "access challenge, not a listing")
    canonicals = soup.select('link[rel="canonical"]')
    if not canonicals or any(
        _detail_url(tag.get("href"), host, pattern)[0] != url for tag in canonicals
    ):
        raise _Rejected("canonical_url", "canonical does not match requested detail")
    # Scripts are processed separately by DOM, never as visible sale/type evidence.
    return soup, url, listing_id


def _property_type(category: str) -> PropertyType:
    property_type = _TYPES.get(category.lower())
    if property_type is None:
        raise _Rejected("property_type", "missing or unsupported visible property type")
    return property_type


def _number(value: object, *, zero_allowed: bool = False) -> Decimal | None:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    text = " ".join(str(value).split())
    if re.fullmatch(_NUMBER, text) is None:
        return None
    number = Decimal(text.replace(",", "").replace(" ", ""))
    if not number.is_finite() or not math.isfinite(float(number)):
        return None
    if number < 0 or (number == 0 and not zero_allowed):
        return None
    return number


def _price(text: str) -> tuple[Decimal, str | None]:
    match = re.fullmatch(
        rf"(?:€\s*|EUR\s+)({_NUMBER})(?:\s*((?:\+|plus|incl\.?)\s*VAT))?",
        text,
        re.IGNORECASE,
    )
    price = _number(match.group(1)) if match else None
    if price is None:
        raise _Rejected("price", "expected one positive EUR asking price, not POA/from/range")
    return price, match.group(2) if match else None


def _area(value: str) -> Decimal | None:
    match = re.fullmatch(rf"({_NUMBER})\s*(?:m²|m2|sq\.?\s*m)", value, re.IGNORECASE)
    return _number(match.group(1)) if match else None


def _district(value: str) -> str | None:
    return _DISTRICTS.get(re.sub(r"\s+district$", "", value.lower()).strip())


def _country(value: object) -> None:
    if isinstance(value, dict):
        value = value.get("name") or value.get("@id")
    if value is not None and (not isinstance(value, str) or value.lower() not in {"cy", "cyprus"}):
        raise _Rejected("address", "property country is not Cyprus")


def _address(region: str, locality: str) -> PostalAddress:
    district = _district(region)
    if district is None:
        raise _Rejected("address", "no explicit recognized Cyprus district")
    return PostalAddress(region=district, locality=locality or None, country="CY")


def _details_fields(
    details: dict[str, str], property_type: PropertyType, area_label: str, plot_label: str
) -> tuple[dict[str, Any], dict[str, Any], list[ParseIssue]]:
    fields: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    issues: list[ParseIssue] = []
    if details.get("condition"):
        metadata["condition"] = details["condition"]
    plot = details.get(plot_label)
    if plot:
        number = _area(plot)
        if number is None:
            issues.append(
                ParseIssue("plot_area_sqm", "invalid_value", "invalid plot area or units")
            )
        else:
            metadata["plot_area_sqm"] = float(number)
    # DOM floorSize is TOTAL area (including terraces), not the labelled living area.
    # HOME covered area similarly must never be combined with verandas or land.
    if property_type != PropertyType.LAND and details.get(area_label):
        area = _area(details[area_label])
        if area is None:
            issues.append(
                ParseIssue("living_area", "invalid_value", "invalid building area or units")
            )
        else:
            fields.update(living_area=area, living_area_unit=AreaUnit.SQUARE_METERS)
            metadata["area_label"] = area_label
    # Non-residential DOM pages have populated bedroom/bathroom template fields.
    if property_type in _RESIDENTIAL:
        for field in ("bedrooms", "bathrooms"):
            value = details.get(field)
            if not value:
                continue
            if field == "bathrooms" or re.fullmatch(r"[0-9]+\s*\+", value):
                metadata[f"{field}_as_listed"] = value
            number = _number(value, zero_allowed=True)
            if number is None or (field == "bedrooms" and number != number.to_integral_value()):
                issues.append(ParseIssue(field, "non_exact_value", "room count is not exact"))
            else:
                fields[field] = int(number) if field == "bedrooms" else number
    return fields, metadata, issues


def _listing(
    *,
    source_id: str,
    listing_id: str,
    url: str,
    name: str,
    category: str,
    property_type: PropertyType,
    price: Decimal,
    qualifier: str | None,
    address: PostalAddress,
    fields: dict[str, Any],
    metadata: dict[str, Any],
) -> NormalizedListing:
    if qualifier:
        metadata["price_qualifier"] = qualifier
    payload: dict[str, Any] = {"name": name, "category": category}
    if metadata:
        payload["property_details"] = metadata
    return NormalizedListing(
        source_id=source_id,
        source_listing_id=listing_id,
        canonical_url=AnyHttpUrl(url),
        property_type=property_type,
        status=ListingStatus.FOR_SALE,
        price=price,
        currency="EUR",
        address=address,
        source_payload=payload,
        **fields,
    )


def _objects(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _dom_schema(soup: BeautifulSoup, url: str) -> dict[str, Any]:
    objects: list[dict[str, Any]] = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            objects.extend(_objects(json.loads(script.get_text())))
        except (ValueError, RecursionError):
            continue
    by_id = {
        obj["@id"]: obj for obj in objects if isinstance(obj.get("@id"), str) and "@type" in obj
    }

    def resolve(value: object) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise _Rejected("page", "missing property schema object")
        if set(value) == {"@id"} and isinstance(value["@id"], str):
            value = by_id.get(value["@id"], {})
        return value

    def identity(obj: dict[str, Any], *, required_url: bool = False) -> None:
        if required_url and "url" not in obj:
            raise _Rejected("canonical_url", "property schema has no URL")
        for key in ("url", "@id"):
            if key in obj and _detail_url(obj[key], "dom.com.cy", _DOM_PATH)[0] != url:
                raise _Rejected("canonical_url", "foreign property schema identity")

    matches = [
        obj for obj in objects if obj.get("@type") == "RealEstateListing" and obj.get("url") == url
    ]
    if len(matches) != 1:
        raise _Rejected("page", "expected one matching RealEstateListing")
    page = matches[0]
    identity(page, required_url=True)
    entity = resolve(page.get("mainEntity"))
    identity(entity, required_url=True)
    offer = resolve(entity.get("offers", page.get("offers")))
    identity(offer)
    if "offers" in page:
        page_offer = resolve(page["offers"])
        identity(page_offer)
        if page_offer != offer:
            raise _Rejected("price", "page and property offers disagree")
    if offer.get("@type") != "Offer" or any(
        key in offer for key in ("lowPrice", "highPrice", "minPrice", "maxPrice")
    ):
        raise _Rejected("price", "expected a single asking-price Offer")
    function = offer.get("businessFunction")
    if function is not None and function != "http://purl.org/goodrelations/v1#Sell":
        raise _Rejected("status", "offer is not for sale")
    return {"address": entity.get("address"), "offer": offer}


def _dom_details(root: Tag) -> dict[str, str]:
    labels = {
        "type",
        "city",
        "district",
        "country",
        "living area",
        "land area",
        "plot area",
        "bedrooms count",
        "bathrooms",
        "condition",
    }
    details: dict[str, str] = {}
    for tag in root.find_all(["span", "p"]):
        label = _text(tag).lower().rstrip(":")
        if label not in labels or not _text(tag).endswith(":"):
            continue
        sibling = tag.find_next_sibling()
        if sibling is not None:
            details.setdefault(label, _text(sibling))
    if "bedrooms count" in details:
        details["bedrooms"] = details["bedrooms count"]
    return details


def _parse_dom(document: ParserInput) -> tuple[NormalizedListing, list[ParseIssue]]:
    soup, url, listing_id = _document(document, "dom.com.cy", _DOM_PATH)
    root = soup.select_one("main")
    if root is None:
        raise _Rejected("page", "missing property detail content")
    name = _text(root.select_one("h1"))
    match = re.search(r"№\s*([0-9]+)\s*$", name)
    if match is None or match.group(1) != listing_id:
        raise _Rejected("source_listing_id", "visible property ID does not match URL")
    breadcrumb = root.select_one('nav[aria-label="Breadcrumb"]')
    sale = breadcrumb.select_one('a[href="/en/catalog/sale/"]') if breadcrumb else None
    if _text(sale).lower() != "property for sale" or re.search(r"\b(?:rent|rental)\b", name, re.I):
        raise _Rejected("status", "missing visible property sale evidence")
    current = _text(breadcrumb.select_one('[aria-current="page"]')) if breadcrumb else ""
    if current != f"№{listing_id}":
        raise _Rejected("source_listing_id", "breadcrumb ID does not match URL")
    details = _dom_details(root)
    category = details.get("type", "")
    if not category and breadcrumb:
        categories = [_text(tag) for tag in breadcrumb.select("a") if _text(tag).lower() in _TYPES]
        if len(categories) == 1:
            category = categories[0]
    property_type = _property_type(category)
    price, qualifier = _price(_text(root.select_one("div.items-baseline.gap-2")))
    schema = _dom_schema(soup, url)
    offer = schema["offer"]
    if offer.get("priceCurrency") != "EUR" or _number(offer.get("price")) != price:
        raise _Rejected("price", "visible asking price and property Offer disagree")
    schema_address = schema.get("address")
    if not isinstance(schema_address, dict):
        schema_address = {}
    _country(schema_address.get("addressCountry"))
    _country(details.get("country"))
    # DOM calls the Cyprus district 'City' / addressLocality, and the local area
    # 'District' / addressRegion. Do not guess districts from arbitrary places.
    region = details.get("city", schema_address.get("addressLocality", ""))
    locality = details.get("district", schema_address.get("addressRegion", ""))
    if not isinstance(region, str) or not isinstance(locality, str):
        raise _Rejected("address", "invalid property location")
    fields, metadata, issues = _details_fields(
        details,
        property_type,
        "living area",
        "land area" if "land area" in details else "plot area",
    )
    return _listing(
        source_id="dom",
        listing_id=listing_id,
        url=url,
        name=name,
        category=category,
        property_type=property_type,
        price=price,
        qualifier=qualifier,
        address=_address(region, locality),
        fields=fields,
        metadata=metadata,
    ), issues


def _parse_home(document: ParserInput) -> tuple[NormalizedListing, list[ParseIssue]]:
    soup, url, listing_id = _document(document, "home.cy", _HOME_PATH)
    name = _text(soup.select_one(".headline h1"))
    title = re.fullmatch(r"(.+?) for sale(?: in .+)?", name, re.IGNORECASE)
    if title is None or re.search(r"\b(?:rent|rental)\b", name, re.I):
        raise _Rejected("status", "missing visible property sale title")
    category = title.group(1)
    property_type = _property_type(category)
    ids = [
        _text(tag) for tag in soup.select(".disclaimer li") if _text(tag).startswith("Listing ID:")
    ]
    if ids != [f"Listing ID: #{listing_id}"]:
        raise _Rejected("source_listing_id", "visible Listing ID does not match URL")
    price, qualifier = _price(_text(soup.select_one(".price")))
    details: dict[str, str] = {}
    for spec in soup.select(".specifications .spec"):
        label, value = _text(spec.select_one(".name")), _text(spec.select_one(".value"))
        if label and value:
            details.setdefault(label.lower(), value)
    _country(details.get("country"))
    location = [part.strip() for part in _text(soup.select_one(".location")).split(",")]
    if location[-1].lower() in {"cy", "cyprus"}:
        location.pop()
    if not location:
        raise _Rejected("address", "missing property location")
    address = _address(location[-1], ", ".join(location[:-1]))
    fields, metadata, issues = _details_fields(details, property_type, "covered area", "plot area")
    return _listing(
        source_id="home-cy",
        listing_id=listing_id,
        url=url,
        name=name,
        category=category,
        property_type=property_type,
        price=price,
        qualifier=qualifier,
        address=address,
        fields=fields,
        metadata=metadata,
    ), issues
