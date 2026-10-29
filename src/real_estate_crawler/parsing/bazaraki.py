import re
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from bs4 import BeautifulSoup

from real_estate_crawler.parsing.json_ld import JsonLdParser
from real_estate_crawler.parsing.models import (
    AreaUnit,
    ParseIssue,
    ParseResult,
    ParserInput,
    PostalAddress,
    PropertyType,
)

_CATEGORY_PROPERTY_TYPES = {
    "Plots of land": PropertyType.LAND,
    "Prefabricated houses": PropertyType.HOUSE,
    "Commercial property": PropertyType.OTHER,
    "Residential buildings": PropertyType.OTHER,
}


class BazarakiParser:
    source_id = "bazaraki"

    def __init__(self, *, name: str = "bazaraki") -> None:
        self.name = name
        self._json_ld = JsonLdParser(source_id=self.source_id, name=name)

    def parse(self, document: ParserInput) -> ParseResult:
        result = self._json_ld.parse(document)
        if result.listing is None:
            return result

        soup = BeautifulSoup(document.content, "html.parser")
        details = _property_details(soup)
        location = _location(soup)
        listing = result.listing
        issues = list(result.issues)
        updates: dict[str, Any] = {}
        if listing.property_type == PropertyType.UNKNOWN:
            category = listing.source_payload.get("category")
            if isinstance(category, str):
                updates["property_type"] = _CATEGORY_PROPERTY_TYPES.get(
                    category.rsplit(">", 1)[-1].strip(), PropertyType.UNKNOWN
                )

        _capture_update(updates, issues, "bedrooms", details, "bedrooms", _integer)
        _capture_update(updates, issues, "bathrooms", details, "bathrooms", Decimal)
        _capture_update(updates, issues, "living_area", details, "property area", _decimal_text)
        if "living_area" in updates:
            updates["living_area_unit"] = _area_unit(details["property area"])
        if listing.address is None and location:
            updates["address"] = PostalAddress(locality=location)
        updates["source_payload"] = {
            **listing.source_payload,
            "bazaraki_html": {"details": details, "location": location},
        }

        enriched = listing.model_copy(
            update={
                field: value
                for field, value in updates.items()
                if field in {"source_payload", "property_type"} or getattr(listing, field) is None
            }
        )
        return ParseResult(
            parser_name=result.parser_name,
            listing=enriched,
            issues=tuple(issues),
        )


def _property_details(soup: BeautifulSoup) -> dict[str, str]:
    details: dict[str, str] = {}
    for label in soup.find_all("dt"):
        value = label.find_next_sibling("dd")
        if value is None:
            continue
        key = label.get_text(" ", strip=True).lower().rstrip(":")
        text = value.get_text(" ", strip=True)
        if key and text:
            details.setdefault(key, text)
    return details


def _location(soup: BeautifulSoup) -> str | None:
    for text in soup.find_all(string=re.compile(r"^\s*Location\s*$", re.IGNORECASE)):
        parent = text.parent
        if parent is None or parent.parent is None:
            continue
        value = parent.parent.get_text(" ", strip=True)
        match = re.search(r"Location\s*:?\s*(.+)", value, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return None


def _capture_update(
    updates: dict[str, Any],
    issues: list[ParseIssue],
    field: str,
    details: dict[str, str],
    label: str,
    extractor: Callable[[str], object],
) -> None:
    value = details.get(label)
    if value is None:
        return
    if field in {"bedrooms", "bathrooms"} and re.fullmatch(r"\d+\s*\+", value):
        issues.append(ParseIssue(field, "non_exact_value", f"source gives a lower bound: {value}"))
        return
    try:
        updates[field] = extractor(value)
    except (ValueError, InvalidOperation) as exc:
        issues.append(ParseIssue(field, "invalid_value", str(exc)[:500]))


def _integer(value: str) -> int:
    number = _decimal_text(value)
    if number != number.to_integral_value():
        raise ValueError("expected a whole number")
    return int(number)


def _decimal_text(value: str) -> Decimal:
    match = re.search(r"[0-9]+(?:[.,][0-9]+)?", value)
    if match is None:
        raise ValueError(f"not a numeric value: {value}")
    return Decimal(match.group().replace(",", "."))


def _area_unit(value: str) -> AreaUnit | None:
    normalized = value.lower()
    if any(unit in normalized for unit in ("m²", "m2", "sq m", "sq. m")):
        return AreaUnit.SQUARE_METERS
    if any(unit in normalized for unit in ("ft²", "ft2", "sq ft", "sq. ft")):
        return AreaUnit.SQUARE_FEET
    return None
