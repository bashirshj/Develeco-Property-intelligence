"""Conservative parser for verified INDEX.cy English residential detail pages."""

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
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

__all__ = ["IndexCyParser"]

_HOST = "index.cy"
_DETAIL_PATH = re.compile(r"/sale/([1-9][0-9]*)-([a-z0-9-]+)/")
_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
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
    "land and plots": PropertyType.LAND,
    "land": PropertyType.LAND,
    "plot": PropertyType.LAND,
    "plot of land": PropertyType.LAND,
    "field": PropertyType.LAND,
    "apartment": PropertyType.APARTMENT,
    "house": PropertyType.HOUSE,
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


class IndexCyParser:
    source_id = "index-cy"

    def __init__(self, *, name: str = "index_cy") -> None:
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


def _one(root: BeautifulSoup | Tag, selector: str, field: str) -> Tag:
    tags = root.select(selector)
    if len(tags) != 1:
        raise _Rejected(field, "missing or ambiguous property detail evidence")
    return tags[0]


def _detail_url(url: object) -> tuple[str, str]:
    if not isinstance(url, str):
        raise _Rejected("canonical_url", "missing detail URL")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise _Rejected("canonical_url", "invalid detail URL") from exc
    match = _DETAIL_PATH.fullmatch(parts.path)
    if parts.scheme != "https" or parts.netloc != _HOST or match is None:
        raise _Rejected("canonical_url", "not a verified INDEX.cy sale detail URL")
    return f"https://{_HOST}{parts.path}", match.group(1)


def _objects(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _number(value: object) -> Decimal | None:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    text = " ".join(str(value).split())
    if re.fullmatch(_NUMBER, text) is None:
        return None
    number = Decimal(text.replace(",", ""))
    return number if number.is_finite() and number > 0 else None


def _coordinate(value: object) -> Decimal | None:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except ArithmeticError:
        return None
    return number if number.is_finite() else None


def _price(text: str) -> Decimal:
    match = re.fullmatch(rf"€\s*({_NUMBER})", text)
    price = _number(match.group(1)) if match else None
    if price is None:
        raise _Rejected("price", "expected one positive EUR asking price, not POA/from/range")
    return price


def _area(text: str) -> Decimal | None:
    match = re.fullmatch(rf"({_NUMBER})\s*(?:m²|m2|sq\.?\s*m)", text, re.IGNORECASE)
    return _number(match.group(1)) if match else None


def _address(text: str) -> PostalAddress:
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if not parts:
        raise _Rejected("address", "missing property location")
    region = _DISTRICTS.get(re.sub(r"\s+district$", "", parts[-1].lower()).strip())
    if region is None:
        raise _Rejected("address", "no explicit recognized Cyprus district")
    return PostalAddress(country="CY", region=region, locality=", ".join(parts[:-1]) or None)


def _schema(soup: BeautifulSoup, url: str) -> dict[str, Any]:
    objects: list[dict[str, Any]] = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            objects.extend(_objects(json.loads(script.get_text())))
        except (ValueError, RecursionError):
            continue
    matches = [
        obj for obj in objects if obj.get("@type") == "RealEstateListing" and obj.get("url") == url
    ]
    if len(matches) != 1:
        raise _Rejected("page", "expected one RealEstateListing matching the detail URL")
    return matches[0]


def _details(soup: BeautifulSoup) -> dict[str, str]:
    root = _one(soup, "dl.lv2-details", "page")
    rows = [
        (_text(row.select_one("dt")), _text(row.select_one("dd"))) for row in root.select("div")
    ]
    rows.extend(
        (_text(fact.select_one("span")), _text(fact.select_one("strong")))
        for fact in soup.select(".lv2-facts .lv2-fact")
        if _text(fact.select_one("span")).lower()
        in {"bedrooms", "bathrooms", "covered area", "plot", "condition"}
    )
    details: dict[str, str] = {}
    for label, value in rows:
        if not label or not value:
            continue
        key = "plot area" if label.lower() == "plot" else label.lower()
        if key in details and details[key] != value:
            previous_area, current_area = _area(details[key]), _area(value)
            if previous_area is None or previous_area != current_area:
                raise _Rejected(key, "conflicting property detail values")
        details[key] = value
    return details


def _parse(document: ParserInput) -> tuple[NormalizedListing, list[ParseIssue]]:
    url, listing_id = _detail_url(document.url)
    soup = BeautifulSoup(document.content, "html.parser")
    if _CHALLENGE.search(_text(soup.title)):
        raise _Rejected("page", "access challenge, not a property listing")
    canonicals = soup.select('link[rel="canonical"]')
    if not canonicals or any(_detail_url(tag.get("href"))[0] != url for tag in canonicals):
        raise _Rejected("canonical_url", "canonical does not match requested detail")

    schema = _schema(soup, url)
    name = _text(_one(soup, "h1.lv2-title", "name"))
    if not name or name != schema.get("name"):
        raise _Rejected("name", "visible title and listing schema disagree")
    if "for sale" not in name.lower() or _UNAVAILABLE.search(name):
        raise _Rejected("status", "missing visible for-sale evidence")
    if "for-sale" not in url:
        raise _Rejected("status", "detail URL is not a for-sale listing")

    identifier = _one(soup, ".lv2-meta-id", "source_listing_id")
    if _text(identifier) != f"ID {listing_id}" or identifier.get("data-lv2-copy") != listing_id:
        raise _Rejected("source_listing_id", "visible property ID does not match detail URL")

    offer = schema.get("offers")
    if not isinstance(offer, dict) or offer.get("@type") != "Offer":
        raise _Rejected("price", "missing single asking-price Offer")
    if any(key in offer for key in ("lowPrice", "highPrice", "minPrice", "maxPrice")):
        raise _Rejected("price", "price ranges are not a single asking price")
    if offer.get("priceCurrency") != "EUR":
        raise _Rejected("price", "asking price is not in EUR")
    availability = str(offer.get("availability", ""))
    if availability.rsplit("/", 1)[-1] != "InStock":
        raise _Rejected("status", "listing is not explicitly available")
    price = _number(offer.get("price"))
    if price is None:
        raise _Rejected("price", "invalid schema asking price")
    visible_prices = {_price(_text(tag)) for tag in soup.select(".lv2-price")}
    if visible_prices != {price}:
        raise _Rejected("price", "visible asking price and schema Offer disagree")

    details = _details(soup)
    category = details.get("property type", "")
    property_type = _TYPES.get(category.lower())
    if property_type is None:
        raise _Rejected("property_type", "missing or unsupported explicit property type")

    issues: list[ParseIssue] = []
    metadata: dict[str, Any] = {}
    if details.get("reference"):
        metadata["reference"] = details["reference"]
    plot = details.get("plot area")
    if plot:
        area = _area(plot)
        if area is None:
            issues.append(
                ParseIssue("plot_area_sqm", "invalid_value", "invalid plot area or units")
            )
        else:
            title_area = re.match(rf"({_NUMBER})\s*m²", name)
            if (
                property_type == PropertyType.LAND
                and title_area is not None
                and _number(title_area.group(1)) != area
            ):
                raise _Rejected("plot_area_sqm", "title area and plot area disagree")
            metadata["plot_area_sqm"] = float(area)

    bedrooms: int | None = None
    bathrooms: Decimal | None = None
    living_area: Decimal | None = None
    if property_type != PropertyType.LAND:
        raw_bedrooms = details.get("bedrooms")
        if raw_bedrooms is not None:
            if re.fullmatch(r"[0-9]+", raw_bedrooms):
                bedrooms = int(raw_bedrooms)
            else:
                issues.append(
                    ParseIssue("bedrooms", "invalid_value", "bedrooms are not an exact count")
                )
        raw_bathrooms = details.get("bathrooms")
        if raw_bathrooms is not None:
            metadata["bathrooms_as_listed"] = raw_bathrooms
            if re.fullmatch(_NUMBER, raw_bathrooms):
                bathrooms = Decimal(raw_bathrooms.replace(",", ""))
            else:
                issues.append(
                    ParseIssue("bathrooms", "invalid_value", "bathrooms are not an exact count")
                )
        if details.get("condition"):
            metadata["condition"] = details["condition"]
        for label, key in (
            ("covered area", "covered_area_sqm"),
            ("internal area", "internal_area_sqm"),
            ("covered veranda", "covered_veranda_sqm"),
            ("uncovered veranda", "uncovered_veranda_sqm"),
        ):
            raw_area = details.get(label)
            if raw_area is None:
                continue
            parsed_area = _area(raw_area)
            if parsed_area is None:
                issues.append(ParseIssue(key, "invalid_value", "invalid area or units"))
            else:
                metadata[key] = float(parsed_area)
                if label == "covered area":
                    living_area = parsed_area
                    metadata["building_area_basis"] = "covered"

    places = soup.select("a.lv2-meta-place span")
    places.extend(
        tag
        for tag in soup.select(".lv2-meta > span")
        if re.fullmatch(r"[A-Za-z]+ district", _text(tag), re.IGNORECASE)
    )
    if len(places) != 1:
        raise _Rejected("address", "missing or ambiguous property location metadata")
    address = _address(_text(places[0]))
    raw_geo = schema.get("geo")
    geo = raw_geo if isinstance(raw_geo, dict) else {}
    latitude = _coordinate(geo.get("latitude"))
    longitude = _coordinate(geo.get("longitude"))
    if geo and (latitude is None or longitude is None):
        issues.append(ParseIssue("geo", "invalid_value", "invalid listing coordinates"))
        latitude = longitude = None

    updated_at: datetime | None = None
    posted = schema.get("datePosted")
    if isinstance(posted, str):
        try:
            parsed = datetime.fromisoformat(posted.replace("Z", "+00:00"))
        except ValueError:
            issues.append(ParseIssue("datePosted", "invalid_value", "invalid posting date"))
        else:
            updated_at = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed

    return NormalizedListing(
        source_id=IndexCyParser.source_id,
        source_listing_id=listing_id,
        canonical_url=AnyHttpUrl(url),
        property_type=property_type,
        status=ListingStatus.FOR_SALE,
        price=price,
        currency="EUR",
        bedrooms=bedrooms,
        bathrooms=bathrooms,
        living_area=living_area,
        living_area_unit=AreaUnit.SQUARE_METERS if living_area is not None else None,
        address=address,
        latitude=latitude,
        longitude=longitude,
        source_updated_at=updated_at,
        source_payload={
            "name": name,
            "category": category,
            "property_details": metadata,
        },
    ), issues
