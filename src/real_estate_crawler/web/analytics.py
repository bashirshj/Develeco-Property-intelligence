import csv
import io
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from math import isfinite
from statistics import median
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from real_estate_crawler.geography import canonical_area, district_name
from real_estate_crawler.web.duplicates import BASIS, group_rows, member

ASSET_LABELS = {
    "apartment": "Apartments",
    "house": "Houses",
    "land": "Land & plots",
    "commercial": "Commercial",
    "residential_building": "Residential buildings",
    "other": "Other",
}


class Filters(BaseModel):
    district: str = Field(default="", max_length=120)
    area: str = Field(default="", max_length=200)
    asset_type: str = Field(default="", max_length=40)
    condition: str = Field(default="", max_length=100)
    bedrooms: int | None = Field(default=None, ge=0, le=100)
    min_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    min_area: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_area: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    q: str = Field(default="", max_length=200)
    currency: str = Field(default="EUR", pattern=r"^[A-Z]{3}$")
    days: int = Field(default=90, ge=1, le=3650)
    group_by: Literal["district", "area"] = "district"
    sort: Literal["price_asc", "price_desc", "sqm_asc", "recent"] = "recent"
    page: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=12, ge=1, le=100)

    @model_validator(mode="after")
    def validate_ranges(self) -> "Filters":
        for low, high in ((self.min_price, self.max_price), (self.min_area, self.max_area)):
            if low is not None and high is not None and low > high:
                raise ValueError("minimum must not exceed maximum")
        if self.asset_type and self.asset_type not in ASSET_LABELS:
            raise ValueError("unsupported asset type")
        return self


def number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
        if not parsed.is_finite() or parsed < 0:
            return None
        result = float(parsed)
        return result if isfinite(result) else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def plot_square_meters(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:m²|m2|sq\.?\s*m)\s*", value)
    return number(match.group(1)) if match else None


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def listing_view(data: dict[str, Any], *, listing_id: str, observed_at: datetime) -> dict[str, Any]:
    payload = _mapping(data.get("source_payload"))
    html = _mapping(payload.get("bazaraki_html"))
    details = _mapping(html.get("details"))
    property_details = _mapping(payload.get("property_details"))
    category = _text(payload.get("category")) or ""
    asset_type = _text(data.get("property_type")) or "unknown"
    if category.endswith("Commercial property"):
        asset_type = "commercial"
    elif category.endswith("Residential buildings"):
        asset_type = "residential_building"
    elif asset_type in {"condo", "townhouse"}:
        asset_type = "apartment" if asset_type == "condo" else "house"
    elif asset_type not in ASSET_LABELS:
        asset_type = "other"
    address = _mapping(data.get("address"))
    locality = _text(address.get("locality")) or ""
    region = address.get("region")
    legacy_location = data.get("source_id") == "bazaraki" or "bazaraki_html" in payload
    if (region is not None and region != "") or not legacy_location:
        # Explicit regions take precedence; unknown ones must not be inferred from locality.
        region_text = (_text(region) or "").strip()
        district = district_name(region_text)
        area = canonical_area(locality, district)
        location = " — ".join(part for part in (district, area) if part) or region_text
    else:
        # Legacy Bazaraki addresses embed the district in locality (or HTML location).
        location = locality or _text(html.get("location")) or ""
        pieces = location.split(" — ", 1)
        district = district_name(pieces[0].strip())
        raw_area = pieces[1].strip() if district and len(pieces) > 1 else (location or None)
        area = canonical_area(raw_area, district)
        location = " — ".join(part for part in (district, area) if part) or location
    if "plot_area_sqm" in property_details:
        raw_plot_area = property_details["plot_area_sqm"]
        plot_area = (
            number(raw_plot_area) if isinstance(raw_plot_area, (int, float, Decimal)) else None
        )
    else:
        plot_area = plot_square_meters(details.get("plot area"))
    building_area = number(data.get("living_area"))
    unit = data.get("living_area_unit")
    if unit == "square_feet" and building_area is not None:
        building_area *= 0.09290304
    elif unit != "square_meters":
        building_area = None
    size = plot_area if asset_type == "land" else building_area
    price = number(data.get("price"))
    price_per_sqm = price / size if price is not None and size and size > 0 else None
    view = {
        "id": listing_id,
        "source": data["source_id"],
        "source_listing_id": data["source_listing_id"],
        "title": _text(payload.get("name"))
        or f"{ASSET_LABELS[asset_type]} · {data['source_listing_id']}",
        "url": str(data["canonical_url"]),
        "asset_type": asset_type,
        "status": data.get("status"),
        "source_category": category,
        "district": district,
        "area": area,
        "location": location or "Location unavailable",
        "price": price,
        "currency": data.get("currency"),
        "size_sqm": size if size and size > 0 else None,
        "plot_sqm": plot_area,
        "price_per_sqm": number(price_per_sqm),
        "area_basis": "plot" if asset_type == "land" else "advertised property",
        "bedrooms": data.get("bedrooms"),
        "bathrooms": number(data.get("bathrooms")),
        "bathrooms_as_listed": _text(
            property_details.get("bathrooms_as_listed", details.get("bathrooms"))
        ),
        "condition": _text(property_details.get("condition", details.get("condition"))),
        "observed_at": observed_at.isoformat(),
    }
    view["group_id"] = listing_id
    view["duplicate_count"] = 1
    view["agency_listings"] = [member(view)]
    return view


_REQUEST_FIELDS = ("id", "group_id", "duplicate_count", "agency_listings", "observed_at")


def stored_metrics(view: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in view.items() if key not in _REQUEST_FIELDS}


def view_from_metrics(
    metrics: dict[str, Any], *, listing_id: str, observed_at: datetime
) -> dict[str, Any]:
    view = {
        **metrics,
        "id": listing_id,
        "observed_at": observed_at.isoformat(),
        "group_id": listing_id,
        "duplicate_count": 1,
    }
    view["agency_listings"] = [member(view)]
    return view


def matches(row: dict[str, Any], filters: Filters) -> bool:
    if row["status"] != "for_sale":
        return False
    for key in ("district", "area", "asset_type", "condition", "currency"):
        selected = getattr(filters, key)
        if selected and row[key] != selected:
            return False
    if filters.bedrooms is not None and row["bedrooms"] != filters.bedrooms:
        return False
    for key, low, high in (
        ("price", filters.min_price, filters.max_price),
        ("size_sqm", filters.min_area, filters.max_area),
    ):
        value = row[key]
        if low is not None and (value is None or value < low):
            return False
        if high is not None and (value is None or value > high):
            return False
    ads = row.get("agency_listings") or [member(row)]
    text = " ".join(
        str(part)
        for ad in ads
        for part in (ad.get("title"), ad.get("source"), ad.get("source_listing_id"))
        if part is not None
    ).casefold()
    text += " " + f"{row['location']}".casefold()
    return not filters.q or filters.q.casefold() in text


def midpoint(values: list[float]) -> float | None:
    return float(median(values)) if values else None


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    prices = [r["price"] for r in rows if r["price"] is not None]
    per_sqm = [r["price_per_sqm"] for r in rows if r["price_per_sqm"] is not None]
    comparable = len({r["asset_type"] for r in rows}) <= 1
    raw_count = sum(r.get("duplicate_count", 1) for r in rows)
    return {
        "count": len(rows),
        "raw_listing_count": raw_count,
        "duplicates_removed": raw_count - len(rows),
        "priced_count": len(prices),
        "sqm_count": len(per_sqm),
        "median_price": midpoint(prices),
        "median_price_per_sqm": midpoint(per_sqm) if comparable else None,
        "min_price": min(prices) if prices else None,
        "max_price": max(prices) if prices else None,
        "small_sample": len(prices) < 5,
        "mixed_assets": not comparable,
    }


def grouped(rows: list[dict[str, Any]], field: str) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[row[field] or "Unspecified"].append(row)
    return sorted(
        [{"name": key, **summary(value)} for key, value in groups.items()],
        key=lambda item: (-item["count"], item["name"]),
    )


def trend_points(
    observations: list[dict[str, Any]], filters: Filters, now: datetime
) -> list[dict[str, Any]]:
    cutoff = (now - timedelta(days=filters.days)).date().isoformat()
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in sorted(observations, key=lambda r: r["observed_at"]):
        day = row["observed_at"][:10]
        if day >= cutoff:
            latest[(day, row["id"])] = row
    dates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (day, _), row in latest.items():
        dates[day].append(row)
    points = []
    for day, rows in sorted(dates.items()):
        # One genuine observation per ad per day, then one representative per confirmed property.
        for row in group_rows(rows):
            if matches(row, filters):
                points.append((day, row))
    daily: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for day, row in points:
        daily[day].append(row)
    return [{"date": day, **summary(rows)} for day, rows in sorted(daily.items())]


def dashboard_data(
    rows: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    filters: Filters,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    properties = group_rows(rows)
    selected = [r for r in properties if matches(r, filters)]
    options_rows = [
        r for r in properties if not filters.district or r["district"] == filters.district
    ]
    price_desc = filters.sort == "price_desc"
    if filters.sort in {"price_asc", "price_desc", "sqm_asc"}:
        field = "price_per_sqm" if filters.sort == "sqm_asc" else "price"
        selected.sort(
            key=lambda r: (
                r[field] is None,
                -(r[field] or 0) if price_desc else (r[field] or 0),
                r["id"],
            )
        )
    else:
        selected.sort(key=lambda r: (r["observed_at"], r["id"]), reverse=True)
    start = (filters.page - 1) * filters.page_size
    trends = trend_points(observations, filters, now or datetime.now(UTC))
    return {
        "summary": {
            **summary(selected),
            "area_count": len({r["area"] for r in selected if r["area"]}),
            "last_observed_at": max((r["observed_at"] for r in selected), default=None),
            "history_dates": len(trends),
        },
        "areas": grouped(selected, filters.group_by),
        "assets": grouped(selected, "asset_type"),
        "trends": trends,
        "listings": selected[start : start + filters.page_size],
        "pagination": {
            "page": filters.page,
            "page_size": filters.page_size,
            "total": len(selected),
        },
        "options": {
            "districts": sorted({r["district"] for r in properties if r["district"]}),
            "areas": sorted({r["area"] for r in options_rows if r["area"]}),
            "conditions": sorted({r["condition"] for r in properties if r["condition"]}),
            "currencies": sorted({r["currency"] for r in properties if r["currency"]}),
            "assets": [{"value": k, "label": v} for k, v in ASSET_LABELS.items()],
        },
        "coverage": {
            "total_listings": len(rows),
            "unique_properties": len(properties),
            "duplicates_removed": len(rows) - len(properties),
            "duplication_basis": BASIS,
            "sources": sorted({r["source"] for r in rows}),
            "price_basis": "Asking prices, not completed transactions",
            "geography_basis": "Source-reported locations; not verified municipal boundaries",
            "trend_basis": (
                "Daily medians of observed listings, not a repeat-sales index. "
                "One observation per listing per day; no interpolation."
            ),
        },
    }


def export_csv(rows: list[dict[str, Any]], filters: Filters) -> str:
    columns = [
        "source",
        "source_listing_id",
        "title",
        "asset_type",
        "district",
        "area",
        "price",
        "currency",
        "size_sqm",
        "area_basis",
        "price_per_sqm",
        "bedrooms",
        "bathrooms_as_listed",
        "condition",
        "observed_at",
        "group_id",
        "duplicate_count",
        "agency_listings",
        "url",
    ]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    for row in group_rows(rows):
        if not matches(row, filters):
            continue
        row = {
            **row,
            "agency_listings": "; ".join(
                f"{ad.get('source')}:{ad.get('source_listing_id')}"
                for ad in row.get("agency_listings") or []
            ),
        }
        escaped = {}
        for key in columns:
            value = row.get(key)
            text = "" if value is None else str(value)
            if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(
                ("\t", "\r", "\n")
            ):
                text = "'" + text
            escaped[key] = text
        writer.writerow(escaped)
    return "\ufeff" + output.getvalue()
