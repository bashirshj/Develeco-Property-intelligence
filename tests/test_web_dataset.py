from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from real_estate_crawler.parsing.models import ListingStatus, NormalizedListing, PropertyType
from real_estate_crawler.web.analytics import listing_view, stored_metrics
from real_estate_crawler.web.app import dataset

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
LATER = datetime(2026, 10, 29, 13, tzinfo=UTC)
LEFT = UUID("00000000-0000-0000-0000-000000000001")
RIGHT = UUID("00000000-0000-0000-0000-000000000002")


def _listing(identifier: str) -> NormalizedListing:
    return NormalizedListing(
        source_id="example",
        source_listing_id=identifier,
        canonical_url=f"https://example.com/properties/{identifier}",
        property_type=PropertyType.APARTMENT,
        status=ListingStatus.FOR_SALE,
        price="200000",
        currency="EUR",
        living_area="100",
        living_area_unit="square_meters",
        address={"region": "Limassol", "locality": "Germasogeia"},
        source_payload={"name": f"Flat {identifier}", "category": "Apartments"},
    )


def _metrics(listing: NormalizedListing) -> dict[str, Any]:
    return stored_metrics(
        listing_view(listing.model_dump(mode="json"), listing_id="", observed_at=NOW)
    )


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    def __init__(self, *, executed: list[list[Any]], scanned: list[list[Any]]) -> None:
        self._executed = executed
        self._scanned = scanned

    async def execute(self, statement: Any) -> _Result:
        return _Result(self._executed.pop(0))

    async def scalars(self, statement: Any) -> _Result:
        return _Result(self._scanned.pop(0))

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        return None


def _request(session: _Session) -> SimpleNamespace:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(sessions=lambda: session)))


async def test_dataset_uses_stored_metrics_without_rebuilding_views() -> None:
    listing = _listing("indexed")
    session = _Session(
        executed=[
            [(LEFT, _metrics(listing), NOW)],
            [(LEFT, _metrics(listing), LATER)],
        ],
        scanned=[[], [], []],
    )

    current, historical = await dataset(_request(session))

    assert [view["id"] for view in current] == [str(LEFT)]
    assert current[0]["title"] == "Flat indexed"
    assert current[0]["observed_at"] == LATER.isoformat()
    assert [view["id"] for view in historical] == [str(LEFT)]
    assert historical[0]["observed_at"] == LATER.isoformat()
    assert {view["area"] for view in current + historical} == {"Germasogeia"}
    assert session._executed == [] and session._scanned == []


async def test_dataset_falls_back_to_rows_without_metrics() -> None:
    listing = _listing("unindexed")
    record = SimpleNamespace(id=RIGHT, last_seen_at=NOW, **listing.model_dump(mode="json"))
    observation = SimpleNamespace(
        listing_id=RIGHT,
        observed_at=LATER,
        snapshot=listing.model_dump(mode="json"),
    )
    session = _Session(
        executed=[[], []],
        scanned=[[record], [observation], []],
    )

    current, historical = await dataset(_request(session))

    assert [view["id"] for view in current] == [str(RIGHT)]
    assert current[0]["title"] == "Flat unindexed"
    assert current[0]["observed_at"] == LATER.isoformat()
    assert [view["id"] for view in historical] == [str(RIGHT)]
    assert session._executed == [] and session._scanned == []
