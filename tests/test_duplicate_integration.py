import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from real_estate_crawler.db import CrawlJob, FetchRecord, Source, create_engine
from real_estate_crawler.db.models import (
    DuplicateDecision,
    ListingRecord,
    ParseObservation,
)
from real_estate_crawler.db.users import DashboardUser
from real_estate_crawler.fetching import FetchMetadata
from real_estate_crawler.parsing.models import NormalizedListing, ParseIssue, ParseResult
from real_estate_crawler.parsing.quality import SQLAlchemyParseQualityStore
from real_estate_crawler.settings import Settings
from real_estate_crawler.web.duplicates import group_map, save_decision

pytestmark = pytest.mark.skipif(
    os.environ.get("CRAWLER_RUN_DB_TESTS") != "1", reason="requires migrated local PostgreSQL"
)


def listing(source_id: str, identifier: str, **updates: object) -> NormalizedListing:
    return NormalizedListing(
        source_id=source_id,
        source_listing_id=identifier,
        canonical_url=f"https://example.com/{identifier}",
        property_type="land",
        status="for_sale",
        price=Decimal("100000"),
        currency="EUR",
        address={"region": "Paphos", "locality": "Tala"},
        source_payload={
            "name": f"Listing {identifier}",
            "property_details": {"plot_area_sqm": 500},
        },
        **updates,
    )


async def test_duplicate_reviews_are_ordered_transitive_conflict_checked_and_undoable() -> None:
    engine = create_engine(Settings())
    source_id = "reviews-" + uuid4().hex
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                sessions = async_sessionmaker(
                    connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                )
                job_id, reviewer = uuid4(), uuid4()
                ids = [uuid4() for _ in range(4)]
                async with sessions() as session:
                    session.add(Source(id=source_id, enabled=True, configuration={}))
                    session.add(CrawlJob(id=job_id, source_id=source_id, status="completed"))
                    session.add(
                        DashboardUser(
                            id=reviewer,
                            email=f"reviewer-{uuid4().hex}@example.com",
                            name="Reviewer",
                            password_hash="not-used",
                            is_admin=True,
                            enabled=True,
                        )
                    )
                    await session.flush()
                    for index, listing_id in enumerate(ids):
                        session.add(
                            ListingRecord(
                                id=listing_id,
                                source_id=source_id,
                                source_listing_id=str(index),
                                canonical_url=f"https://example.com/{index}",
                                property_type="land" if index < 3 else "house",
                                status="for_sale",
                                price=Decimal("100000"),
                                currency="EUR",
                                source_payload={"name": f"Listing {index}"},
                            )
                        )
                    await session.commit()

                await save_decision(sessions, ids[0], ids[1], "same_property", reviewer)
                await save_decision(sessions, ids[1], ids[2], "same_property", reviewer)
                with pytest.raises(ValueError, match="conflicts"):
                    await save_decision(sessions, ids[0], ids[2], "different_property", reviewer)
                await save_decision(sessions, ids[2], ids[1], "unreviewed", reviewer)
                await save_decision(sessions, ids[2], ids[0], "different_property", reviewer)
                with pytest.raises(ValueError, match="conflicts"):
                    await save_decision(sessions, ids[1], ids[2], "same_property", reviewer)
                async with sessions() as session:
                    decisions = list((await session.scalars(select(DuplicateDecision))).all())
                expected = {
                    (*sorted((str(ids[0]), str(ids[1]))), "same_property"),
                    (*sorted((str(ids[0]), str(ids[2]))), "different_property"),
                }
                assert {
                    (str(d.left_id), str(d.right_id), d.decision) for d in decisions
                } == expected
                await save_decision(sessions, ids[0], ids[2], "unreviewed", reviewer)
                await save_decision(sessions, ids[2], ids[1], "same_property", reviewer)
                async with sessions() as session:
                    decisions = list((await session.scalars(select(DuplicateDecision))).all())
                    mapping = group_map(decisions)
                assert mapping[str(ids[0])] == mapping[str(ids[1])] == mapping[str(ids[2])]

                with pytest.raises(ValueError, match="property types"):
                    await save_decision(sessions, ids[0], ids[3], "same_property", reviewer)
                with pytest.raises(ValueError, match="different ads"):
                    await save_decision(sessions, ids[0], ids[0], "same_property", reviewer)
                with pytest.raises(LookupError, match="no longer exists"):
                    await save_decision(sessions, uuid4(), ids[0], "same_property", reviewer)
                async with sessions() as session:
                    decisions = list((await session.scalars(select(DuplicateDecision))).all())
                assert len(decisions) == 2
                assert all(item.reviewed_by == reviewer for item in decisions)
            finally:
                await transaction.rollback()
        async with engine.connect() as connection:
            assert await connection.scalar(select(Source.id).where(Source.id == source_id)) is None
    finally:
        await engine.dispose()


async def test_parse_diagnostics_are_idempotent_per_fetch_and_never_invent_field_presence() -> None:
    engine = create_engine(Settings())
    source_id = "quality-" + uuid4().hex
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                sessions = async_sessionmaker(
                    connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                )
                job_id, fetch_id = uuid4(), uuid4()
                fetched_at = datetime.now(UTC)
                async with sessions() as session:
                    session.add(Source(id=source_id, enabled=True, configuration={}))
                    await session.flush()
                    session.add(CrawlJob(id=job_id, source_id=source_id, status="completed"))
                    session.add(
                        FetchRecord(
                            id=fetch_id,
                            source_id=source_id,
                            job_id=job_id,
                            work_item_id=uuid4().hex,
                            requested_url="https://example.com/one",
                            final_url="https://example.com/one",
                            attempt=1,
                            fetched_at=fetched_at,
                            duration_ms=5,
                            redirect_chain=[],
                            status_code=200,
                        )
                    )
                    await session.commit()
                store = SQLAlchemyParseQualityStore(sessions)
                metadata = FetchMetadata(
                    source_id=source_id,
                    job_id=job_id,
                    work_item_id="one",
                    requested_url="https://example.com/one",
                    final_url="https://example.com/one",
                    attempt=1,
                    fetched_at=fetched_at,
                    duration_ms=5,
                    status_code=200,
                    id=fetch_id,
                )
                result = ParseResult(
                    "test", listing(source_id, "one"), (ParseIssue("bathrooms", "invalid", "bad"),)
                )
                await store.save(metadata, result, outcome="accepted")
                await store.save(metadata, result, outcome="accepted")
                async with sessions() as session:
                    row = await session.get(ParseObservation, fetch_id)
                    count = await session.scalar(
                        select(func.count())
                        .select_from(ParseObservation)
                        .where(ParseObservation.source_id == source_id)
                    )
                assert row is not None and count == 1
                assert row.source_id == source_id and row.job_id == job_id
                assert row.observed_at == fetched_at
                assert row.detail_url == "https://example.com/one"
                assert row.property_type == "land"
                assert row.fields["price"] is True
                assert row.fields["area"] is True
                assert row.fields["bedrooms"] is None
                assert row.issues == [{"field": "bathrooms", "code": "invalid", "message": "bad"}]
            finally:
                await transaction.rollback()
        async with engine.connect() as connection:
            assert await connection.scalar(select(Source.id).where(Source.id == source_id)) is None
    finally:
        await engine.dispose()
