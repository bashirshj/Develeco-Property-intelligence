import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from real_estate_crawler.db import CrawlJob, FetchRecord, Source, create_engine
from real_estate_crawler.db.models import ListingObservation, ListingRecord
from real_estate_crawler.parsing import NormalizedListing, SQLAlchemyListingStore
from real_estate_crawler.settings import Settings

pytestmark = pytest.mark.skipif(
    os.environ.get("CRAWLER_RUN_DB_TESTS") != "1", reason="requires migrated local PostgreSQL"
)


async def test_real_history_is_atomic_idempotent_and_preserves_newest_listing() -> None:
    engine = create_engine(Settings())
    source_id = "integration-" + uuid4().hex
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                sessions = async_sessionmaker(
                    connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                )
                job_id = uuid4()
                fetch_ids = [uuid4(), uuid4(), uuid4()]
                now = datetime.now(UTC)
                times = [now, now + timedelta(minutes=1), now - timedelta(minutes=1)]
                async with sessions() as session:
                    session.add(Source(id=source_id, enabled=True, configuration={}))
                    await session.flush()
                    session.add(CrawlJob(id=job_id, source_id=source_id, status="completed"))
                    await session.flush()
                    for fetch_id, observed_at in zip(fetch_ids, times, strict=True):
                        session.add(
                            FetchRecord(
                                id=fetch_id,
                                source_id=source_id,
                                job_id=job_id,
                                work_item_id=uuid4().hex,
                                requested_url="https://example.com/1",
                                final_url="https://example.com/1",
                                attempt=1,
                                fetched_at=observed_at,
                                duration_ms=1,
                                redirect_chain=[],
                                status_code=200,
                            )
                        )
                    await session.commit()
                property_details = {
                    "plot_area_sqm": 2000.5,
                    "condition": "New build",
                    "bathrooms_as_listed": "2+",
                }
                listing = NormalizedListing(
                    source_id=source_id,
                    source_listing_id="1",
                    canonical_url="https://example.com/1",
                    property_type="apartment",
                    status="for_sale",
                    price=Decimal("200000.50"),
                    currency="EUR",
                    address={"region": "Limassol", "locality": "Ekali"},
                    source_payload={
                        "name": "Test",
                        "property_details": property_details,
                        "seller": {"name": "omit"},
                        "raw_scraped": {"html": "unused"},
                    },
                )
                store = SQLAlchemyListingStore(sessions)
                await store.save(listing, fetch_id=fetch_ids[0], observed_at=times[0])
                async with sessions() as session:
                    first = (
                        await session.scalars(
                            select(ListingRecord).where(ListingRecord.source_id == source_id)
                        )
                    ).one()
                    identity = first.id
                    first_seen = first.first_seen_at
                newer = listing.model_copy(update={"price": Decimal("250000.25")})
                await store.save(newer, fetch_id=fetch_ids[1], observed_at=times[1])
                await store.save(newer, fetch_id=fetch_ids[1], observed_at=times[1])
                await store.save(listing, fetch_id=fetch_ids[2], observed_at=times[2])
                async with sessions() as session:
                    current = await session.get(ListingRecord, identity)
                    assert current is not None
                    assert current.price == Decimal("250000.25")
                    assert current.first_seen_at == first_seen
                    assert current.last_seen_at == times[1]
                    observations = (
                        await session.scalars(
                            select(ListingObservation).where(
                                ListingObservation.listing_id == identity
                            )
                        )
                    ).all()
                    assert len(observations) == 3
                    assert {row.observed_at for row in observations} == set(times)
                    assert all(
                        row.snapshot["source_payload"]
                        == {"name": "Test", "property_details": property_details}
                        for row in observations
                    )
                    assert all(
                        row.snapshot["address"] == listing.model_dump(mode="json")["address"]
                        for row in observations
                    )
                with pytest.raises(IntegrityError):
                    await store.save(
                        listing.model_copy(update={"source_listing_id": "missing-fetch"}),
                        fetch_id=uuid4(),
                        observed_at=now,
                    )
                async with sessions() as session:
                    count = await session.scalar(
                        select(func.count())
                        .select_from(ListingRecord)
                        .where(ListingRecord.source_id == source_id)
                    )
                    assert count == 1
            finally:
                await transaction.rollback()
        async with engine.connect() as connection:
            assert await connection.scalar(select(Source.id).where(Source.id == source_id)) is None
    finally:
        await engine.dispose()
