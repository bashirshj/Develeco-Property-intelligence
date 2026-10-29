import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.freshness import DetailState, FreshnessStore, inactive_listing
from real_estate_crawler.db import CrawlJob, FetchRecord, Source, create_engine
from real_estate_crawler.db.models import ListingFreshness, ListingObservation, ListingRecord
from real_estate_crawler.parsing import NormalizedListing, SQLAlchemyListingStore
from real_estate_crawler.settings import Settings

pytestmark = pytest.mark.skipif(
    os.environ.get("CRAWLER_RUN_DB_TESTS") != "1", reason="requires migrated local PostgreSQL"
)

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
TEMPLATE = "https://example.com/properties/{category}/?page={{page}}"
CATEGORIES = {
    "apartments-flats": "Apartments, flats",
    "houses": "Houses",
    "prefabricated-houses": "Prefabricated houses",
    "plots-of-land": "Plots of land",
}


@dataclass
class FreshnessDatabase:
    sessions: async_sessionmaker[AsyncSession]
    source: SourceConfig
    other_source_id: str
    store: FreshnessStore


@pytest.fixture
async def freshness_db(source_data: dict[str, Any]) -> AsyncIterator[FreshnessDatabase]:
    # Deliberately disable dotenv loading; use explicit environment variables or local defaults.
    engine = create_engine(Settings(_env_file=None, environment="test"))
    source = SourceConfig.model_validate(
        {
            **source_data,
            "id": "freshness-" + uuid4().hex,
            "backfill_url_templates": [TEMPLATE.format(category="apartments-flats")],
            "recrawl_interval_minutes": 1440,
            "delist_after_days": 7,
        }
    )
    other_source_id = "freshness-other-" + uuid4().hex
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                if await connection.scalar(text("SELECT to_regclass('listing_freshness')")) is None:
                    pytest.skip("requires the listing_freshness PostgreSQL migration")
                sessions = async_sessionmaker(
                    connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
                )
                async with sessions() as session:
                    session.add_all(
                        [
                            Source(id=source.id, enabled=True, configuration={}),
                            Source(id=other_source_id, enabled=True, configuration={}),
                        ]
                    )
                    await session.commit()
                yield FreshnessDatabase(
                    sessions, source, other_source_id, FreshnessStore(sessions, source)
                )
            finally:
                await transaction.rollback()
        async with engine.connect() as connection:
            remaining = await connection.scalars(
                select(Source.id).where(Source.id.in_([source.id, other_source_id]))
            )
            assert remaining.all() == []
    finally:
        await engine.dispose()


def _card(listing_id: str | None = None, fingerprint: str = "a" * 64) -> SimpleNamespace:
    identity = listing_id or uuid4().hex
    return SimpleNamespace(
        listing_id=identity,
        url=f"https://example.com/properties/{identity}",
        fingerprint=fingerprint,
    )


async def _job(db: FreshnessDatabase, *, started_at: datetime, finished_at: datetime) -> UUID:
    job_id = uuid4()
    async with db.sessions() as session:
        session.add(
            CrawlJob(
                id=job_id,
                source_id=db.source.id,
                status="completed",
                started_at=started_at,
                finished_at=finished_at,
            )
        )
        await session.commit()
    return job_id


async def _detail(
    db: FreshnessDatabase, card: SimpleNamespace, observed_at: datetime
) -> ListingRecord:
    job_id = await _job(db, started_at=observed_at, finished_at=observed_at)
    fetch_id = uuid4()
    async with db.sessions() as session:
        session.add(
            FetchRecord(
                id=fetch_id,
                source_id=db.source.id,
                job_id=job_id,
                work_item_id=uuid4().hex,
                requested_url=card.url,
                final_url=card.url,
                attempt=1,
                fetched_at=observed_at,
                duration_ms=1,
                redirect_chain=[],
                status_code=200,
            )
        )
        await session.commit()
    await SQLAlchemyListingStore(db.sessions).save(
        NormalizedListing(
            source_id=db.source.id,
            source_listing_id=card.listing_id,
            canonical_url=card.url,
            property_type="apartment",
            status="for_sale",
            price=Decimal("200000.50"),
            currency="EUR",
            source_payload={
                "category": "Real Estate > For sale > Apartments, flats",
                "name": "Home",
            },
        ),
        fetch_id=fetch_id,
        observed_at=observed_at,
    )
    async with db.sessions() as session:
        return (
            await session.scalars(
                select(ListingRecord).where(
                    ListingRecord.source_id == db.source.id,
                    ListingRecord.source_listing_id == card.listing_id,
                )
            )
        ).one()


async def _seed_freshness(db: FreshnessDatabase, listing_id: str, **values: Any) -> None:
    async with db.sessions() as session:
        session.add(
            ListingFreshness(
                **{
                    "source_id": db.source.id,
                    "source_listing_id": listing_id,
                    "scope_key": db.store.scope,
                    **values,
                }
            )
        )
        await session.commit()


async def _row(db: FreshnessDatabase, listing_id: str) -> ListingFreshness:
    async with db.sessions() as session:
        row = await session.get(ListingFreshness, (db.source.id, listing_id))
        assert row is not None
        return row


def _state(row: ListingFreshness) -> tuple[Any, ...]:
    return tuple(getattr(row, column.key) for column in ListingFreshness.__table__.columns)


async def _history(db: FreshnessDatabase) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    async with db.sessions() as session:
        listings = await session.execute(
            select(ListingRecord.__table__)
            .where(ListingRecord.source_id.in_([db.source.id, db.other_source_id]))
            .order_by(ListingRecord.id)
        )
        observations = await session.execute(
            select(ListingObservation.__table__)
            .join(ListingRecord, ListingRecord.id == ListingObservation.listing_id)
            .where(ListingRecord.source_id.in_([db.source.id, db.other_source_id]))
            .order_by(ListingObservation.id)
        )
        return (
            [dict(row) for row in listings.mappings()],
            [dict(row) for row in observations.mappings()],
        )


async def _inactive_ids(db: FreshnessDatabase) -> set[str]:
    async with db.sessions() as session:
        return set(
            await session.scalars(
                select(ListingRecord.source_listing_id).where(
                    ListingRecord.source_id == db.source.id, inactive_listing()
                )
            )
        )


@pytest.mark.parametrize("template_category", CATEGORIES)
async def test_enroll_only_known_residential_categories_in_matching_templates(
    freshness_db: FreshnessDatabase, template_category: str
) -> None:
    db = freshness_db
    store = FreshnessStore(
        db.sessions,
        db.source.model_copy(
            update={"backfill_url_templates": (TEMPLATE.format(category=template_category),)}
        ),
    )
    expected: set[str] = set()
    async with db.sessions() as session:
        categories = [
            *CATEGORIES.values(),
            *(f"Real Estate > For sale >  {name}  " for name in CATEGORIES.values()),
            "Commercial property",
            "Apartments, flats > Offices",
            "Unknown",
            "",
            None,
        ]
        for category in categories:
            identity = uuid4().hex
            if category and category.rsplit(">", 1)[-1].strip() == CATEGORIES[template_category]:
                expected.add(identity)
            session.add(
                ListingRecord(
                    source_id=db.source.id,
                    source_listing_id=identity,
                    canonical_url=f"https://example.com/properties/{identity}",
                    property_type="apartment",
                    status="for_sale",
                    source_payload={"category": category} if category is not None else {},
                    first_seen_at=NOW - timedelta(days=10),
                    last_seen_at=NOW - timedelta(days=1),
                )
            )
        session.add(
            ListingRecord(
                source_id=db.other_source_id,
                source_listing_id=uuid4().hex,
                canonical_url="https://example.com/properties/other",
                property_type="apartment",
                status="for_sale",
                source_payload={"category": CATEGORIES[template_category]},
            )
        )
        await session.commit()
    history = await _history(db)

    await store.enroll()
    await store.enroll()

    async with db.sessions() as session:
        rows = (
            await session.scalars(
                select(ListingFreshness).where(
                    ListingFreshness.source_id.in_([db.source.id, db.other_source_id])
                )
            )
        ).all()
    assert {row.source_listing_id for row in rows} == expected
    assert len(rows) == 2
    assert all(row.source_id == db.source.id and row.scope_key == store.scope for row in rows)
    assert all(row.fingerprint is None and row.detail_verified_at is None for row in rows)
    assert all(row.catalogue_seen_at is None and row.missing_sweeps == 0 for row in rows)
    assert await _history(db) == history


async def test_sight_and_verified_separate_catalogue_evidence_from_detail_history(
    freshness_db: FreshnessDatabase,
) -> None:
    db = freshness_db
    known, unknown = _card(), _card()
    detail_at = NOW - timedelta(hours=1)
    await _detail(db, known, detail_at)
    await db.store.enroll()
    history = await _history(db)
    assert len(history[1]) == 1

    assert await db.store.sight((), NOW) == {}
    states = await db.store.sight((known, unknown), NOW)

    assert states == {
        known.listing_id: DetailState(None, detail_at, False),
        unknown.listing_id: DetailState(None, None, False),
    }
    assert all(states[card.listing_id].needs_fetch(card, NOW, 1440) for card in (known, unknown))
    for card in (known, unknown):
        row = await _row(db, card.listing_id)
        assert row.fingerprint is None
        assert row.detail_verified_at is None
        assert row.catalogue_seen_at == NOW
    assert await _history(db) == history

    await db.store.verified(known, detail_at)
    await db.store.enroll()
    known_row = await _row(db, known.listing_id)
    assert (known_row.fingerprint, known_row.detail_verified_at) == (known.fingerprint, detail_at)
    assert await _history(db) == history

    await _detail(db, unknown, NOW)
    await db.store.verified(unknown, NOW)
    history = await _history(db)
    assert len(history[1]) == 2
    states = await db.store.sight((known, unknown), NOW + timedelta(minutes=1))
    assert states == {
        known.listing_id: DetailState(known.fingerprint, detail_at, False),
        unknown.listing_id: DetailState(unknown.fingerprint, NOW, False),
    }
    assert all(
        not states[card.listing_id].needs_fetch(card, NOW + timedelta(minutes=1), 1440)
        for card in (known, unknown)
    )
    changed = _card(known.listing_id, "b" * 64)
    changed_states = await db.store.sight((changed,), NOW + timedelta(minutes=2))
    assert changed_states[known.listing_id].needs_fetch(changed, NOW + timedelta(minutes=2), 1440)
    assert (await _row(db, known.listing_id)).fingerprint == known.fingerprint
    assert states[known.listing_id].needs_fetch(known, detail_at + timedelta(days=1), 1440)

    # An out-of-order detail completion must not replace newer verified catalogue evidence.
    await db.store.verified(changed, detail_at - timedelta(microseconds=1))
    assert (await _row(db, known.listing_id)).fingerprint == known.fingerprint
    assert await _history(db) == history


async def test_finish_only_marks_absent_rows_in_scope_before_the_sweep_started(
    freshness_db: FreshnessDatabase,
) -> None:
    db = freshness_db
    started_at, finished_at = NOW, NOW + timedelta(hours=1)
    identities = {
        name: uuid4().hex
        for name in (
            "old",
            "never-seen",
            "seen-at-start",
            "seen-after-start",
            "other-scope",
            "detail-at-start",
            "detail-after-start",
        )
    }
    for name, identity in identities.items():
        catalogue_seen_at = started_at - timedelta(microseconds=1)
        if name == "never-seen":
            catalogue_seen_at = None
        elif name == "seen-at-start":
            catalogue_seen_at = started_at
        elif name == "seen-after-start":
            catalogue_seen_at = started_at + timedelta(microseconds=1)
        await _seed_freshness(
            db,
            identity,
            catalogue_seen_at=catalogue_seen_at,
            scope_key="f" * 64 if name == "other-scope" else db.store.scope,
        )
    for name, observed_at in (
        ("old", started_at - timedelta(days=1)),
        ("detail-at-start", started_at),
        ("detail-after-start", started_at + timedelta(microseconds=1)),
    ):
        await _detail(db, _card(identities[name]), observed_at)
    other_id = uuid4().hex
    await _seed_freshness(
        db, other_id, source_id=db.other_source_id, catalogue_seen_at=NOW - timedelta(days=10)
    )
    history = await _history(db)
    job_id = await _job(db, started_at=started_at, finished_at=finished_at)

    assert await db.store.finish(job_id=job_id, started_at=started_at, finished_at=finished_at) == 0

    for name, identity in identities.items():
        row = await _row(db, identity)
        if name in {"old", "never-seen"}:
            assert (row.missing_since, row.missing_sweeps, row.last_missing_job_id) == (
                finished_at,
                1,
                job_id,
            )
        else:
            assert (row.missing_since, row.missing_sweeps, row.last_missing_job_id) == (
                None,
                0,
                None,
            )
        assert row.inactive_at is None
    async with db.sessions() as session:
        other = await session.get(ListingFreshness, (db.other_source_id, other_id))
        assert other is not None
        assert (other.missing_since, other.missing_sweeps, other.last_missing_job_id) == (
            None,
            0,
            None,
        )
    assert await _history(db) == history


@pytest.mark.parametrize("early_second_sweep", [False, True])
async def test_inactive_requires_distinct_completed_sweeps_and_full_seven_day_grace(
    freshness_db: FreshnessDatabase, early_second_sweep: bool
) -> None:
    db = freshness_db
    card = _card()
    await _detail(db, card, NOW - timedelta(days=20))
    await db.store.sight((card,), NOW - timedelta(days=1))
    history = await _history(db)
    first_start = NOW - timedelta(hours=1)
    first_job = await _job(db, started_at=first_start, finished_at=NOW)

    assert await db.store.finish(job_id=first_job, started_at=first_start, finished_at=NOW) == 0

    first = await _row(db, card.listing_id)
    assert (first.missing_since, first.missing_sweeps, first.last_missing_job_id) == (
        NOW,
        1,
        first_job,
    )
    assert first.inactive_at is None
    # Elapsed grace alone must not turn retries of one completed job into two sweeps.
    assert (
        await db.store.finish(
            job_id=first_job, started_at=first_start, finished_at=NOW + timedelta(days=8)
        )
        == 0
    )
    assert _state(await _row(db, card.listing_id)) == _state(first)

    if early_second_sweep:
        too_early = NOW + timedelta(days=7) - timedelta(microseconds=1)
        early_start = too_early - timedelta(hours=1)
        early_job = await _job(db, started_at=early_start, finished_at=too_early)
        assert (
            await db.store.finish(job_id=early_job, started_at=early_start, finished_at=too_early)
            == 0
        )
        row = await _row(db, card.listing_id)
        assert row.missing_sweeps == 2
        assert row.missing_since == NOW
        assert row.inactive_at is None
        assert await _inactive_ids(db) == set()

    finished_at = NOW + timedelta(days=7)
    started_at = finished_at - timedelta(minutes=30)
    final_job = await _job(db, started_at=started_at, finished_at=finished_at)
    assert final_job != first_job
    assert (
        await db.store.finish(job_id=final_job, started_at=started_at, finished_at=finished_at) == 1
    )
    row = await _row(db, card.listing_id)
    assert row.missing_sweeps == (3 if early_second_sweep else 2)
    assert row.missing_since == NOW
    assert row.last_missing_job_id == final_job
    assert row.inactive_at == finished_at
    assert await _inactive_ids(db) == {card.listing_id}
    assert (
        await db.store.finish(job_id=final_job, started_at=started_at, finished_at=finished_at) == 0
    )
    assert _state(await _row(db, card.listing_id)) == _state(row)
    assert await _history(db) == history


async def test_replaying_an_earlier_completed_job_does_not_count_another_missing_sweep(
    freshness_db: FreshnessDatabase,
) -> None:
    db = freshness_db
    card = _card()
    await db.store.sight((card,), NOW - timedelta(days=1))
    first_job = await _job(db, started_at=NOW, finished_at=NOW + timedelta(hours=1))
    second_start = NOW + timedelta(days=1)
    second_finish = second_start + timedelta(hours=1)
    second_job = await _job(db, started_at=second_start, finished_at=second_finish)
    await db.store.finish(job_id=first_job, started_at=NOW, finished_at=NOW + timedelta(hours=1))
    await db.store.finish(job_id=second_job, started_at=second_start, finished_at=second_finish)
    before = await _row(db, card.listing_id)
    assert before.missing_sweeps == 2

    assert (
        await db.store.finish(
            job_id=first_job, started_at=NOW, finished_at=NOW + timedelta(hours=1)
        )
        == 0
    )

    assert _state(await _row(db, card.listing_id)) == _state(before)


async def test_reappearance_resets_missing_evidence_without_editing_detail_history(
    freshness_db: FreshnessDatabase,
) -> None:
    db = freshness_db
    card = _card()
    detail_at = NOW - timedelta(days=20)
    await _detail(db, card, detail_at)
    await db.store.sight((card,), detail_at)
    await db.store.verified(card, detail_at)
    first_finish = NOW - timedelta(days=8)
    for finished_at in (first_finish, NOW):
        started_at = finished_at - timedelta(hours=1)
        job_id = await _job(db, started_at=started_at, finished_at=finished_at)
        await db.store.finish(job_id=job_id, started_at=started_at, finished_at=finished_at)
    assert await _inactive_ids(db) == {card.listing_id}
    history = await _history(db)
    reappeared_at = NOW + timedelta(hours=1)

    states = await db.store.sight((card,), reappeared_at)

    assert states[card.listing_id] == DetailState(card.fingerprint, detail_at, True)
    assert states[card.listing_id].needs_fetch(card, reappeared_at, 1440)
    row = await _row(db, card.listing_id)
    assert row.catalogue_seen_at == reappeared_at
    assert (row.missing_since, row.missing_sweeps, row.last_missing_job_id, row.inactive_at) == (
        None,
        0,
        None,
        None,
    )
    assert (row.fingerprint, row.detail_verified_at) == (card.fingerprint, detail_at)
    assert await _inactive_ids(db) == set()

    next_start = NOW + timedelta(days=1)
    next_finish = next_start + timedelta(hours=1)
    next_job = await _job(db, started_at=next_start, finished_at=next_finish)
    assert (
        await db.store.finish(job_id=next_job, started_at=next_start, finished_at=next_finish) == 0
    )
    row = await _row(db, card.listing_id)
    assert (row.missing_since, row.missing_sweeps, row.last_missing_job_id, row.inactive_at) == (
        next_finish,
        1,
        next_job,
        None,
    )
    assert await _history(db) == history


@pytest.mark.parametrize("detail_offset_microseconds", [-1, 0, 1])
async def test_newer_detail_revives_via_the_actual_inactive_listing_sql_predicate(
    freshness_db: FreshnessDatabase, detail_offset_microseconds: int
) -> None:
    db = freshness_db
    card = _card()
    await _detail(db, card, NOW - timedelta(days=20))
    await db.store.sight((card,), NOW - timedelta(days=20))
    for finished_at in (NOW - timedelta(days=8), NOW):
        started_at = finished_at - timedelta(hours=1)
        job_id = await _job(db, started_at=started_at, finished_at=finished_at)
        await db.store.finish(job_id=job_id, started_at=started_at, finished_at=finished_at)
    assert await _inactive_ids(db) == {card.listing_id}
    stale_freshness = _state(await _row(db, card.listing_id))
    old_listings, old_observations = await _history(db)
    newer_at = NOW + timedelta(microseconds=detail_offset_microseconds)

    current = await _detail(db, card, newer_at)

    assert current.last_seen_at == newer_at
    assert current.first_seen_at == old_listings[0]["first_seen_at"]
    assert current.status == "for_sale"
    assert _state(await _row(db, card.listing_id)) == stale_freshness
    assert await _inactive_ids(db) == (
        set() if detail_offset_microseconds > 0 else {card.listing_id}
    )
    _, observations = await _history(db)
    assert len(observations) == len(old_observations) + 1
    by_id = {row["id"]: row for row in observations}
    assert all(by_id[row["id"]] == row for row in old_observations)

    # A detail at or after the next sweep's start also prevents another missing increment.
    history = await _history(db)
    next_job = await _job(db, started_at=newer_at, finished_at=newer_at + timedelta(hours=1))
    assert (
        await db.store.finish(
            job_id=next_job, started_at=newer_at, finished_at=newer_at + timedelta(hours=1)
        )
        == 0
    )
    row = await _row(db, card.listing_id)
    assert (row.missing_since, row.missing_sweeps, row.last_missing_job_id, row.inactive_at) == (
        None,
        0,
        None,
        None,
    )
    assert await _inactive_ids(db) == set()
    assert await _history(db) == history


async def test_dashboard_and_export_exclude_inactive_but_detail_retains_history(
    freshness_db: FreshnessDatabase,
) -> None:
    import httpx

    from real_estate_crawler.db.users import DashboardUser
    from real_estate_crawler.web.app import create_app
    from real_estate_crawler.web.auth import get_current_user

    db = freshness_db
    card = _card()
    record = await _detail(db, card, NOW - timedelta(days=20))
    await db.store.sight((card,), NOW - timedelta(days=20))
    for finished_at in (NOW - timedelta(days=8), NOW):
        started_at = finished_at - timedelta(hours=1)
        job_id = await _job(db, started_at=started_at, finished_at=finished_at)
        await db.store.finish(job_id=job_id, started_at=started_at, finished_at=finished_at)
    app = create_app(Settings(_env_file=None, environment="test"))
    app.state.sessions = db.sessions
    app.dependency_overrides[get_current_user] = lambda: DashboardUser(
        id=uuid4(), email="integration@example.com", name="Test", is_admin=False, enabled=True
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
    ) as client:
        dashboard = await client.get("/api/dashboard", params={"q": card.listing_id})
        assert dashboard.status_code == 200
        assert dashboard.json()["summary"]["count"] == 0
        exported = await client.get("/api/export", params={"q": card.listing_id})
        assert exported.status_code == 200
        assert card.listing_id not in exported.text
        detail = await client.get(f"/api/listings/{record.id}")
        assert detail.status_code == 200
        assert detail.json()["availability"] == "inactive"
        assert len(detail.json()["observations"]) == 1
        assert detail.json()["observations"][0]["status"] == "for_sale"
        await db.store.sight((card,), NOW + timedelta(hours=1))
        dashboard = await client.get("/api/dashboard", params={"q": card.listing_id})
        assert dashboard.json()["summary"]["count"] == 1
        detail = await client.get(f"/api/listings/{record.id}")
        assert detail.json()["availability"] == "observed"
        assert len(detail.json()["observations"]) == 1


async def test_old_sighting_replay_cannot_resurrect_an_inactive_listing(
    freshness_db: FreshnessDatabase,
) -> None:
    db = freshness_db
    card = _card()
    await _detail(db, card, NOW - timedelta(days=20))
    seen_at = NOW - timedelta(days=10)
    await db.store.sight((card,), seen_at)
    for finished_at in (NOW - timedelta(days=8), NOW):
        start = finished_at - timedelta(hours=1)
        job_id = await _job(db, started_at=start, finished_at=finished_at)
        await db.store.finish(job_id=job_id, started_at=start, finished_at=finished_at)
    before = _state(await _row(db, card.listing_id))
    for replay_at in (seen_at, NOW - timedelta(days=4), NOW):
        await db.store.sight((card,), replay_at)
        assert _state(await _row(db, card.listing_id)) == before
    assert await _inactive_ids(db) == {card.listing_id}


async def test_absences_and_successful_job_commit_atomically(
    freshness_db: FreshnessDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import update

    db = freshness_db
    card = _card()
    await db.store.sight((card,), NOW - timedelta(days=20))
    first_start = NOW - timedelta(days=8, hours=1)
    first_job = await _job(db, started_at=first_start, finished_at=NOW - timedelta(days=8))
    await db.store.finish(
        job_id=first_job, started_at=first_start, finished_at=NOW - timedelta(days=8)
    )
    before = _state(await _row(db, card.listing_id))
    start = NOW - timedelta(hours=1)
    job_id = await _job(db, started_at=start, finished_at=NOW)
    async with db.sessions() as session:
        await session.execute(
            update(CrawlJob).where(CrawlJob.id == job_id).values(status="running", finished_at=None)
        )
        await session.commit()

    async def failed_commit(session: AsyncSession) -> None:
        raise RuntimeError("commit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", failed_commit)
        with pytest.raises(RuntimeError, match="commit unavailable"):
            await db.store.finish(job_id=job_id, started_at=start, finished_at=NOW)
    assert _state(await _row(db, card.listing_id)) == before
    async with db.sessions() as session:
        job = await session.get(CrawlJob, job_id)
        assert job.status == "running"
        assert job.finished_at is None
    assert (
        await db.store.finish(
            job_id=job_id, started_at=start, finished_at=NOW, discovered=10, completed=10
        )
        == 1
    )
    async with db.sessions() as session:
        job = await session.get(CrawlJob, job_id)
        assert job.status == "completed"
        assert job.finished_at == NOW
        assert job.urls_discovered == job.urls_completed == 10
    assert (await _row(db, card.listing_id)).inactive_at == NOW
