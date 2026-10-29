from datetime import UTC, datetime
from decimal import Decimal
from types import TracebackType
from typing import cast
from uuid import UUID

import pytest
from sqlalchemy import Select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.parsing import (
    AreaUnit,
    ListingStatus,
    NormalizedListing,
    PropertyType,
    SQLAlchemyListingStore,
)
from real_estate_crawler.web.analytics import listing_view

LISTING_ID = UUID("00000000-0000-0000-0000-000000000010")
FETCH_ID = UUID("00000000-0000-0000-0000-000000000020")
OBSERVED_AT = datetime(2026, 10, 28, 10, 30, tzinfo=UTC)


class RecordingResult:
    def __init__(self, value: UUID | None) -> None:
        self.value = value

    def scalar_one_or_none(self) -> UUID | None:
        return self.value

    def scalar_one(self) -> UUID:
        assert self.value is not None
        return self.value


class RecordingSession:
    def __init__(self, *, stale: bool = False, fail_on: str | None = None) -> None:
        self.statements: list[Insert | Select[tuple[UUID]]] = []
        self.events: list[str] = []
        self.committed = False
        self.exit_error: BaseException | None = None
        self.stale = stale
        self.fail_on = fail_on

    async def execute(self, statement: Insert | Select[tuple[UUID]]) -> RecordingResult:
        self.statements.append(statement)
        table = statement.table.name if isinstance(statement, Insert) else "select"
        self.events.append(table)
        if table == self.fail_on:
            raise SQLAlchemyError("write failed")
        return RecordingResult(None if self.stale and table == "listings" else LISTING_ID)

    async def commit(self) -> None:
        self.events.append("commit")
        self.committed = True


class RecordingSessionContext:
    def __init__(self, session: RecordingSession) -> None:
        self._session = session

    async def __aenter__(self) -> RecordingSession:
        return self._session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._session.exit_error = exc
        self._session.events.append("close")


class RecordingSessions:
    def __init__(self, *, stale: bool = False, fail_on: str | None = None) -> None:
        self.session = RecordingSession(stale=stale, fail_on=fail_on)

    def __call__(self) -> RecordingSessionContext:
        return RecordingSessionContext(self.session)


def make_listing() -> NormalizedListing:
    return NormalizedListing(
        source_id="example",
        source_listing_id="listing-123",
        canonical_url="https://example.com/properties/listing-123",
        property_type=PropertyType.APARTMENT,
        status=ListingStatus.FOR_SALE,
        price=Decimal("450000.50"),
        currency="USD",
        bedrooms=3,
        bathrooms=Decimal("2.5"),
        living_area=Decimal("1250.75"),
        living_area_unit=AreaUnit.SQUARE_FEET,
        address={
            "street_address": "123 Main Street",
            "unit": "4B",
            "locality": "Example City",
            "region": "CA",
            "postal_code": "90210",
            "country": "US",
        },
        latitude=Decimal("34.052235"),
        longitude=Decimal("-118.243683"),
        source_updated_at=datetime(2026, 10, 23, 12, 0, tzinfo=UTC),
        source_payload={
            "category": "Real Estate for sale > Apartments",
            "name": "Apartment for sale",
            "bazaraki_html": {
                "details": {"property area": "1250.75 ft²", "bedrooms": "5+"},
                "location": "Example City",
            },
            "description": "Contact the owner for more details",
            "seller": {"name": "Private seller", "telephone": "+1-555-0100"},
            "features": ["balcony", "parking"],
            "raw_price": Decimal("450000.50"),
            "retrieved_at": datetime(2026, 10, 23, 11, 59, tzinfo=UTC),
        },
    )


async def capture_statement(listing: NormalizedListing) -> tuple[Insert, RecordingSessions]:
    sessions = RecordingSessions()
    store = SQLAlchemyListingStore(cast(async_sessionmaker[AsyncSession], sessions))

    await store.save(listing, fetch_id=FETCH_ID, observed_at=OBSERVED_AT)

    assert sessions.session.committed
    statement = sessions.session.statements[0]
    assert isinstance(statement, Insert)
    return statement, sessions


async def test_listing_store_persists_every_normalized_value() -> None:
    listing = make_listing()
    statement, _ = await capture_statement(listing)

    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
    params = compiled.params
    metrics = params["metrics"]

    assert params == {
        "id": None,
        "source_id": "example",
        "source_listing_id": "listing-123",
        "canonical_url": "https://example.com/properties/listing-123",
        "property_type": "apartment",
        "status": "for_sale",
        "price": Decimal("450000.50"),
        "currency": "USD",
        "bedrooms": 3,
        "bathrooms": Decimal("2.5"),
        "living_area": Decimal("1250.75"),
        "living_area_unit": "square_feet",
        "address": listing.address.model_dump(mode="json") if listing.address else None,
        "latitude": Decimal("34.052235"),
        "longitude": Decimal("-118.243683"),
        "source_updated_at": datetime(2026, 10, 23, 12, 0, tzinfo=UTC),
        "source_payload": listing.model_dump(mode="json")["source_payload"],
        "metrics": metrics,
        "first_seen_at": OBSERVED_AT,
        "last_seen_at": OBSERVED_AT,
    }
    assert metrics["area"] == "Example City"
    assert metrics["asset_type"] == "apartment"
    assert metrics["size_sqm"] == pytest.approx(1250.75 * 0.09290304)
    assert metrics["price_per_sqm"] == pytest.approx(450000.5 / metrics["size_sqm"])
    assert not {"id", "group_id", "duplicate_count", "agency_listings", "observed_at"} & set(
        metrics
    )


async def test_listing_store_upsert_updates_only_mutable_fields() -> None:
    statement, _ = await capture_statement(make_listing())

    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
    sql = " ".join(str(compiled).split())
    insert_sql, update_sql = sql.split(" DO UPDATE SET ", maxsplit=1)

    assert insert_sql.endswith("ON CONFLICT (source_id, source_listing_id)")
    assert "first_seen_at" in insert_sql
    assert "last_seen_at" in insert_sql
    for field in (
        "canonical_url",
        "property_type",
        "status",
        "price",
        "currency",
        "bedrooms",
        "bathrooms",
        "living_area",
        "living_area_unit",
        "address",
        "latitude",
        "longitude",
        "source_updated_at",
        "source_payload",
        "metrics",
    ):
        assert f"{field} = excluded.{field}" in update_sql
    for immutable_field in ("id", "first_seen_at", "source_id", "source_listing_id"):
        assert f"{immutable_field} =" not in update_sql
    assert "last_seen_at = excluded.last_seen_at" in update_sql
    assert "WHERE excluded.last_seen_at >= listings.last_seen_at" in update_sql
    assert update_sql.endswith("RETURNING listings.id")
    assert "now()" not in sql


async def test_observation_snapshot_preserves_normalized_values_and_allowlisted_payload() -> None:
    listing = make_listing()
    original = listing.model_dump(mode="json")
    _, sessions = await capture_statement(listing)

    listing_statement = sessions.session.statements[0]
    listing_metrics = listing_statement.compile(
        dialect=postgresql.dialect()  # type: ignore[no-untyped-call]
    ).params["metrics"]
    observation = sessions.session.statements[1]
    compiled = observation.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
    snapshot = compiled.params["snapshot"]
    assert snapshot == {
        **original,
        "source_payload": {
            "category": "Real Estate for sale > Apartments",
            "name": "Apartment for sale",
            "bazaraki_html": {
                "details": {"property area": "1250.75 ft²", "bedrooms": "5+"},
                "location": "Example City",
            },
        },
    }
    assert snapshot["price"] == "450000.50"
    assert snapshot["bathrooms"] == "2.5"
    assert snapshot["source_updated_at"] == "2026-10-23T12:00:00Z"
    for key in ("description", "seller", "features", "raw_price", "retrieved_at"):
        assert key not in snapshot["source_payload"]
    assert listing.model_dump(mode="json") == original
    assert compiled.params == {
        "id": None,
        "listing_id": LISTING_ID,
        "fetch_record_id": FETCH_ID,
        "observed_at": OBSERVED_AT,
        "snapshot": snapshot,
        "metrics": listing_metrics,
    }


@pytest.mark.parametrize("asset_type", [PropertyType.APARTMENT, PropertyType.LAND])
async def test_generic_snapshot_retains_details_for_historical_analytics(
    asset_type: PropertyType,
) -> None:
    payload = {
        "name": "Agency listing",
        "category": "Property for sale",
        "property_details": {
            "plot_area_sqm": 2000.5,
            "condition": "New build",
            "bathrooms_as_listed": "2+",
        },
    }
    listing = NormalizedListing(
        source_id="agency",
        source_listing_id="one",
        canonical_url="https://agency.example/listings/one",
        property_type=asset_type,
        status=ListingStatus.FOR_SALE,
        price=Decimal("200000"),
        currency="EUR",
        living_area=Decimal("100"),
        living_area_unit=AreaUnit.SQUARE_METERS,
        address={"region": "Limassol", "locality": "Ekali"},
        source_payload={**payload, "raw_scraped": {"html": "unused"}, "seller": "omitted"},
    )
    original = listing.model_dump(mode="json")
    _, sessions = await capture_statement(listing)
    compiled = sessions.session.statements[1].compile(
        dialect=postgresql.dialect()  # type: ignore[no-untyped-call]
    )
    snapshot = compiled.params["snapshot"]
    assert snapshot["source_payload"] == payload
    assert snapshot["address"] == original["address"]
    assert listing.model_dump(mode="json") == original
    historical = listing_view(snapshot, listing_id=str(LISTING_ID), observed_at=OBSERVED_AT)
    assert historical == listing_view(original, listing_id=str(LISTING_ID), observed_at=OBSERVED_AT)
    assert historical["district"] == "Limassol"
    assert historical["area"] == "Ekali"
    assert historical["condition"] == "New build"
    assert historical["bathrooms_as_listed"] == "2+"
    assert historical["plot_sqm"] == 2000.5
    assert historical["size_sqm"] == (2000.5 if asset_type == PropertyType.LAND else 100)


@pytest.mark.parametrize("source_payload", [{}, {"description": "omitted", "seller": "omitted"}])
async def test_snapshot_handles_missing_allowlisted_payload(source_payload: dict[str, str]) -> None:
    listing = make_listing().model_copy(update={"source_payload": source_payload})
    _, sessions = await capture_statement(listing)

    compiled = sessions.session.statements[1].compile(
        dialect=postgresql.dialect()  # type: ignore[no-untyped-call]
    )
    assert compiled.params["snapshot"]["source_payload"] == {}


async def test_observation_does_not_infer_geography_or_exact_room_counts() -> None:
    listing = make_listing().model_copy(
        update={"address": None, "latitude": None, "longitude": None, "bedrooms": None}
    )
    _, sessions = await capture_statement(listing)

    compiled = sessions.session.statements[1].compile(
        dialect=postgresql.dialect()  # type: ignore[no-untyped-call]
    )
    snapshot = compiled.params["snapshot"]
    assert snapshot["address"] is None
    assert snapshot["latitude"] is None
    assert snapshot["longitude"] is None
    assert snapshot["bedrooms"] is None
    assert snapshot["source_payload"]["bazaraki_html"]["details"]["bedrooms"] == "5+"
    assert snapshot["source_payload"]["bazaraki_html"]["location"] == "Example City"


async def test_current_listing_and_observation_commit_together() -> None:
    _, sessions = await capture_statement(make_listing())

    assert sessions.session.events == ["listings", "listing_observations", "commit", "close"]
    assert sessions.session.exit_error is None


@pytest.mark.parametrize("fail_on", ["listings", "listing_observations"])
async def test_failed_write_closes_transaction_without_committing(fail_on: str) -> None:
    sessions = RecordingSessions(fail_on=fail_on)
    store = SQLAlchemyListingStore(cast(async_sessionmaker[AsyncSession], sessions))

    with pytest.raises(SQLAlchemyError, match="write failed") as error:
        await store.save(make_listing(), fetch_id=FETCH_ID, observed_at=OBSERVED_AT)

    assert not sessions.session.committed
    assert "commit" not in sessions.session.events
    assert sessions.session.events[-1] == "close"
    assert sessions.session.exit_error is error.value


async def test_replayed_fetch_uses_idempotent_observation_insert() -> None:
    sessions = RecordingSessions()
    store = SQLAlchemyListingStore(cast(async_sessionmaker[AsyncSession], sessions))
    listing = make_listing()

    await store.save(listing, fetch_id=FETCH_ID, observed_at=OBSERVED_AT)
    await store.save(listing, fetch_id=FETCH_ID, observed_at=OBSERVED_AT)

    first = sessions.session.statements[1].compile(
        dialect=postgresql.dialect()  # type: ignore[no-untyped-call]
    )
    replay = sessions.session.statements[3].compile(
        dialect=postgresql.dialect()  # type: ignore[no-untyped-call]
    )
    assert first.params == replay.params
    for compiled in (first, replay):
        sql = " ".join(str(compiled).split())
        assert "ON CONFLICT (fetch_record_id) DO NOTHING" in sql
        assert "DO UPDATE" not in sql


async def test_stale_observation_uses_existing_id_when_current_update_is_skipped() -> None:
    sessions = RecordingSessions(stale=True)
    store = SQLAlchemyListingStore(cast(async_sessionmaker[AsyncSession], sessions))
    observed_at = datetime(2026, 10, 20, 8, 15, tzinfo=UTC)

    await store.save(make_listing(), fetch_id=FETCH_ID, observed_at=observed_at)

    assert sessions.session.events == [
        "listings",
        "select",
        "listing_observations",
        "commit",
        "close",
    ]
    upsert, lookup, observation = [
        statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
        for statement in sessions.session.statements
    ]
    assert upsert.params["last_seen_at"] == observed_at
    assert "WHERE excluded.last_seen_at >= listings.last_seen_at" in str(upsert)
    assert "SELECT listings.id" in str(lookup)
    assert "listings.source_id =" in str(lookup)
    assert "listings.source_listing_id =" in str(lookup)
    assert lookup.params == {"source_id_1": "example", "source_listing_id_1": "listing-123"}
    assert observation.params["listing_id"] == LISTING_ID
    assert observation.params["fetch_record_id"] == FETCH_ID
    assert observation.params["observed_at"] == observed_at
