import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.db.models import DuplicateDecision, ListingRecord

BASIS = (
    "Only administrator-confirmed matches count once, including multiple agencies on one portal. "
    "Unreviewed ads remain separate. The most recently observed matching group's ad supplies "
    "its asking price and measurements; original ads and observations are retained."
)
MEMBER_FIELDS = (
    "id",
    "source",
    "source_listing_id",
    "title",
    "url",
    "price",
    "currency",
    "observed_at",
)


def member(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row.get(key) for key in MEMBER_FIELDS}


def group_map(decisions: Iterable[DuplicateDecision]) -> dict[str, str]:
    parent: dict[str, str] = {}

    def root(key: str) -> str:
        parent.setdefault(key, key)
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for decision in decisions:
        left, right = str(decision.left_id), str(decision.right_id)
        if decision.decision == "same_property":
            left, right = root(left), root(right)
            parent[max(left, right)] = min(left, right)
        else:
            # Reviewed-but-different ads stay separate while retaining a known group identity.
            parent.setdefault(left, left)
            parent.setdefault(right, right)
    return {key: root(key) for key in parent}


def group_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[row.get("group_id", row["id"])].append(row)
    result = []
    for group_id, ads in groups.items():
        representative = max(ads, key=lambda row: (row["observed_at"], row["id"]))
        members = {
            item["id"]: item for ad in ads for item in ad.get("agency_listings", [member(ad)])
        }
        result.append(
            {
                **{key: value for key, value in representative.items() if key != "_match"},
                "group_id": group_id,
                "duplicate_count": len(members),
                "agency_listings": sorted(members.values(), key=lambda item: item["id"]),
            }
        )
    return result


def _normalize(value: Any) -> str:
    return " ".join(re.findall(r"\w+", value.casefold())) if isinstance(value, str) else ""


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def match_features(data: dict[str, Any]) -> dict[str, Any]:
    payload = _mapping(data.get("source_payload"))
    details = _mapping(_mapping(payload.get("bazaraki_html")).get("details"))
    generic = _mapping(payload.get("property_details"))
    address = _mapping(data.get("address"))
    description = _normalize(payload.get("description") or generic.get("description"))
    raw_images = payload.get("image", [])
    images: set[str] = set()
    if isinstance(raw_images, list):
        for value in raw_images:
            url = value.get("url") if isinstance(value, dict) else value
            if isinstance(url, str):
                try:
                    parts = urlsplit(url)
                except ValueError:
                    continue
                if parts.scheme in {"http", "https"} and parts.netloc and not parts.username:
                    images.add(sha256(url.encode()).hexdigest())
    return {
        "images": images,
        "description": sha256(description.encode()).hexdigest() if len(description) >= 200 else "",
        "reference": _normalize(details.get("reference number")),
        "floor": _normalize(details.get("floor") or generic.get("floor")),
        "street": _normalize(address.get("street_address")),
        "unit": _normalize(address.get("unit")),
    }


def _conflict(left: dict[str, Any], right: dict[str, Any]) -> bool:
    for field in ("asset_type", "currency", "district", "bedrooms"):
        a, b = left.get(field), right.get(field)
        if a is not None and b is not None and a != b:
            return True
    for field in ("floor", "unit"):
        a, b = left.get("_match", {}).get(field), right.get("_match", {}).get(field)
        if a and b and a != b:
            return True
    return False


def candidates(
    rows: list[dict[str, Any]], decisions: list[DuplicateDecision], *, limit: int = 100
) -> dict[str, Any]:
    reviewed = {(str(item.left_id), str(item.right_id)) for item in decisions}
    groups = group_map(decisions)
    blocks: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    found: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: item["id"]):
        size = row.get("size_sqm")
        if (
            not row.get("district")
            or not row.get("area")
            or not size
            or row["asset_type"] not in {"apartment", "house", "land"}
            or (row["asset_type"] != "land" and row.get("bedrooms") is None)
        ):
            continue
        bucket = int(size // 5)
        prefix = (row["district"], _normalize(row["area"]), row["asset_type"], row.get("bedrooms"))
        tolerance = max(1, int(size * 0.02 // 5) + 1)
        for nearby in range(bucket - tolerance, bucket + tolerance + 1):
            for other in blocks.get((*prefix, nearby), []):
                pair = (other["id"], row["id"])
                if pair in reviewed or groups.get(other["id"], other["id"]) == groups.get(
                    row["id"], row["id"]
                ):
                    continue
                if _conflict(other, row) or abs(size - other["size_sqm"]) > max(1, size * 0.02):
                    continue
                a, b = other.get("_match", {}), row.get("_match", {})
                evidence = ["Same locality, property type and near-equal advertised area"]
                strong = False
                shared_images = a.get("images", set()) & b.get("images", set())
                smaller_set = min(len(a.get("images", set())), len(b.get("images", set())))
                if len(shared_images) >= 2 and len(shared_images) * 2 >= max(smaller_set, 1):
                    evidence.append("At least two identical source image URLs")
                    strong = True
                same_description = bool(a.get("description")) and a["description"] == b.get(
                    "description"
                )
                if same_description:
                    # Developers reuse one marketing description across different units.
                    evidence.append(
                        "Identical substantial description (may be shared project copy)"
                    )
                if (
                    a.get("street")
                    and a.get("unit")
                    and (a["street"], a["unit"]) == (b.get("street"), b.get("unit"))
                ):
                    evidence.append("Same explicit street address and unit")
                    strong = True
                same_reference = bool(a.get("reference")) and a["reference"] == b.get("reference")
                if same_reference:
                    evidence.append("Same advertised agency reference (not proof of identity)")
                same_floor = bool(a.get("floor")) and a["floor"] == b.get("floor")
                if same_floor:
                    evidence.append("Same stated floor")
                price, other_price = row.get("price"), other.get("price")
                if not strong:
                    if (
                        not price
                        or not other_price
                        or abs(price - other_price) / max(price, other_price) > 0.1
                    ):
                        continue
                    if sum((same_description, same_reference, same_floor)) < 2:
                        continue
                    if not (same_reference or same_floor):
                        continue
                found.append(
                    {
                        "left": {k: v for k, v in other.items() if k != "_match"},
                        "right": {k: v for k, v in row.items() if k != "_match"},
                        "evidence": evidence,
                        "confidence": "strong" if strong else "possible",
                    }
                )
        blocks[(*prefix, bucket)].append(row)
    found.sort(
        key=lambda item: (
            item["confidence"] != "strong",
            -len(item["evidence"]),
            item["left"]["id"],
            item["right"]["id"],
        )
    )
    by_id = {row["id"]: row for row in rows}
    reviews = [
        {
            "left": {k: v for k, v in by_id[str(item.left_id)].items() if k != "_match"},
            "right": {k: v for k, v in by_id[str(item.right_id)].items() if k != "_match"},
            "decision": item.decision,
            "reviewed_at": item.reviewed_at.isoformat(),
        }
        for item in sorted(decisions, key=lambda item: item.reviewed_at, reverse=True)
        if str(item.left_id) in by_id and str(item.right_id) in by_id
    ]
    return {
        "candidates": found[:limit],
        "candidate_count": len(found),
        "reviews": reviews,
        "basis": BASIS,
    }


async def save_decision(
    sessions: async_sessionmaker[AsyncSession],
    left_id: UUID,
    right_id: UUID,
    decision: Literal["same_property", "different_property", "unreviewed"],
    reviewed_by: UUID,
) -> None:
    if left_id == right_id:
        raise ValueError("Choose two different ads")
    left_id, right_id = sorted((left_id, right_id))
    async with sessions() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('duplicate-review'))"))
        records = (
            await session.scalars(
                select(ListingRecord).where(ListingRecord.id.in_([left_id, right_id]))
            )
        ).all()
        if len(records) != 2:
            raise LookupError("One of these ads no longer exists")
        decisions = list((await session.scalars(select(DuplicateDecision))).all())
        others = [
            item for item in decisions if (item.left_id, item.right_id) != (left_id, right_id)
        ]
        if decision != "unreviewed":
            proposed = DuplicateDecision(left_id=left_id, right_id=right_id, decision=decision)
            mapping = group_map([*others, proposed])
            for item in [*others, proposed]:
                if item.decision == "different_property" and mapping.get(
                    str(item.left_id), str(item.left_id)
                ) == mapping.get(str(item.right_id), str(item.right_id)):
                    raise ValueError(
                        "This conflicts with another review; undo the linking match first"
                    )
            if decision == "same_property":
                if len({(record.property_type, record.currency) for record in records}) > 1:
                    raise ValueError(
                        "Ads with different property types or currencies cannot be grouped"
                    )
            await session.execute(
                insert(DuplicateDecision)
                .values(
                    left_id=left_id,
                    right_id=right_id,
                    decision=decision,
                    reviewed_by=reviewed_by,
                    reviewed_at=datetime.now(UTC),
                )
                .on_conflict_do_update(
                    index_elements=[DuplicateDecision.left_id, DuplicateDecision.right_id],
                    set_={
                        "decision": decision,
                        "reviewed_by": reviewed_by,
                        "reviewed_at": datetime.now(UTC),
                    },
                )
            )
        else:
            await session.execute(
                delete(DuplicateDecision).where(
                    DuplicateDecision.left_id == left_id, DuplicateDecision.right_id == right_id
                )
            )
        await session.commit()
