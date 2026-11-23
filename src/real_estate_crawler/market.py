import csv
import io
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import isfinite
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from real_estate_crawler.crawling.freshness import inactive_listing
from real_estate_crawler.db import create_engine, create_session_factory
from real_estate_crawler.db.models import DuplicateDecision, ListingRecord
from real_estate_crawler.geography import DISTRICTS, MarketGeography, normalized
from real_estate_crawler.parsing.models import NormalizedListing
from real_estate_crawler.settings import Settings
from real_estate_crawler.web.analytics import listing_view
from real_estate_crawler.web.duplicates import BASIS, group_map, group_rows

GroupBy = Literal["district", "city", "area", "neighbourhood"]


class MarketFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    group_by: GroupBy = "area"
    district: str | None = None
    asset_type: Literal["apartment", "house", "land"] | None = None
    status: Literal["for_sale"] = "for_sale"
    currency: str = Field(default="EUR", pattern=r"^[A-Z]{3}$")
    max_age_days: int = Field(default=30, ge=1, le=3650)
    min_samples: int = Field(default=10, ge=5, le=10000)

    @model_validator(mode="after")
    def valid_district(self) -> "MarketFilters":
        if self.district is not None and self.district not in DISTRICTS:
            raise ValueError("district must be a known Cyprus district")
        return self


def _positive(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    number = float(value)
    return number if isfinite(number) and number > 0 else None


def _distribution(
    values: list[float], min_samples: int, *, unresolved: bool = False
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "sample_count": len(values),
        "median": None,
        "p25": None,
        "p75": None,
        "iqr_outlier_count": None,
        "suppressed_reason": None,
    }
    if unresolved:
        result["suppressed_reason"] = "unresolved_geography"
        return result
    if len(values) < min_samples:
        result["suppressed_reason"] = "insufficient_samples"
        return result
    ordered = sorted(values)

    def percentile(fraction: float) -> float:
        index = (len(ordered) - 1) * fraction
        left = int(index)
        right = min(left + 1, len(ordered) - 1)
        return ordered[left] * (1 - (index - left)) + ordered[right] * (index - left)

    q1, q3 = percentile(0.25), percentile(0.75)
    iqr = q3 - q1
    result.update(
        median=percentile(0.5),
        p25=q1,
        p75=q3,
        iqr_outlier_count=sum(value < q1 - 1.5 * iqr or value > q3 + 1.5 * iqr for value in values),
    )
    return result


def _location(
    row: dict[str, Any], group_by: GroupBy, geography: MarketGeography | None
) -> dict[str, Any]:
    district = row["district"]
    location: dict[str, Any] = {
        "district": district,
        "place_id": None,
        "name": "Unresolved",
        "geography_basis": "unresolved",
        "source_references": [],
    }
    if district is None:
        return location
    if group_by == "district":
        return {
            **location,
            "place_id": "cy:district:" + normalized(district),
            "name": district,
            "geography_basis": "source_reported_district",
        }
    raw_locality = row.get("source_locality")
    if geography is not None:
        resolved = geography.resolve(
            district=district, locality=raw_locality, source_id=row["source"]
        )
        place = resolved.get(group_by)
        if place is not None:
            reference = geography.assignment_reference(
                district=district, locality=raw_locality, source_id=row["source"]
            )
            return {
                **location,
                "place_id": place.id,
                "name": place.name,
                "geography_basis": "reviewed_source_label",
                "source_references": sorted(
                    {p.source_reference for p in resolved.values()}
                    | ({reference} if reference else set())
                ),
            }
    if group_by == "area" and row["area"] and raw_locality:
        label = raw_locality
        digest = sha256(f"{district}\0{normalized(label)}".encode()).hexdigest()[:20]
        return {
            **location,
            "place_id": "cy:source-locality:" + digest,
            "name": label,
            "geography_basis": "source_reported_locality",
        }
    return location


def _matches(row: dict[str, Any], filters: MarketFilters) -> bool:
    return (
        row["status"] == filters.status
        and row["asset_type"] in {"apartment", "house", "land"}
        and (filters.asset_type is None or row["asset_type"] == filters.asset_type)
        and (filters.district is None or row["district"] == filters.district)
        and row["currency"] == filters.currency
    )


def market_report(
    rows: list[dict[str, Any]],
    filters: MarketFilters,
    *,
    geography: MarketGeography | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=filters.max_age_days)
    matching = [row for row in rows if _matches(row, filters)]
    stale = sum(datetime.fromisoformat(row["observed_at"]) < cutoff for row in matching)
    future = sum(datetime.fromisoformat(row["observed_at"]) > now for row in matching)
    fresh_rows = [
        row for row in rows if cutoff <= datetime.fromisoformat(row["observed_at"]) <= now
    ]
    groups = [row for row in group_rows(fresh_rows) if _matches(row, filters)]
    selected_ids = {row["group_id"] for row in groups}
    fresh = [row for row in fresh_rows if row.get("group_id", row["id"]) in selected_ids]
    cells: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    locations: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in groups:
        location = _location(row, filters.group_by, geography)
        key = (
            location["district"],
            location["place_id"],
            row["asset_type"],
            row["currency"],
            row["bedrooms"] if row["asset_type"] != "land" else None,
            row["condition"],
            row["area_basis"],
        )
        cells[key].append(row)
        previous = locations.get(key, location)
        locations[key] = {
            **location,
            "source_references": sorted(
                set(previous["source_references"]) | set(location["source_references"])
            ),
        }
    statistics = []
    for key, members in cells.items():
        location = locations[key]
        prices = [price for row in members if (price := _positive(row["price"])) is not None]
        sizes = [size for row in members if (size := _positive(row["size_sqm"])) is not None]
        per_sqm = [
            ratio
            for row in members
            if (price := _positive(row["price"])) is not None
            and (size := _positive(row["size_sqm"])) is not None
            and (ratio := _positive(price / size)) is not None
        ]
        sources = Counter(ad["source"] for row in members for ad in row["agency_listings"])
        unresolved = location["place_id"] is None
        statistics.append(
            {
                **location,
                "asset_type": key[2],
                "currency": key[3],
                "bedrooms": key[4],
                "condition": key[5],
                "area_basis": key[6],
                "status": filters.status,
                "property_group_count": len(members),
                "ad_count": sum(sources.values()),
                "source_ad_counts": dict(sorted(sources.items())),
                "missing_price_count": len(members) - len(prices),
                "missing_size_count": len(members) - len(sizes),
                "oldest_detail_observed_at": min(row["observed_at"] for row in members),
                "newest_detail_observed_at": max(row["observed_at"] for row in members),
                "asking_price": _distribution(prices, filters.min_samples, unresolved=unresolved),
                "asking_price_per_sqm": _distribution(
                    per_sqm, filters.min_samples, unresolved=unresolved
                ),
                "advertised_size_sqm": _distribution(
                    sizes, filters.min_samples, unresolved=unresolved
                ),
            }
        )
    statistics.sort(
        key=lambda cell: (
            cell["district"] or "",
            cell["name"],
            cell["asset_type"],
            -1 if cell["bedrooms"] is None else cell["bedrooms"],
            cell["condition"] or "",
            cell["place_id"] or "",
        )
    )
    review_counts: Counter[tuple[str, str | None, str | None]] = Counter()
    for row in fresh:
        resolved = (
            geography.resolve(
                district=row["district"],
                locality=row.get("source_locality"),
                source_id=row["source"],
            )
            if geography is not None
            else {}
        )
        missing_level = (
            not resolved if filters.group_by == "district" else filters.group_by not in resolved
        )
        if missing_level:
            review_counts[(row["source"], row["district"], row.get("source_locality"))] += 1
    sources = Counter(row["source"] for row in fresh)
    return {
        "report_version": 1,
        "as_of": now.isoformat(),
        "freshness_cutoff": cutoff.isoformat(),
        "filters": filters.model_dump(),
        "geography_registry": (
            {
                "version": geography.version,
                "reviewed_by": geography.reviewed_by,
                "reviewed_at": geography.reviewed_at.isoformat(),
                "sha256": sha256(geography.model_dump_json().encode()).hexdigest(),
            }
            if geography is not None
            else None
        ),
        "basis": {
            "price": "Advertised asking prices, not verified completed transactions",
            "population": (
                "Stored active ads with a successful detail observation within the freshness window"
            ),
            "duplicates": BASIS,
            "filter_order": (
                "Fresh ads are grouped first; the latest observed group representative "
                "then determines district, asset and currency filters. Source counts include "
                "all fresh ads in each selected confirmed group."
            ),
            "geography": (
                "Reviewed market-place labels where provided; otherwise raw source localities. "
                "Not verified municipal boundaries or exact property positions."
            ),
            "sampling": (
                "Sample counts and source mix do not establish whole-market coverage "
                "or representativeness"
            ),
            "segmentation": (
                "Separate asset type, currency, bedrooms, advertised condition and area basis; "
                "no mixed-asset price median"
            ),
            "outliers": "1.5 IQR flag only; observations are not automatically trimmed",
            "history": (
                "Current observed stock, not a price-change or repeat-sales index; "
                "no synthetic history"
            ),
            "exclusions": (
                "Rental ads and reported sold statuses are excluded; "
                "no verified transaction-price dataset is included"
            ),
            "comparability": (
                "Land zoning/use and building measurement definitions are not fully standardized; "
                "these are advertised-segment summaries, not valuations"
            ),
            "source_counts": (
                "Counts are ads, not disjoint properties; multiple sources may advertise "
                "the same reviewed property"
            ),
        },
        "coverage": {
            "input_active_ad_count": len(rows),
            "raw_filter_matching_ad_count": len(matching),
            "fresh_ad_count": len(fresh),
            "raw_filter_stale_ad_count": stale,
            "raw_filter_future_observation_ad_count": future,
            "property_group_count": len(groups),
            "confirmed_duplicate_ads_removed": len(fresh) - len(groups),
            "multi_ad_group_count": sum(row["duplicate_count"] > 1 for row in groups),
            "singleton_group_count": sum(row["duplicate_count"] == 1 for row in groups),
            "unresolved_geography_group_count": sum(
                cell["property_group_count"] for cell in statistics if cell["place_id"] is None
            ),
            "source_ad_counts": dict(sorted(sources.items())),
        },
        "statistics": statistics,
        "location_review_queue": [
            {"source": source, "district": district, "source_locality": locality, "ad_count": count}
            for (source, district, locality), count in sorted(
                review_counts.items(), key=lambda item: (-item[1], str(item[0]))
            )
        ],
    }


def market_listing_view(
    data: dict[str, Any], *, listing_id: str, observed_at: datetime
) -> dict[str, Any]:
    row = listing_view(data, listing_id=listing_id, observed_at=observed_at)
    address = data.get("address") or {}
    payload = data.get("source_payload") or {}
    html = payload.get("bazaraki_html")
    html = html if isinstance(html, dict) else {}
    locality = address.get("locality") or html.get("location")
    row["source_locality"] = locality if isinstance(locality, str) else None
    return row


async def load_market_rows(session: AsyncSession) -> list[dict[str, Any]]:
    decisions = (await session.scalars(select(DuplicateDecision))).all()
    mapping = group_map(decisions)
    records = await session.stream_scalars(
        select(ListingRecord)
        .where(ListingRecord.status == "for_sale", ~inactive_listing())
        .execution_options(yield_per=500)
    )
    rows = []
    async for record in records:
        data = {key: getattr(record, key) for key in NormalizedListing.model_fields}
        row = market_listing_view(data, listing_id=str(record.id), observed_at=record.last_seen_at)
        row["group_id"] = mapping.get(row["id"], row["id"])
        rows.append(row)
    return rows


async def report_from_database(
    settings: Settings, filters: MarketFilters, *, geography: MarketGeography | None = None
) -> dict[str, Any]:
    engine = create_engine(settings).execution_options(
        isolation_level="REPEATABLE READ", postgresql_readonly=True
    )
    try:
        async with create_session_factory(engine)() as session, session.begin():
            now = cast(datetime, await session.scalar(select(func.now())))
            rows = await load_market_rows(session)
            return market_report(rows, filters, geography=geography, now=now)
    finally:
        await engine.dispose()


def market_csv(report: dict[str, Any]) -> str:
    columns = [
        "as_of",
        "freshness_cutoff",
        "group_by",
        "min_samples",
        "registry_version",
        "district",
        "place_id",
        "name",
        "geography_basis",
        "source_references",
        "asset_type",
        "status",
        "currency",
        "bedrooms",
        "condition",
        "area_basis",
        "property_group_count",
        "ad_count",
        "source_ad_counts",
        "missing_price_count",
        "missing_size_count",
        "oldest_detail_observed_at",
        "newest_detail_observed_at",
    ]
    metrics = ("asking_price", "asking_price_per_sqm", "advertised_size_sqm")
    fields = ("sample_count", "median", "p25", "p75", "iqr_outlier_count", "suppressed_reason")
    columns += [f"{metric}_{field}" for metric in metrics for field in fields]
    columns += [
        "price_basis",
        "population_basis",
        "duplication_basis",
        "sampling_basis",
        "geography_note",
        "outlier_note",
        "exclusions_basis",
        "comparability_note",
    ]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    for cell in report["statistics"]:
        values = {
            **{key: value for key, value in cell.items() if key in columns},
            "as_of": report["as_of"],
            "freshness_cutoff": report["freshness_cutoff"],
            "group_by": report["filters"]["group_by"],
            "min_samples": report["filters"]["min_samples"],
            "registry_version": (report["geography_registry"] or {}).get("version"),
            "price_basis": report["basis"]["price"],
            "population_basis": report["basis"]["population"],
            "duplication_basis": report["basis"]["duplicates"],
            "sampling_basis": report["basis"]["sampling"],
            "geography_note": report["basis"]["geography"],
            "outlier_note": report["basis"]["outliers"],
            "exclusions_basis": report["basis"]["exclusions"],
            "comparability_note": report["basis"]["comparability"],
            **{f"{metric}_{field}": cell[metric][field] for metric in metrics for field in fields},
        }
        escaped = {}
        for key in columns:
            value = values.get(key)
            text = (
                json.dumps(value, ensure_ascii=False, sort_keys=True)
                if isinstance(value, (dict, list))
                else ""
                if value is None
                else str(value)
            )
            if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(
                ("\t", "\r", "\n")
            ):
                text = "'" + text
            escaped[key] = text
        writer.writerow(escaped)
    return "\ufeff" + output.getvalue()
