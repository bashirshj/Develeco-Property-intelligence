import json
import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar

from bs4 import BeautifulSoup
from pydantic import ValidationError

from real_estate_crawler.frontier import InvalidUrlError, canonicalize_url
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

_RESIDENCE_TYPES = frozenset(
    {
        "Apartment",
        "Condominium",
        "House",
        "Residence",
        "SingleFamilyResidence",
        "Townhouse",
    }
)
_DEFAULT_SCHEMA_TYPES = _RESIDENCE_TYPES | {"LandParcel", "Product", "RealEstateListing"}
_PLOT_LABELS = frozenset({"plotsize", "landsize", "plotarea", "landarea"})
# Fox's title vocabulary, reused from the reviewed site-specific parser. Some listings
# carry no about/type node at all, so the source's own title is the only type evidence.
_TITLE_RESIDENTIAL_TYPES = {
    "apartment": PropertyType.APARTMENT,
    "studio": PropertyType.APARTMENT,
    "penthouse": PropertyType.APARTMENT,
    "house": PropertyType.HOUSE,
    "villa": PropertyType.HOUSE,
    "bungalow": PropertyType.HOUSE,
    "maisonette": PropertyType.HOUSE,
    "townhouse": PropertyType.TOWNHOUSE,
    "plot": PropertyType.LAND,
    "land": PropertyType.LAND,
    "field": PropertyType.LAND,
    "agricultural": PropertyType.LAND,
}
_TITLE_COMMERCIAL_WORDS = frozenset(
    {
        "shop",
        "restaurant",
        "office",
        "warehouse",
        "hotel",
        "cafe",
        "bar",
        "store",
        "showroom",
        "factory",
        "garage",
        "parking",
    }
)
_T = TypeVar("_T")


class JsonLdParser:
    def __init__(
        self,
        *,
        source_id: str,
        name: str = "json_ld",
        schema_types: frozenset[str] = _DEFAULT_SCHEMA_TYPES,
    ) -> None:
        self.source_id = source_id
        self.name = name
        self._schema_types = schema_types

    def parse(self, document: ParserInput) -> ParseResult:
        soup = BeautifulSoup(document.content, "html.parser")
        scripts = [
            script
            for script in soup.find_all("script")
            if str(script.get("type", "")).split(";", 1)[0].strip().lower() == "application/ld+json"
        ]
        if not scripts:
            return ParseResult(
                parser_name=self.name,
                issues=(ParseIssue("json_ld", "not_found", "no JSON-LD script blocks found"),),
            )

        issues: list[ParseIssue] = []
        nodes: list[dict[str, Any]] = []
        for block_index, script in enumerate(scripts):
            payload = script.decode_contents().strip()
            if not payload:
                issues.append(ParseIssue(f"json_ld[{block_index}]", "empty", "empty JSON-LD block"))
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError as exc:
                issues.append(ParseIssue(f"json_ld[{block_index}]", "invalid_json", str(exc)[:500]))
                continue
            nodes.extend(_walk_nodes(data))

        candidate = self._select_candidate(nodes, document.url)
        if candidate is None:
            issues.append(
                ParseIssue("json_ld", "entity_not_found", "no supported property entity found")
            )
            return ParseResult(parser_name=self.name, issues=tuple(issues))

        node_index = {
            str(node["@id"]): node
            for node in nodes
            if "@id" in node and isinstance(node["@id"], str)
        }
        listing, mapping_issues = self._map_listing(candidate, node_index, document)
        return ParseResult(
            parser_name=self.name,
            listing=listing,
            issues=tuple((*issues, *mapping_issues)),
        )

    def _select_candidate(
        self,
        nodes: list[dict[str, Any]],
        document_url: str,
    ) -> dict[str, Any] | None:
        candidates = [node for node in nodes if self._schema_types & _node_types(node)]
        if not candidates:
            return None

        def score(node: dict[str, Any]) -> int:
            types = _node_types(node)
            value = len({"url", "address", "offers", "price", "identifier", "geo"} & set(node))
            if "RealEstateListing" in types:
                value += 30
            elif types & _RESIDENCE_TYPES:
                value += 20
            if _scalar(node.get("url")) == document_url:
                value += 100
            return value

        return max(candidates, key=score)

    def _map_listing(
        self,
        candidate: dict[str, Any],
        index: dict[str, dict[str, Any]],
        document: ParserInput,
    ) -> tuple[NormalizedListing | None, list[ParseIssue]]:
        issues: list[ParseIssue] = []
        residence = self._residence(candidate, index)
        offers = _related_nodes(
            _find_value((candidate, residence), ("offers", "priceSpecification")),
            index,
        )
        offer = offers[0] if offers else {}
        pages = _related_nodes(
            _find_value((candidate, residence), ("mainEntityOfPage",)),
            index,
        )
        page = pages[0] if pages else {}
        nodes = (offer, candidate, residence)

        def capture(field: str, extractor: Callable[[], _T]) -> _T | None:
            try:
                return extractor()
            except (InvalidUrlError, ValueError, InvalidOperation, TypeError) as exc:
                issues.append(ParseIssue(field, "invalid_value", str(exc)[:500]))
                return None

        raw_price = _find_value(nodes, ("price",))
        currency = _string(_find_value(nodes, ("priceCurrency", "currency")))
        if currency is None:
            currency = _currency_from_price(_scalar(raw_price))

        area = _find_value((residence, candidate), ("floorSize", "livingArea"))
        area_unit = _area_unit(
            _string(
                _find_value((area if isinstance(area, dict) else {},), ("unitCode", "unitText"))
            )
            or _string(_find_value((residence, candidate), ("floorSizeUnit", "livingAreaUnit")))
        )

        property_type = _property_type(
            _string(_find_value((residence, candidate), ("propertyType", "additionalType")))
            or " ".join(sorted(_node_types(residence)))
        )
        if property_type is PropertyType.UNKNOWN:
            title_type, commercial = _title_scope(_string(candidate.get("name")))
            if commercial:
                return None, [
                    ParseIssue(
                        "property_type",
                        "excluded_listing",
                        "commercial property outside the residential scope",
                    )
                ]
            if title_type is not None:
                property_type = title_type
        plot_subjects = (
            residence,
            *_related_nodes(_find_value((candidate,), ("about", "item", "mainEntity")), index),
            candidate,
        )
        plot_area = capture("plot_area_sqm", lambda: _plot_square_meters(plot_subjects))
        if plot_area is not None and property_type is PropertyType.UNKNOWN:
            property_type = PropertyType.LAND
        payload = (
            candidate
            if plot_area is None
            else {**candidate, "property_details": {"plot_area_sqm": float(plot_area)}}
        )

        values: dict[str, Any] = {
            "source_id": self.source_id,
            "source_listing_id": _string(
                _find_value((candidate, residence), ("identifier", "sku", "listingId"))
                or _find_value((candidate, residence), ("@id",))
            )
            or document.url,
            "canonical_url": capture(
                "canonical_url",
                lambda: canonicalize_url(
                    _string(
                        _find_value(
                            (candidate, residence),
                            ("url", "mainEntityOfPage"),
                        )
                    )
                    or document.url,
                    base_url=document.url,
                ),
            ),
            "property_type": property_type,
            "status": _listing_status(
                _string(_find_value(nodes, ("listingStatus", "status", "availability")))
            ),
            "price": (
                capture("price", lambda: _required_decimal(raw_price))
                if raw_price is not None
                else None
            ),
            "currency": currency.upper() if currency else None,
            "bedrooms": capture(
                "bedrooms",
                lambda: _optional_integer(
                    _find_value((residence, candidate), ("numberOfBedrooms", "bedrooms"))
                ),
            ),
            "bathrooms": capture(
                "bathrooms",
                lambda: _optional_decimal(
                    _find_value(
                        (residence, candidate),
                        ("numberOfBathroomsTotal", "numberOfBathrooms", "bathrooms"),
                    )
                ),
            ),
            "living_area": capture("living_area", lambda: _quantity_value(area)),
            "living_area_unit": area_unit,
            "address": _postal_address(
                _find_value((residence, candidate), ("address",)),
                index,
            ),
            "latitude": capture(
                "latitude", lambda: _geo_value(residence, candidate, index, "latitude")
            ),
            "longitude": capture(
                "longitude", lambda: _geo_value(residence, candidate, index, "longitude")
            ),
            "source_updated_at": capture(
                "source_updated_at",
                lambda: _optional_datetime(
                    _find_value(
                        (candidate, residence, page),
                        ("dateModified", "datePosted", "datePublished"),
                    )
                ),
            ),
            "source_payload": payload,
        }

        try:
            return NormalizedListing.model_validate(values), issues
        except ValidationError as exc:
            for error in exc.errors():
                field = str(error["loc"][0])
                issues.append(ParseIssue(field, "validation_error", error["msg"]))
                values.pop(field, None)
            try:
                return NormalizedListing.model_validate(values), issues
            except ValidationError:
                return None, issues

    def _residence(
        self,
        candidate: dict[str, Any],
        index: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        if _node_types(candidate) & _RESIDENCE_TYPES:
            return candidate
        related = _find_value((candidate,), ("about", "item", "mainEntity"))
        for node in _related_nodes(related, index):
            if _node_types(node) & (_RESIDENCE_TYPES | {"LandParcel"}):
                return node
        return candidate


def _walk_nodes(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_nodes(child)


def _node_types(node: dict[str, Any]) -> set[str]:
    value = node.get("@type")
    if isinstance(value, list):
        return {str(item) for item in value}
    return {str(value)} if value else set()


def _related_nodes(value: Any, index: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    values = value if isinstance(value, list) else [value]
    nodes: list[dict[str, Any]] = []
    for item in values:
        if not isinstance(item, dict):
            continue
        reference = item.get("@id")
        if isinstance(reference, str) and reference in index:
            nodes.append({**index[reference], **item})
        else:
            nodes.append(item)
    return nodes


def _find_value(nodes: Iterable[dict[str, Any]], keys: tuple[str, ...]) -> Any:
    for node in nodes:
        for key in keys:
            if key in node and node[key] is not None:
                return node[key]
    return None


def _scalar(value: Any) -> Any:
    if isinstance(value, list):
        return _scalar(value[0]) if value else None
    if isinstance(value, dict):
        for key in ("value", "name", "@id"):
            if key in value:
                return _scalar(value[key])
        return None
    return value


def _string(value: Any) -> str | None:
    scalar = _scalar(value)
    if scalar is None:
        return None
    text = str(scalar).strip()
    return text or None


def _decimal(value: Any) -> Decimal:
    scalar = _scalar(value)
    if isinstance(scalar, bool) or scalar is None:
        raise ValueError("numeric value is missing")
    if isinstance(scalar, str):
        cleaned = re.sub(r"[^0-9.,-]", "", scalar).replace(",", "")
        if not cleaned:
            raise ValueError(f"not a numeric value: {scalar}")
        scalar = cleaned
    result = Decimal(str(scalar))
    if not result.is_finite():
        raise ValueError("numeric value must be finite")
    return result


def _required_decimal(value: Any) -> Decimal:
    return _decimal(value)


def _optional_decimal(value: Any) -> Decimal | None:
    return _decimal(value) if value is not None else None


def _optional_integer(value: Any) -> int | None:
    if value is None:
        return None
    number = _decimal(value)
    if number != number.to_integral_value():
        raise ValueError("expected a whole number")
    return int(number)


def _quantity_value(value: Any) -> Decimal | None:
    if value is None:
        return None
    return _decimal(value)


def _plot_square_meters(nodes: tuple[dict[str, Any], ...]) -> Decimal | None:
    for node in nodes:
        entries = node.get("additionalProperty")
        for entry in entries if isinstance(entries, list) else [entries]:
            if not isinstance(entry, dict):
                continue
            if _token(_string(entry.get("name"))) not in _PLOT_LABELS:
                continue
            unit = _area_unit(_string(entry.get("unitCode")) or _string(entry.get("unitText")))
            if unit is not AreaUnit.SQUARE_METERS:
                continue
            value = _decimal(entry.get("value"))
            if value > 0:
                return value
    return None


def _currency_from_price(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return {"$": "USD", "€": "EUR", "£": "GBP"}.get(next((c for c in value if c in "$€£"), ""))


def _property_type(value: str | None) -> PropertyType:
    token = _token(value)
    if "townhouse" in token:
        return PropertyType.TOWNHOUSE
    if "singlefamily" in token or "house" in token:
        return PropertyType.HOUSE
    if "condo" in token:
        return PropertyType.CONDO
    if "apartment" in token:
        return PropertyType.APARTMENT
    if "land" in token:
        return PropertyType.LAND
    if token in {"", "residence", "product", "realestatelisting"}:
        return PropertyType.UNKNOWN
    return PropertyType.OTHER


def _title_scope(name: str | None) -> tuple[PropertyType | None, bool]:
    """Leftmost type word in the source's own title: (residential type, is commercial)."""
    for word in re.findall(r"[a-z]+", (name or "").lower()):
        if word in _TITLE_COMMERCIAL_WORDS:
            return None, True
        if word in _TITLE_RESIDENTIAL_TYPES:
            return _TITLE_RESIDENTIAL_TYPES[word], False
    return None, False


def _listing_status(value: str | None) -> ListingStatus:
    token = _token(value)
    if token in {"active", "forsale", "instock", "available"}:
        return ListingStatus.FOR_SALE
    if token in {"forrent", "forlease", "rental"}:
        return ListingStatus.FOR_RENT
    if token in {"pending", "undercontract", "contingent"}:
        return ListingStatus.PENDING
    if token in {"sold", "soldout"}:
        return ListingStatus.SOLD
    if token in {"withdrawn", "offmarket", "outofstock", "inactive"}:
        return ListingStatus.WITHDRAWN
    return ListingStatus.UNKNOWN


def _token(value: str | None) -> str:
    if not value:
        return ""
    local = re.split(r"[/#]", value)[-1]
    return re.sub(r"[^a-z0-9]", "", local.lower())


def _area_unit(value: str | None) -> AreaUnit | None:
    token = _token(value)
    if token in {"ft2", "ftk", "sqft", "squarefoot", "squarefeet", "squarefootage"}:
        return AreaUnit.SQUARE_FEET
    if token in {"m2", "mtk", "sqm", "squaremeter", "squaremeters", "squaremetre", "squaremetres"}:
        return AreaUnit.SQUARE_METERS
    return None


def _postal_address(value: Any, index: dict[str, dict[str, Any]]) -> PostalAddress | None:
    nodes = _related_nodes(value, index)
    if not nodes:
        text = _string(value)
        return PostalAddress(street_address=text) if text else None
    node = nodes[0]
    address = PostalAddress(
        street_address=_string(node.get("streetAddress")),
        unit=_string(_find_value((node,), ("unitNumber", "suite", "apartmentNumber"))),
        locality=_string(node.get("addressLocality")),
        region=_string(node.get("addressRegion")),
        postal_code=_string(node.get("postalCode")),
        country=_string(node.get("addressCountry")),
    )
    return address if address.model_dump(exclude_none=True) else None


def _geo_value(
    residence: dict[str, Any],
    candidate: dict[str, Any],
    index: dict[str, dict[str, Any]],
    key: str,
) -> Decimal | None:
    value = _find_value((residence, candidate), ("geo",))
    nodes = _related_nodes(value, index)
    if not nodes or key not in nodes[0]:
        return None
    return _decimal(nodes[0][key])


def _optional_datetime(value: Any) -> datetime | None:
    text = _string(value)
    if text is None:
        return None
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
