from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.db.models import CrawlJob, ParseObservation
from real_estate_crawler.parsing.quality import QUALITY_FIELDS
from real_estate_crawler.web.quality import source_quality

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
RECENT = NOW - timedelta(hours=1)
BASELINE = NOW - timedelta(days=2)


@pytest.fixture
def database() -> Iterator[tuple[Session, Any, Any]]:
    # Isolated, in-memory SQL only; no configured database, migration or network access.
    engine = create_engine("sqlite://")
    schema = MetaData()
    for model in (ParseObservation, CrawlJob):
        # Rebuild without foreign keys so the isolated SQLite database needs no related tables.
        original = model.__table__
        Table(
            original.name,
            schema,
            *(
                Column(
                    column.name,
                    JSON() if isinstance(column.type, JSONB) else column.type,
                    primary_key=column.primary_key,
                    nullable=column.nullable,
                )
                for column in original.columns
            ),
        )
    schema.create_all(engine)
    with Session(engine) as db:
        session = AsyncMock()
        session.execute.side_effect = db.execute
        session.scalars.side_effect = db.scalars
        session.scalar.side_effect = db.scalar
        context = AsyncMock()
        context.__aenter__.return_value = session
        sessions = Mock(return_value=context)
        yield db, sessions, session
    engine.dispose()


def observation(
    *,
    observed_at: datetime = RECENT,
    source_id: str = "example",
    property_type: str = "apartment",
    outcome: str = "accepted",
    fields: dict[str, Any] | None = None,
    detail_url: str | None = None,
    issues: list[dict[str, str]] | None = None,
) -> ParseObservation:
    presence = dict.fromkeys(QUALITY_FIELDS, True) if fields is None else fields
    if property_type == "land":
        presence = {**presence, "bedrooms": None, "bathrooms": None}
    return ParseObservation(
        fetch_record_id=uuid4(),
        source_id=source_id,
        job_id=uuid4(),
        observed_at=observed_at,
        detail_url=detail_url or f"https://example.com/{uuid4()}",
        parser_name="test",
        outcome=outcome,
        property_type=property_type,
        fields=presence,
        issues=issues or [],
    )


def samples(
    count: int,
    filled: int,
    *,
    observed_at: datetime = RECENT,
    property_type: str = "apartment",
) -> list[ParseObservation]:
    return [
        observation(
            observed_at=observed_at,
            property_type=property_type,
            fields={**dict.fromkeys(QUALITY_FIELDS, True), "price": index < filled},
        )
        for index in range(count)
    ]


def job(
    *,
    status: str = "completed",
    age: timedelta = timedelta(hours=1),
    completed: int = 0,
    failed: int = 0,
) -> CrawlJob:
    finished_at = NOW - age
    return CrawlJob(
        id=uuid4(),
        source_id="example",
        status=status,
        scheduled_for=finished_at,
        started_at=finished_at,
        finished_at=finished_at,
        created_at=finished_at,
        urls_completed=completed,
        urls_failed=failed,
    )


def field(report: dict[str, Any], name: str = "price", property_type: str = "apartment") -> Any:
    cohort = next(c for c in report["cohorts"] if c["property_type"] == property_type)
    return next(f for f in cohort["fields"] if f["name"] == name)


async def report_for(
    database: tuple[Session, Any, Any], source_data: dict[str, Any], **updates: Any
) -> dict[str, Any]:
    db, sessions, _ = database
    db.commit()
    source = SourceConfig.model_validate({**source_data, **updates})
    result = await source_quality(sessions, {source.id: source}, now=NOW)
    return result["sources"][0]


async def test_98_to_40_drop_and_exact_contract(
    database: tuple[Session, Any, Any], source_data: dict[str, Any]
) -> None:
    db, sessions, session = database
    db.add_all([*samples(100, 98, observed_at=BASELINE), *samples(100, 40), job()])
    db.commit()
    source = SourceConfig.model_validate(source_data)
    result = await source_quality(sessions, {source.id: source}, now=NOW)
    assert set(result) == {
        "generated_at",
        "recent_hours",
        "baseline_days",
        "minimum_samples",
        "drop_threshold_pp",
        "sources",
    }
    assert {k: v for k, v in result.items() if k != "sources"} == {
        "generated_at": NOW.isoformat(),
        "recent_hours": 24,
        "baseline_days": 7,
        "minimum_samples": 20,
        "drop_threshold_pp": 20,
    }
    report = result["sources"][0]
    assert set(report) == {
        "source_id",
        "enabled",
        "status",
        "last_success_at",
        "alarms",
        "parse",
        "cohorts",
    }
    assert report["status"] == "warning"
    assert report["last_success_at"] == RECENT.isoformat()
    assert report["parse"] == {
        "samples": 100,
        "accepted": 100,
        "rejected": 0,
        "excluded": 0,
        "error": 0,
        "failure_rate": 0.0,
        "baseline_failure_rate": 0.0,
        "issues": [],
    }
    assert field(report) == {
        "name": "price",
        "filled": 40,
        "eligible": 100,
        "rate": 40.0,
        "baseline_filled": 98,
        "baseline_eligible": 100,
        "baseline_rate": 98.0,
        "drop_pp": 58.0,
        "status": "drop",
    }
    assert len(report["alarms"]) == 1
    assert report["alarms"][0] == {
        "code": "field_fill_rate_drop",
        "field": "price",
        "property_type": "apartment",
        "message": "apartment price fill rate fell 58.0 percentage points.",
    }
    assert [c["property_type"] for c in report["cohorts"]] == ["apartment", "house", "land"]
    assert set(report["cohorts"][0]) == {"property_type", "samples", "baseline_samples", "fields"}
    session.commit.assert_not_awaited()
    session.add.assert_not_called()
    assert session.execute.await_count == 2
    assert session.scalar.await_count == 0
    assert any("LIMIT" in str(call.args[0]) for call in session.execute.await_args_list)
    for call in [
        *session.execute.await_args_list,
        *session.scalars.await_args_list,
        *session.scalar.await_args_list,
    ]:
        sql = str(call.args[0])
        assert sql.startswith("SELECT")
        assert "fetch_records" not in sql


async def test_type_mix_shifts_do_not_produce_false_drops(
    database: tuple[Session, Any, Any], source_data: dict[str, Any]
) -> None:
    db, _, _ = database
    db.add_all(
        [
            *samples(100, 100, observed_at=BASELINE),
            *samples(20, 20),
            *samples(20, 0, observed_at=BASELINE, property_type="house"),
            *samples(100, 0, property_type="house"),
            *samples(20, 20, observed_at=BASELINE, property_type="land"),
            *samples(20, 20, property_type="land"),
            job(),
        ]
    )
    report = await report_for(database, source_data)
    assert report["status"] == "healthy"
    assert report["alarms"] == []
    assert field(report, property_type="house")["rate"] == 0
    assert field(report, property_type="house")["drop_pp"] == 0
    for name in ("bedrooms", "bathrooms"):
        metric = field(report, name, "land")
        assert metric["eligible"] == metric["baseline_eligible"] == 0
        assert metric["rate"] is None
        assert metric["status"] == "no_data"


@pytest.mark.parametrize(
    ("recent_count", "filled", "baseline_count", "status"),
    [
        (20, 16, 20, "drop"),
        (20, 17, 20, "healthy"),
        (19, 0, 20, "insufficient_sample"),
        (20, 0, 19, "insufficient_sample"),
        (20, 0, 0, "insufficient_sample"),
    ],
)
async def test_drop_threshold_and_both_denominators(
    database: tuple[Session, Any, Any],
    source_data: dict[str, Any],
    recent_count: int,
    filled: int,
    baseline_count: int,
    status: str,
) -> None:
    db, _, _ = database
    db.add_all(
        [
            *samples(recent_count, filled),
            *samples(baseline_count, baseline_count, observed_at=BASELINE),
        ]
    )
    report = await report_for(database, source_data)
    assert field(report)["status"] == status
    assert bool(report["alarms"]) == (status == "drop")
    if not baseline_count:
        assert field(report)["baseline_rate"] is None
        assert field(report)["drop_pp"] is None
        assert report["status"] == "collecting_baseline"


async def test_unknown_types_and_missing_diagnostics_are_not_inferred(
    database: tuple[Session, Any, Any], source_data: dict[str, Any]
) -> None:
    db, _, _ = database
    db.add_all([observation(property_type="unknown") for _ in range(20)])
    db.add_all([observation(fields={}) for _ in range(20)])
    report = await report_for(database, source_data)
    assert report["parse"]["accepted"] == 40
    assert sum(c["samples"] for c in report["cohorts"]) == 20
    assert all(field(report, name)["eligible"] == 0 for name in QUALITY_FIELDS)
    assert all(field(report, name)["rate"] is None for name in QUALITY_FIELDS)
    assert report["alarms"] == []
    assert report["status"] == "collecting_baseline"


async def test_failure_rate_excludes_deliberate_exclusions_and_retains_issues(
    database: tuple[Session, Any, Any], source_data: dict[str, Any]
) -> None:
    db, _, _ = database
    issue = {"field": "price", "code": "required_field_missing", "message": "missing"}
    db.add_all(
        [
            *samples(16, 16),
            *samples(20, 20, observed_at=BASELINE),
            *[observation(outcome="rejected", issues=[issue]) for _ in range(2)],
            *[observation(outcome="error", property_type="unknown") for _ in range(2)],
            *[observation(outcome="excluded", property_type="unknown") for _ in range(80)],
        ]
    )
    report = await report_for(database, source_data)
    assert report["parse"] == {
        "samples": 100,
        "accepted": 16,
        "rejected": 2,
        "error": 2,
        "excluded": 80,
        "failure_rate": 20.0,
        "baseline_failure_rate": 0.0,
        "issues": [{"field": "price", "code": "required_field_missing", "count": 2}],
    }
    assert field(report)["eligible"] == 16
    assert [a["code"] for a in report["alarms"]] == ["parse_failure_rate"]
    assert report["status"] == "warning"


@pytest.mark.parametrize(
    ("accepted", "rejected", "alarm"), [(16, 4, True), (16, 3, False), (17, 3, False)]
)
async def test_absolute_parse_failure_alarm_without_baseline(
    database: tuple[Session, Any, Any],
    source_data: dict[str, Any],
    accepted: int,
    rejected: int,
    alarm: bool,
) -> None:
    db, _, _ = database
    db.add_all(
        [*samples(accepted, accepted), *[observation(outcome="rejected") for _ in range(rejected)]]
    )
    report = await report_for(database, source_data)
    assert bool(report["alarms"]) is alarm
    assert report["parse"]["baseline_failure_rate"] is None


@pytest.mark.parametrize(
    ("jobs", "enabled", "expected", "codes"),
    [
        ([], True, "no_data", []),
        ([job()], True, "no_data", []),
        ([job(age=timedelta(hours=12))], True, "no_data", []),
        ([job(age=timedelta(hours=12, microseconds=1))], True, "stale", ["source_stale"]),
        ([job(age=timedelta(days=5))], False, "disabled", []),
        ([job(status="failed")], True, "warning", ["crawl_failed"]),
        (
            [job(status="failed", age=timedelta(days=1))],
            True,
            "stale",
            ["source_stale", "crawl_failed"],
        ),
        ([job(age=timedelta(hours=3)), job(status="failed")], True, "warning", ["crawl_failed"]),
        ([job(age=timedelta(hours=3), status="failed"), job()], True, "no_data", []),
        ([job(status="completed", age=timedelta(hours=-1))], True, "no_data", []),
    ],
)
async def test_stale_disabled_failed_and_unchanged_success(
    database: tuple[Session, Any, Any],
    source_data: dict[str, Any],
    jobs: list[CrawlJob],
    enabled: bool,
    expected: str,
    codes: list[str],
) -> None:
    db, _, _ = database
    db.add_all(jobs)
    report = await report_for(database, source_data, enabled=enabled, crawl_interval_minutes=360)
    assert report["status"] == expected
    assert [alarm["code"] for alarm in report["alarms"]] == codes
    assert report["parse"]["samples"] == 0
    assert report["parse"]["failure_rate"] is None
    assert all(field(report, name)["rate"] is None for name in QUALITY_FIELDS)

    def aware(value: datetime) -> datetime:
        # SQLite returns naive datetimes; the service normalizes them to UTC.
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value

    successes = [
        aware(j.finished_at)
        for j in jobs
        if j.status == "completed" and aware(j.finished_at) <= NOW
    ]
    assert report["last_success_at"] == (max(successes).isoformat() if successes else None)


@pytest.mark.parametrize(
    ("completed", "failed", "codes"),
    [(47, 1, []), (4, 3, ["crawl_partial_failure"])],
)
async def test_isolated_fetch_failures_do_not_alarm(
    database: tuple[Session, Any, Any],
    source_data: dict[str, Any],
    completed: int,
    failed: int,
    codes: list[str],
) -> None:
    db, _, _ = database
    db.add_all([job(status="failed", completed=completed, failed=failed)])
    report = await report_for(database, source_data)
    assert [alarm["code"] for alarm in report["alarms"]] == codes


async def test_disabled_suppresses_quality_alarms(
    database: tuple[Session, Any, Any], source_data: dict[str, Any]
) -> None:
    db, _, _ = database
    db.add_all([*samples(20, 20, observed_at=BASELINE), *samples(20, 0), job(status="failed")])
    report = await report_for(database, source_data, enabled=False)
    assert report["status"] == "disabled"
    assert report["alarms"] == []
    assert field(report)["status"] == "drop"


async def test_latest_parsed_url_per_source_window_and_time_boundaries(
    database: tuple[Session, Any, Any], source_data: dict[str, Any]
) -> None:
    db, sessions, _ = database
    url = "https://example.com/one"
    boundary = NOW - timedelta(hours=24)
    db.add_all(
        [
            observation(detail_url=url, observed_at=BASELINE),
            observation(
                detail_url=url, observed_at=boundary - timedelta(microseconds=1), outcome="error"
            ),
            observation(detail_url=url, observed_at=boundary, outcome="rejected"),
            observation(detail_url=url, observed_at=RECENT),
            observation(detail_url=url, observed_at=NOW, outcome="excluded"),
            observation(
                detail_url=url, observed_at=NOW + timedelta(microseconds=1), outcome="error"
            ),
            observation(detail_url=url, source_id="other"),
            observation(observed_at=NOW - timedelta(days=8)),
            observation(observed_at=NOW - timedelta(days=8, microseconds=1), outcome="error"),
        ]
    )
    db.commit()
    source = SourceConfig.model_validate(source_data)
    result = await source_quality(
        sessions,
        {
            "example": source,
            "other": source.model_copy(
                update={"id": "other"},
            ),
        },
        now=NOW,
    )
    report, other = result["sources"]
    assert report["parse"]["samples"] == 1
    assert report["parse"]["excluded"] == 1
    assert report["parse"]["failure_rate"] is None
    assert report["parse"]["baseline_failure_rate"] == 50
    assert other["parse"]["samples"] == other["parse"]["accepted"] == 1
    assert other["parse"]["baseline_failure_rate"] is None


async def test_recent_no_data_is_not_backfilled_from_baseline(
    database: tuple[Session, Any, Any], source_data: dict[str, Any]
) -> None:
    db, _, _ = database
    db.add_all([*samples(20, 20, observed_at=BASELINE), job()])
    report = await report_for(database, source_data)
    assert report["status"] == "no_data"
    assert field(report)["eligible"] == 0
    assert field(report)["baseline_eligible"] == 20
    assert report["parse"]["samples"] == 0


async def test_empty_sources_do_not_query_database() -> None:
    sessions = Mock(side_effect=AssertionError("no query needed"))
    result = await source_quality(sessions, {}, now=NOW)
    assert result["sources"] == []
    sessions.assert_not_called()
