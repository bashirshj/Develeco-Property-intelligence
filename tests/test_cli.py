from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from real_estate_crawler.cli import main
from real_estate_crawler.config import SourceConfig
from real_estate_crawler.crawling import BackfillCursor, BackfillRun, CrawlSummary
from real_estate_crawler.crawling.backfill import BackfillPlan
from real_estate_crawler.settings import Settings


def test_validate_config_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source_text = Path("config/sources/example.yaml").read_text(encoding="utf-8")
    (tmp_path / "example.yaml").write_text(source_text, encoding="utf-8")
    result = main(["validate-config", "--directory", str(tmp_path)])

    assert result == 0
    assert capsys.readouterr().out == "Validated 1 source(s); 0 enabled.\n"


def test_crawl_command_runs_enabled_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_text = Path("config/sources/example.yaml").read_text(encoding="utf-8")
    (tmp_path / "example.yaml").write_text(
        source_text.replace("enabled: false", "enabled: true"),
        encoding="utf-8",
    )
    job_id = UUID("00000000-0000-0000-0000-000000000005")

    async def fake_crawl(source: SourceConfig, settings: Settings) -> CrawlSummary:
        assert source.id == "example"
        return CrawlSummary(job_id=job_id, discovered=3, completed=3, failed=0)

    @asynccontextmanager
    async def fake_lock(settings: Settings, source_id: str) -> AsyncIterator[None]:
        assert source_id == "example"
        yield

    monkeypatch.setattr("real_estate_crawler.cli.run_crawl", fake_crawl)
    monkeypatch.setattr("real_estate_crawler.crawling.backfill._source_lock", fake_lock)

    result = main(["crawl", "example", "--directory", str(tmp_path)])

    assert result == 0
    assert capsys.readouterr().out == (f"Crawl {job_id}: 3 discovered, 3 completed, 0 failed.\n")


def _write_example_source(tmp_path: Path, *, template: bool) -> None:
    source_text = Path("config/sources/example.yaml").read_text(encoding="utf-8")
    source_text = source_text.replace("enabled: false", "enabled: true")
    if template:
        source_text = source_text.replace(
            "render_mode: http",
            "backfill_url_templates:\n"
            "  - https://example.com/properties?page={page}\n"
            "render_mode: http",
        )
    (tmp_path / "example.yaml").write_text(source_text, encoding="utf-8")


def test_backfill_command_reports_cursor_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_example_source(tmp_path, template=True)
    job_id = UUID("00000000-0000-0000-0000-000000000006")
    cursor = BackfillCursor(
        source_id="example",
        next_page=4,
        updated_at=datetime(2026, 10, 29, 12, tzinfo=UTC),
    )

    async def fake_backfill(
        source: SourceConfig,
        settings: Settings,
        *,
        pages: int,
        start_page: int | None,
        reset: bool,
    ) -> BackfillRun:
        assert (pages, start_page, reset) == (3, None, False)
        return BackfillRun(
            source_id="example",
            catalogue="properties",
            catalogue_index=0,
            catalogue_count=1,
            plan=BackfillPlan(start_page=1, pages=3),
            summary=CrawlSummary(job_id=job_id, discovered=30, completed=28, failed=2),
            cursor=cursor,
        )

    monkeypatch.setattr("real_estate_crawler.cli.run_backfill", fake_backfill)

    result = main(["backfill", "example", "--pages", "3", "--directory", str(tmp_path)])

    assert result == 0
    out = capsys.readouterr().out
    assert (
        f"Backfill example [properties] pages 1-3 (job {job_id}): "
        "30 discovered, 28 completed, 2 failed."
    ) in out
    assert "Cursor: catalogue 1/1, page 4." in out


def test_backfill_command_requires_a_template(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_example_source(tmp_path, template=False)

    with pytest.raises(SystemExit) as caught:
        main(["backfill", "example", "--directory", str(tmp_path)])

    assert caught.value.code == 1
    assert "no backfill_url_templates" in capsys.readouterr().err


def test_crawl_does_not_start_while_backfill_owns_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import AsyncMock

    from real_estate_crawler.crawling import BackfillBusyError

    _write_example_source(tmp_path, template=False)

    @asynccontextmanager
    async def busy_lock(settings: Settings, source_id: str) -> AsyncIterator[None]:
        raise BackfillBusyError("busy")
        yield

    crawl = AsyncMock()
    monkeypatch.setattr("real_estate_crawler.crawling.backfill._source_lock", busy_lock)
    monkeypatch.setattr("real_estate_crawler.cli.run_crawl", crawl)
    with pytest.raises(SystemExit) as caught:
        main(["crawl", "example", "--directory", str(tmp_path)])
    assert caught.value.code == 1
    assert "already running" in capsys.readouterr().err
    crawl.assert_not_awaited()


def test_market_report_command_exports_without_crawling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    from unittest.mock import AsyncMock

    from real_estate_crawler.market import MarketFilters, market_report

    async def fake_report(settings: Settings, filters: MarketFilters, *, geography: object) -> dict:
        assert filters.group_by == "district"
        assert filters.asset_type == "land"
        assert geography is None
        return market_report([], filters)

    crawl = AsyncMock()
    monkeypatch.setattr("real_estate_crawler.market.report_from_database", fake_report)
    monkeypatch.setattr("real_estate_crawler.cli.run_crawl", crawl)
    output = tmp_path / "market.json"
    assert (
        main(
            [
                "market-report",
                "--group-by",
                "district",
                "--asset-type",
                "land",
                "--out",
                str(output),
            ]
        )
        == 0
    )
    assert json.loads(output.read_text(encoding="utf-8"))["coverage"]["property_group_count"] == 0
    assert "Exported 0 statistical cells" in capsys.readouterr().out
    crawl.assert_not_awaited()


def test_market_report_never_overwrites_existing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import AsyncMock

    report = AsyncMock()
    monkeypatch.setattr("real_estate_crawler.market.report_from_database", report)
    output = tmp_path / "existing.json"
    output.write_text("original", encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        main(["market-report", "--out", str(output)])
    assert caught.value.code == 2
    assert "already exists" in capsys.readouterr().err
    assert output.read_text(encoding="utf-8") == "original"
    report.assert_not_awaited()


@pytest.mark.parametrize(
    "arguments", [["--min-samples", "4"], ["--max-age-days", "0"], ["--district", "Invented"]]
)
def test_market_report_rejects_invalid_filters_before_database_read(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import AsyncMock

    report = AsyncMock()
    monkeypatch.setattr("real_estate_crawler.market.report_from_database", report)
    with pytest.raises(SystemExit) as caught:
        main(["market-report", *arguments])
    assert caught.value.code == 2
    assert "Invalid market-report input" in capsys.readouterr().err
    report.assert_not_awaited()
