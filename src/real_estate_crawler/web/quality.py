from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.db.models import CrawlJob, ParseObservation
from real_estate_crawler.parsing.quality import QUALITY_FIELDS

RECENT_HOURS = 24
BASELINE_DAYS = 7
MINIMUM_SAMPLES = 20
DROP_THRESHOLD_PP = 20
COHORTS = ("apartment", "house", "land")


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _rate(filled: int, eligible: int) -> float | None:
    return 100 * filled / eligible if eligible else None


def _parse_counts(rows: Sequence[ParseObservation]) -> dict[str, Any]:
    counts = Counter(row.outcome for row in rows)
    eligible = counts["accepted"] + counts["rejected"] + counts["error"]
    issues = Counter((issue["field"], issue["code"]) for row in rows for issue in row.issues)
    return {
        "samples": len(rows),
        **{outcome: counts[outcome] for outcome in ("accepted", "rejected", "excluded", "error")},
        "failure_rate": _rate(counts["rejected"] + counts["error"], eligible),
        "issues": [
            {"field": field, "code": code, "count": count}
            for (field, code), count in sorted(issues.items())
        ],
    }


def _field(
    name: str, recent: Sequence[ParseObservation], baseline: Sequence[ParseObservation]
) -> dict[str, Any]:
    filled = sum(row.fields.get(name) is True for row in recent)
    eligible = sum(isinstance(row.fields.get(name), bool) for row in recent)
    baseline_filled = sum(row.fields.get(name) is True for row in baseline)
    baseline_eligible = sum(isinstance(row.fields.get(name), bool) for row in baseline)
    rate, baseline_rate = _rate(filled, eligible), _rate(baseline_filled, baseline_eligible)
    drop = baseline_rate - rate if rate is not None and baseline_rate is not None else None
    if not eligible:
        status = "no_data"
    elif min(eligible, baseline_eligible) < MINIMUM_SAMPLES:
        status = "insufficient_sample"
    else:
        status = "drop" if drop is not None and drop >= DROP_THRESHOLD_PP else "healthy"
    return {
        "name": name,
        "filled": filled,
        "eligible": eligible,
        "rate": rate,
        "baseline_filled": baseline_filled,
        "baseline_eligible": baseline_eligible,
        "baseline_rate": baseline_rate,
        "drop_pp": drop,
        "status": status,
    }


def _source_report(
    source: SourceConfig,
    recent: Sequence[ParseObservation],
    baseline: Sequence[ParseObservation],
    *,
    now: datetime,
    last_success: datetime | None,
    first_job: datetime | None,
    latest_job: tuple[str, int, int] | None,
) -> dict[str, Any]:
    parse = _parse_counts(recent)
    previous_parse = _parse_counts(baseline)
    parse["baseline_failure_rate"] = previous_parse["failure_rate"]
    cohorts: list[dict[str, Any]] = []
    alarms: list[dict[str, Any]] = []
    for property_type in COHORTS:
        current = [
            r for r in recent if r.outcome == "accepted" and r.property_type == property_type
        ]
        previous = [
            r for r in baseline if r.outcome == "accepted" and r.property_type == property_type
        ]
        fields = [_field(name, current, previous) for name in QUALITY_FIELDS]
        cohorts.append(
            {
                "property_type": property_type,
                "samples": len(current),
                "baseline_samples": len(previous),
                "fields": fields,
            }
        )
        for field in fields:
            if field["status"] == "drop":
                alarms.append(
                    {
                        "code": "field_fill_rate_drop",
                        "field": field["name"],
                        "property_type": property_type,
                        "message": (
                            f"{property_type} {field['name']} fill rate fell "
                            f"{field['drop_pp']:.1f} percentage points."
                        ),
                    }
                )
    eligible = parse["samples"] - parse["excluded"]
    baseline_eligible = previous_parse["samples"] - previous_parse["excluded"]
    failure_rate, baseline_failure_rate = parse["failure_rate"], parse["baseline_failure_rate"]
    if eligible >= MINIMUM_SAMPLES and failure_rate is not None:
        increased = (
            baseline_eligible >= MINIMUM_SAMPLES
            and baseline_failure_rate is not None
            and failure_rate - baseline_failure_rate >= DROP_THRESHOLD_PP
        )
        if increased or failure_rate >= DROP_THRESHOLD_PP:
            alarms.append(
                {
                    "code": "parse_failure_rate",
                    "field": None,
                    "property_type": None,
                    "message": f"{failure_rate:.1f}% of recent non-excluded parses failed.",
                }
            )
    last_success = _utc(last_success) if last_success is not None else None
    first_job = _utc(first_job) if first_job is not None else None
    freshness_anchor = last_success or first_job
    stale = freshness_anchor is not None and now - freshness_anchor > timedelta(
        minutes=2 * source.crawl_interval_minutes
    )
    if stale:
        alarms.append(
            {
                "code": "source_stale",
                "field": None,
                "property_type": None,
                "message": "No successful crawl within two configured crawl intervals.",
            }
        )
    if latest_job is not None and latest_job[0] == "failed":
        _, completed, failed = latest_job
        attempted = completed + failed
        failure_rate = _rate(failed, attempted)
        # Isolated fetch failures are routine; only collection that stalls or degrades alarms.
        if completed == 0:
            alarms.append(
                {
                    "code": "crawl_failed",
                    "field": None,
                    "property_type": None,
                    "message": "The latest finished crawl did not complete any listing.",
                }
            )
        elif failure_rate is not None and failure_rate >= DROP_THRESHOLD_PP:
            alarms.append(
                {
                    "code": "crawl_partial_failure",
                    "field": None,
                    "property_type": None,
                    "message": (
                        f"The latest finished crawl failed for {failed} of {attempted} listings."
                    ),
                }
            )
    collecting = min(eligible, baseline_eligible) < MINIMUM_SAMPLES or any(
        field["status"] == "insufficient_sample" for cohort in cohorts for field in cohort["fields"]
    )
    if not source.enabled:
        status = "disabled"
        alarms = []
    elif stale:
        status = "stale"
    elif alarms:
        status = "warning"
    elif not recent:
        status = "no_data"
    elif collecting:
        status = "collecting_baseline"
    else:
        status = "healthy"
    return {
        "source_id": source.id,
        "enabled": source.enabled,
        "status": status,
        "last_success_at": last_success.isoformat() if last_success is not None else None,
        "alarms": alarms,
        "parse": parse,
        "cohorts": cohorts,
    }


async def _window(
    session: AsyncSession, source_ids: list[str], start: datetime, end: datetime, *, recent: bool
) -> dict[str, list[ParseObservation]]:
    # Rank before filtering outcomes: the latest actual parse wins, even when rejected.
    ranked = (
        select(
            ParseObservation,
            func.row_number()
            .over(
                partition_by=(ParseObservation.source_id, ParseObservation.detail_url),
                order_by=(
                    ParseObservation.observed_at.desc(),
                    ParseObservation.fetch_record_id.desc(),
                ),
            )
            .label("position"),
        )
        .where(
            ParseObservation.source_id.in_(source_ids),
            ParseObservation.observed_at >= start,
            ParseObservation.observed_at <= end if recent else ParseObservation.observed_at < end,
        )
        .subquery()
    )
    observation = aliased(ParseObservation, ranked)
    rows = await session.scalars(select(observation).where(ranked.c.position == 1))
    grouped: dict[str, list[ParseObservation]] = defaultdict(list)
    for row in rows:
        grouped[row.source_id].append(row)
    return grouped


async def source_quality(
    sessions: async_sessionmaker[AsyncSession],
    sources: dict[str, SourceConfig],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = _utc(now or datetime.now(UTC))
    recent_start = now - timedelta(hours=RECENT_HOURS)
    reports = []
    if sources:
        async with sessions() as session:
            recent = await _window(session, list(sources), recent_start, now, recent=True)
            baseline = await _window(
                session,
                list(sources),
                recent_start - timedelta(days=BASELINE_DAYS),
                recent_start,
                recent=False,
            )
            for source_id, source in sorted(sources.items()):
                # Two bounded queries per source, never load jobs or raw fetch payloads.
                last_success, first_job = (
                    await session.execute(
                        select(
                            func.max(
                                case(
                                    (
                                        (CrawlJob.status == "completed")
                                        & (CrawlJob.finished_at <= now),
                                        CrawlJob.finished_at,
                                    )
                                )
                            ),
                            func.min(func.coalesce(CrawlJob.started_at, CrawlJob.scheduled_for)),
                        ).where(
                            CrawlJob.source_id == source_id,
                            func.coalesce(CrawlJob.started_at, CrawlJob.scheduled_for) <= now,
                        )
                    )
                ).one()
                latest_job = (
                    await session.execute(
                        select(
                            CrawlJob.status,
                            CrawlJob.urls_completed,
                            CrawlJob.urls_failed,
                        )
                        .where(
                            CrawlJob.source_id == source_id,
                            CrawlJob.status.in_(("completed", "failed")),
                            CrawlJob.finished_at <= now,
                        )
                        .order_by(CrawlJob.finished_at.desc(), CrawlJob.id.desc())
                        .limit(1)
                    )
                ).one_or_none()
                recent_job = (
                    (
                        latest_job.status,
                        int(latest_job.urls_completed or 0),
                        int(latest_job.urls_failed or 0),
                    )
                    if latest_job is not None
                    else None
                )
                reports.append(
                    _source_report(
                        source,
                        recent[source_id],
                        baseline[source_id],
                        now=now,
                        last_success=last_success,
                        first_job=first_job,
                        latest_job=recent_job,
                    )
                )
    return {
        "generated_at": now.isoformat(),
        "recent_hours": RECENT_HOURS,
        "baseline_days": BASELINE_DAYS,
        "minimum_samples": MINIMUM_SAMPLES,
        "drop_threshold_pp": DROP_THRESHOLD_PP,
        "sources": reports,
    }
