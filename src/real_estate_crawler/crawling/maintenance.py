"""Unattended multi-source collection: finish backfills, then delta crawls."""

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling.backfill import (
    BackfillBusyError,
    BackfillCursorStore,
    _source_lock,
    recover_pending_pages,
    run_backfill,
)
from real_estate_crawler.crawling.runner import run_crawl
from real_estate_crawler.settings import Settings


@dataclass(frozen=True)
class SourceOutcome:
    source_id: str
    mode: str
    discovered: int = 0
    completed: int = 0
    failed: int = 0
    detail: str = ""


class MaintenanceStateStore:
    """Remembers access blocks so a loop does not hammer a challenged source."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def _read(self) -> dict[str, dict[str, str]]:
        if not self._path.is_file():
            return {}
        state: dict[str, dict[str, str]] = json.loads(self._path.read_text(encoding="utf-8"))
        return state

    def _write(self, state: dict[str, dict[str, str]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, self._path)

    def blocked_until(self, source_id: str, now: datetime) -> datetime | None:
        entry = self._read().get(source_id)
        if entry is None:
            return None
        until = datetime.fromisoformat(entry["blocked_until"])
        return until if until > now else None

    def block(self, source_id: str, until: datetime, reason: str) -> None:
        state = self._read()
        state[source_id] = {"blocked_until": until.isoformat(), "reason": reason}
        self._write(state)

    def clear(self, source_id: str) -> None:
        state = self._read()
        if state.pop(source_id, None) is not None:
            self._write(state)


async def maintain_sources(
    sources: list[SourceConfig],
    settings: Settings,
    *,
    pages: int = 5,
    cooldown_hours: float = 6.0,
) -> list[SourceOutcome]:
    cursors = BackfillCursorStore(settings.backfill_directory)
    state = MaintenanceStateStore(settings.backfill_directory / "maintenance-state.json")
    outcomes: list[SourceOutcome] = []
    for source in sources:
        now = datetime.now(UTC)
        until = state.blocked_until(source.id, now)
        if until is not None:
            outcomes.append(
                SourceOutcome(source.id, "cooldown", detail=f"blocked until {until.isoformat()}")
            )
            continue
        try:
            cursor = cursors.load(source.id) if source.backfill_url_templates else None
            if source.backfill_url_templates and (
                cursor is None
                or not cursor.complete
                or 0 < cursor.catalogue_index < len(source.backfill_url_templates)
            ):
                recovered = await recover_pending_pages(source, settings)
                run = await run_backfill(source, settings, pages=pages)
                summary = run.summary
                if summary is None:
                    outcomes.append(
                        SourceOutcome(source.id, "backfill", detail="backfill already complete")
                    )
                    continue
                outcome = SourceOutcome(
                    source.id,
                    "backfill",
                    discovered=summary.discovered,
                    completed=summary.completed,
                    failed=summary.failed,
                    detail=(
                        f"catalogue {run.cursor.catalogue_index + 1}/{run.catalogue_count}, "
                        f"next page {run.cursor.next_page}"
                        + (", complete" if run.cursor.complete else "")
                        + (", stalled" if run.stalled else "")
                        + (f", skipped {list(run.skipped_pages)}" if run.skipped_pages else "")
                        + (f", recovered {list(recovered)}" if recovered else "")
                    ),
                )
                blocked = summary.blocked
            else:
                async with _source_lock(settings, source.id):
                    summary = await run_crawl(source, settings)
                outcome = SourceOutcome(
                    source.id,
                    "crawl",
                    discovered=summary.discovered,
                    completed=summary.completed,
                    failed=summary.failed,
                )
                blocked = summary.blocked
        except BackfillBusyError:
            outcomes.append(SourceOutcome(source.id, "busy", detail="collection already running"))
            continue
        except Exception as exc:
            outcomes.append(
                SourceOutcome(source.id, "error", detail=f"{type(exc).__name__}: {exc}"[:500])
            )
            continue
        if blocked:
            until = datetime.now(UTC) + timedelta(hours=cooldown_hours)
            state.block(source.id, until, "source stopped the crawl")
            outcome = SourceOutcome(
                outcome.source_id,
                outcome.mode,
                discovered=outcome.discovered,
                completed=outcome.completed,
                failed=outcome.failed,
                detail=f"{outcome.detail}; blocked, cooling down until {until.isoformat()}",
            )
        else:
            state.clear(source.id)
        outcomes.append(outcome)
    return outcomes
