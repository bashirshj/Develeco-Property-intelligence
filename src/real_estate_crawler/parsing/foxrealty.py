"""Offline adapter for the captured FOX Realty detail contract."""

import json
import re
from collections.abc import Iterator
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

__all__ = ["FoxRealtyParser"]

_DETAIL = re.compile(r"https://foxrealty\.com\.cy/property/([1-9][0-9]*)/?")
_DECIMAL = r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?"
_PRICE = re.compile(r"€\s*([1-9][0-9]{0,2}(?:\.[0-9]{3})+|[1-9][0-9]*)(?:\s*(\+\s*VAT))?")
_TYPES = {
    "Apartment": PropertyType.APARTMENT,
    "House": PropertyType.HOUSE,
    "Plot": PropertyType.LAND,
    "Agricultural": PropertyType.LAND,
    "Field": PropertyType.LAND,
}
_SCHEMA_TYPES = {
    "WebPage",
    "BreadcrumbList",
    "ListItem",
    "RealEstateListing",
    "WebSite",
    "RealEstateAgent",
    "ImageObject",
    "CommunicateAction",
    "ContactAction",
    "ScheduleAction",
    "EntryPoint",
    "QuantitativeValue",
    "PostalAddress",
    "GeoCoordinates",
    "Offer",
    "ContactPoint",
    "Country",
}
_UNAVAILABLE = re.compile(
    r"\b(?:rent|rental|rented|reserved|sold|withdrawn|unavailable|not available|"
    r"under offer|off market|let agreed|whole building|entire building)\b",
    re.I,
)
_SHARE = re.compile(
    r"\b(?:undivided|fractional)\b|"
    r"\b(?:\d+\s*/\s*\d+|\d+(?:\.\d+)?\s*%|half|quarter)\s*(?:share|interest|ownership)\b|"
    r"\bshare\s+(?:of|in)\b|\b(?:shared?|partial)\s+ownership\b|\bshares?\s+for\s+sale\b",
    re.I,
)
_LABELS = {
    "Bedrooms:": "bedrooms",
    "Full Bathroom:": "bathrooms",
    "Guest WC:": "guest_wc",
    "Internal Area:": "living_area",
    "Plot Area:": "plot_area_sqm",
    "Covered veranda:": "covered_veranda_sqm",
    "Uncovered veranda:": "uncovered_veranda_sqm",
    "Condition:": "condition",
    "Status:": "status",
}
_ICONS = {
    "Bedrooms": "bedrooms",
    "Bathrooms": "bathrooms",
    "Guest WC": "guest_wc",
    "Internal Area": "living_area",
    "Plot Area": "plot_area_sqm",
    "Covered veranda": "covered_veranda_sqm",
    "Uncovered veranda": "uncovered_veranda_sqm",
}


class _Rejected(ValueError):
    def __init__(self, field: str, message: str, code: str = "not_listing") -> None:
        super().__init__(message)
        self.field = field
        self.code = code


class FoxRealtyParser:
    source_id = "foxrealty"

    def __init__(self, *, name: str = "foxrealty") -> None:
        self.name = name

    def parse(self, document: ParserInput) -> ParseResult:
        try:
            listing, issues = _parse(document)
        except _Rejected as exc:
            return ParseResult(
                parser_name=self.name,
                issues=(ParseIssue(exc.field, exc.code, str(exc)),),
            )
        return ParseResult(parser_name=self.name, listing=listing, issues=tuple(issues))


def _text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ", strip=True).split()) if tag is not None else ""


def _one(root: Tag, selector: str, field: str) -> Tag:
    tags = root.select(selector)
    if len(tags) != 1:
        raise _Rejected(field, "missing or ambiguous detail evidence")
    return tags[0]


def _url(value: object) -> tuple[str, str]:
    match = _DETAIL.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise _Rejected("canonical_url", "not an observed FOX detail URL")
    return f"https://foxrealty.com.cy/property/{match[1]}", match[1]


def _objects(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _schema(soup: BeautifulSoup, url: str) -> tuple[dict[str, Any], dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    objects: list[dict[str, Any]] = []
    try:
        for script in soup.select('script[type="application/ld+json"]'):
            data = json.loads(script.get_text(), object_pairs_hook=_unique_keys)
            if not isinstance(data, dict) or not isinstance(data.get("@graph"), list):
                raise ValueError("expected captured @graph contract")
            if any(not isinstance(node, dict) for node in data["@graph"]):
                raise ValueError("invalid graph node")
            nodes.extend(data["@graph"])
            objects.extend(_objects(data))
    except (ValueError, RecursionError) as exc:
        raise _Rejected("schema", "invalid JSON-LD graph", "invalid_schema") from exc
    for node in nodes:
        kind = node.get("@type")
        if not isinstance(kind, str) or kind not in {
            "WebPage",
            "BreadcrumbList",
            "RealEstateListing",
            "WebSite",
            "RealEstateAgent",
        }:
            raise _Rejected("schema", "unverified graph entity", "invalid_schema")
    for obj in objects:
        kind = obj.get("@type")
        if kind is not None and (not isinstance(kind, str) or kind not in _SCHEMA_TYPES):
            raise _Rejected("schema", "unverified or conflicting schema type", "invalid_schema")
    listings = [node for node in nodes if node.get("@type") == "RealEstateListing"]
    if not listings:
        raise _Rejected("schema", "missing property RealEstateListing")
    listing = listings[0]
    if any(obj != listing for obj in objects if obj.get("@type") == "RealEstateListing"):
        raise _Rejected("schema", "multiple property entities", "invalid_schema")
    if listing.get("url") != url or listing.get("@id") != f"{url}#listing":
        raise _Rejected("canonical_url", "property schema identity does not match detail URL")
    reference = {"@id": f"{url}#listing"}
    if listing.get("mainEntity") != reference:
        raise _Rejected("schema", "expected listing self-reference", "invalid_schema")
    for page in (obj for obj in objects if obj.get("@type") == "WebPage"):
        if (
            page.get("url") != url
            or page.get("@id") != f"{url}#webpage"
            or page.get("mainEntity") != reference
        ):
            raise _Rejected("schema", "WebPage identifies a different entity", "invalid_schema")
    offer = listing.get("offers")
    if not isinstance(offer, dict) or offer.get("@type") != "Offer":
        raise _Rejected("price", "expected a single Offer", "invalid_schema")
    if any(obj != offer for obj in objects if obj.get("@type") == "Offer") or any(
        "offers" in obj and obj != listing for obj in objects
    ):
        raise _Rejected("price", "contradictory property offers", "invalid_schema")
    if (
        offer.get("@id") != f"{url}#offer"
        or offer.get("url") != url
        or offer.get("itemOffered") != reference
    ):
        raise _Rejected("canonical_url", "Offer identifies a different property")
    if any(key in offer for key in ("lowPrice", "highPrice", "minPrice", "maxPrice")):
        raise _Rejected("price", "range rather than an asking price", "excluded_listing")
    if "priceSpecification" in offer:
        raise _Rejected("price", "unverified additional price schema", "invalid_price")
    availability = offer.get("availability")
    if availability != "https://schema.org/InStock":
        code = (
            "excluded_listing"
            if isinstance(availability, str)
            and availability
            in {
                "https://schema.org/OutOfStock",
                "https://schema.org/SoldOut",
                "https://schema.org/Discontinued",
                "https://schema.org/Reserved",
            }
            else "invalid_status"
        )
        raise _Rejected("status", "Offer is not explicitly available", code)
    if "businessFunction" in offer and offer["businessFunction"] != (
        "http://purl.org/goodrelations/v1#Sell"
    ):
        raise _Rejected("status", "Offer is not for sale", "excluded_listing")
    return listing, offer


def _visible(soup: BeautifulSoup) -> None:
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
                re.I,
            )
        ):
            tag.decompose()


def _price_issue(value: object) -> str:
    if value is None or _number(value) == 0:
        return "excluded_listing"
    if isinstance(value, str) and (
        not value.strip()
        or re.search(r"\b(?:POA|POR|on request|on application|from)\b", value, re.I)
        or re.search(r"\d\s*(?:[-–—]|to)\s*€?\s*\d", value, re.I)
        or re.fullmatch(r"€\s*0(?:\.0+)?(?:\s*\+\s*VAT)?", value)
    ):
        return "excluded_listing"
    return "invalid_price"


def _price(text: str) -> tuple[Decimal, str | None]:
    match = _PRICE.fullmatch(text)
    if match is None:
        raise _Rejected("price", "no single positive asking price", _price_issue(text))
    return Decimal(match[1].replace(".", "")), "+VAT" if match[2] else None


def _number(value: object, *, signed: bool = False) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    text = str(value)
    if len(text) > 30 or re.fullmatch((r"-?" if signed else "") + _DECIMAL, text) is None:
        return None
    return Decimal(text)


def _headers(soup: BeautifulSoup, listing_id: str) -> tuple[str, Decimal, str | None]:
    hero = _one(soup, ".prop-main-inf", "page")
    name = _text(_one(hero, "h1", "name"))
    prices: list[tuple[Decimal, str | None]] = []
    for root in [hero, *soup.select(".property-title")]:
        titles = [_text(tag) for tag in root.select("h1, h2")]
        badges = root.select(".property-badges")
        if any(_UNAVAILABLE.search(value) or _SHARE.search(value) for value in titles) or any(
            _UNAVAILABLE.search(_text(badge)) for badge in badges
        ):
            raise _Rejected(
                "status", "property is outside available whole-property sales", "excluded_listing"
            )
        if titles != [name]:
            raise _Rejected("name", "property headers disagree")
        refs = [_text(tag) for tag in root.select(".ref-num")]
        if not refs or any(re.fullmatch(rf"Ref:\s*{listing_id}", ref) is None for ref in refs):
            raise _Rejected("source_listing_id", "visible Ref does not match detail URL")
        if not badges or any(_text(badge) != "FOR SALE" for badge in badges):
            raise _Rejected("status", "missing unambiguous FOR SALE badge", "invalid_status")
        blocks = root.select(".property-price")
        if not blocks:
            raise _Rejected("price", "no asking price", "excluded_listing")
        for block in blocks:
            values = block.select(".proprice")
            if not values:
                raise _Rejected("price", "no asking price", "excluded_listing")
            for value in values:
                prices.append(_price(_text(value)))
            if _text(block) != " ".join(_text(value) for value in values):
                raise _Rejected("price", "ambiguous price block", "invalid_price")
    if any(price != prices[0] for price in prices):
        raise _Rejected("price", "property header prices disagree", "invalid_price")
    return name, *prices[0]


def _details(soup: BeautifulSoup) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for row in soup.select(".property-inform .information-list li"):
        labels = row.find_all("span", recursive=False)
        known = [label for label in labels if _text(label) in _LABELS]
        for label in known:
            key = _LABELS[_text(label)]
            value = " ".join(
                _text(child) if isinstance(child, Tag) else str(child)
                for child in label.next_siblings
            )
            values.setdefault(key, []).append(" ".join(value.split()) if len(labels) == 1 else "")
    for row in soup.select(".prop-main-inf .listing-icons li"):
        labels = row.select("p")
        if len(labels) == 1 and _text(labels[0]) in _ICONS:
            key = _ICONS[_text(labels[0])]
            spans = row.select("span")
            values.setdefault(key, []).append(_text(spans[0]) if len(spans) == 1 else "")
    return values


def _address(schema: dict[str, Any], title: list[str]) -> PostalAddress:
    value = schema.get("address")
    if not isinstance(value, dict) or value.get("@type") != "PostalAddress":
        raise _Rejected("address", "missing property address", "invalid_address")
    region, locality = value.get("addressRegion"), value.get("addressLocality")
    if value.get("addressCountry") != "CY" or not isinstance(region, str) or not region.strip():
        raise _Rejected("address", "expected explicit Cyprus region", "invalid_address")
    if locality is not None and not isinstance(locality, str):
        raise _Rejected("address", "invalid locality", "invalid_address")
    if title[2] != region or (locality and title[3:] != [locality]):
        raise _Rejected("address", "title and schema location disagree", "invalid_address")
    return PostalAddress(country="CY", region=region, locality=locality or None)


def _optional(
    schema: dict[str, Any],
    details: dict[str, list[str]],
    property_type: PropertyType,
) -> tuple[dict[str, Any], dict[str, Any], list[ParseIssue]]:
    fields: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    issues: list[ParseIssue] = []
    areas = {
        "living_area": ("floorSize", "Internal Area"),
        "plot_area_sqm": ("landSize", "Plot Area"),
        "covered_veranda_sqm": (None, "Covered veranda"),
        "uncovered_veranda_sqm": (None, "Uncovered veranda"),
    }
    schema_rooms = {"bedrooms": "numberOfBedrooms", "bathrooms": "numberOfBathroomsTotal"}
    for field in (*areas, *schema_rooms, "guest_wc", "condition"):
        if property_type == PropertyType.LAND and field in {
            "living_area",
            "bedrooms",
            "bathrooms",
            "guest_wc",
        }:
            continue
        raw = details.get(field, [])
        if not raw:
            continue
        if field == "condition":
            if raw[0] and all(value == raw[0] for value in raw):
                metadata[field] = raw[0]
            else:
                issues.append(ParseIssue(field, "invalid_value", "ambiguous condition"))
            continue
        numbers: list[Decimal | None] = []
        for value in raw:
            if field in areas:
                match = re.fullmatch(rf"({_DECIMAL})\s*m²", value)
                number = _number(match[1]) if match else None
                numbers.append(number if number is not None and number > 0 else None)
            else:
                number = _number(value)
                numbers.append(
                    number if number is not None and number == number.to_integral_value() else None
                )
        schema_key = areas[field][0] if field in areas else schema_rooms.get(field)
        if schema_key is not None and schema_key in schema:
            value = schema[schema_key]
            if field in areas:
                number = (
                    _number(value.get("value"))
                    if (isinstance(value, dict) and value.get("unitCode") == "MTK")
                    else None
                )
            else:
                number = _number(value)
            numbers.append(number)
        if None in numbers or any(number != numbers[0] for number in numbers):
            issues.append(
                ParseIssue(field, "invalid_value", "invalid or conflicting optional value")
            )
            continue
        number = numbers[0]
        assert number is not None
        if field == "living_area":
            fields.update(living_area=number, living_area_unit=AreaUnit.SQUARE_METERS)
            metadata["area_label"] = "Internal Area"
        elif field in schema_rooms:
            fields[field] = int(number) if field == "bedrooms" else number
        else:
            metadata[field] = float(number) if field in areas else int(number)
            if field in areas:
                metadata[field.removesuffix("_sqm") + "_label"] = areas[field][1]
    if "geo" in schema:
        geo = schema["geo"]
        lat, lon = (None, None)
        if isinstance(geo, dict) and geo.get("@type") == "GeoCoordinates":
            lat = _number(geo.get("latitude"), signed=True)
            lon = _number(geo.get("longitude"), signed=True)
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
            fields.update(latitude=lat, longitude=lon)
        else:
            issues.append(
                ParseIssue("coordinates", "invalid_value", "invalid explicit coordinate pair")
            )
    return fields, metadata, issues


def _parse(document: ParserInput) -> tuple[NormalizedListing, list[ParseIssue]]:
    url, listing_id = _url(document.url)
    soup = BeautifulSoup(document.content, "html.parser")
    canonicals = soup.select('link[rel="canonical"]')
    if not canonicals or any(_url(tag.get("href"))[0] != url for tag in canonicals):
        raise _Rejected("canonical_url", "canonical does not match requested detail")
    schema, offer = _schema(soup, url)
    _visible(soup)
    name, price, qualifier = _headers(soup, listing_id)
    title = name.split(", ")
    if len(title) < 3 or not title[0]:
        raise _Rejected("name", "missing explicit type and sale title")
    if title[0] not in _TYPES:
        raise _Rejected(
            "property_type", "unsupported or out-of-scope property type", "excluded_listing"
        )
    if title[1] != "For Sale":
        raise _Rejected("status", "title is not for sale", "excluded_listing")
    if schema.get("name") != name:
        raise _Rejected("name", "schema and visible property title disagree")
    if _SHARE.search(str(schema.get("description", ""))) or any(
        _SHARE.search(_text(tag)) for tag in soup.select(".property-details")
    ):
        raise _Rejected("property_type", "fractional property ownership", "excluded_listing")
    schema_price = _number(offer.get("price"))
    if schema_price is None or schema_price <= 0:
        raise _Rejected("price", "no single positive Offer price", _price_issue(offer.get("price")))
    if offer.get("priceCurrency") != "EUR" or schema_price != price:
        raise _Rejected("price", "Offer and visible EUR price disagree", "invalid_price")
    details = _details(soup)
    if any(_UNAVAILABLE.search(value) for value in details.get("status", [])):
        raise _Rejected("status", "property status is unavailable", "excluded_listing")
    property_type = _TYPES[title[0]]
    fields, metadata, issues = _optional(schema, details, property_type)
    if qualifier:
        metadata["price_qualifier"] = qualifier
    return NormalizedListing(
        source_id=FoxRealtyParser.source_id,
        source_listing_id=listing_id,
        canonical_url=AnyHttpUrl(url),
        property_type=property_type,
        status=ListingStatus.FOR_SALE,
        price=schema_price,
        currency="EUR",
        address=_address(schema, title),
        source_payload={"name": name, "category": title[0], "property_details": metadata},
        **fields,
    ), issues
