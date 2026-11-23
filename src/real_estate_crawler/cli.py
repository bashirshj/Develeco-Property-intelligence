import argparse
import asyncio
import logging
import time
from collections.abc import Sequence
from pathlib import Path

from real_estate_crawler.config import SourceConfig, SourceConfigError, load_source_configs
from real_estate_crawler.crawling import BackfillBusyError, CrawlSummary, run_backfill, run_crawl
from real_estate_crawler.crawling.maintenance import SourceOutcome, maintain_sources
from real_estate_crawler.settings import Settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="crawler")
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate = subparsers.add_parser("validate-config")
    validate.add_argument("--directory", type=Path)
    crawl = subparsers.add_parser("crawl")
    crawl.add_argument("source_id")
    crawl.add_argument("--directory", type=Path)
    backfill = subparsers.add_parser("backfill")
    backfill.add_argument("source_id")
    backfill.add_argument("--pages", type=int, default=10, help="Catalogue pages per run")
    backfill.add_argument("--from-page", type=int, help="Override the saved cursor")
    backfill.add_argument("--reset", action="store_true", help="Delete the saved cursor first")
    backfill.add_argument("--directory", type=Path)
    serve = subparsers.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--collect", action="store_true", help="Enable scheduled collection")
    user = subparsers.add_parser("create-user")
    user.add_argument("email")
    user.add_argument("--name", required=True)
    user.add_argument("--admin", action="store_true")
    reindex = subparsers.add_parser("reindex-metrics")
    reindex.add_argument("--batch-size", type=int, default=500)
    maintain = subparsers.add_parser(
        "maintain", help="Backfill or delta-crawl every enabled source, then reindex metrics"
    )
    maintain.add_argument("--source", action="append", dest="sources", help="Limit to source ID(s)")
    maintain.add_argument("--pages", type=int, default=5, help="Catalogue pages per backfill run")
    maintain.add_argument(
        "--loop-minutes", type=int, default=0, help="Repeat forever at this interval"
    )
    maintain.add_argument("--cooldown-hours", type=float, default=6.0)
    maintain.add_argument("--no-reindex", action="store_true")
    maintain.add_argument("--directory", type=Path)
    market = subparsers.add_parser("market-report", help="Export observed asking-market statistics")
    market.add_argument(
        "--group-by", choices=("district", "city", "area", "neighbourhood"), default="area"
    )
    market.add_argument("--district")
    market.add_argument("--asset-type", choices=("apartment", "house", "land"))
    market.add_argument("--currency", default="EUR")
    market.add_argument("--max-age-days", type=int, default=30)
    market.add_argument("--min-samples", type=int, default=10)
    market.add_argument("--geography", type=Path, help="Reviewed market-place registry JSON")
    market.add_argument("--format", choices=("json", "csv"), default="json")
    market.add_argument(
        "--out", type=Path, help="New output file; existing files are never overwritten"
    )
    return parser


async def _crawl(source: SourceConfig) -> CrawlSummary:
    from real_estate_crawler.crawling.backfill import _source_lock

    settings = Settings()
    async with _source_lock(settings, source.id):
        return await run_crawl(source, settings)


def _load_source(parser: argparse.ArgumentParser, directory: Path, source_id: str) -> SourceConfig:
    try:
        sources = load_source_configs(directory)
    except SourceConfigError as exc:
        parser.exit(1, f"Configuration error: {exc}\n")
    source = sources.get(source_id)
    if source is None:
        parser.exit(1, f"Unknown source: {source_id}\n")
    if not source.enabled:
        parser.exit(1, f"Source is disabled: {source.id}\n")
    return source


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _reindex_metrics(batch_size: int) -> tuple[int, int]:
    from sqlalchemy import select, update

    from real_estate_crawler.db import create_engine, create_session_factory
    from real_estate_crawler.db.models import ListingObservation, ListingRecord
    from real_estate_crawler.parsing.models import NormalizedListing
    from real_estate_crawler.web.analytics import listing_view, stored_metrics

    engine = create_engine(Settings())
    sessions = create_session_factory(engine)
    fields = tuple(NormalizedListing.model_fields)
    records = observations = 0
    try:
        async with sessions() as session:
            last_id = None
            while True:
                statement = select(ListingRecord).order_by(ListingRecord.id).limit(batch_size)
                if last_id is not None:
                    statement = statement.where(ListingRecord.id > last_id)
                batch = (await session.scalars(statement)).all()
                if not batch:
                    break
                for record in batch:
                    view = listing_view(
                        {name: getattr(record, name) for name in fields},
                        listing_id=str(record.id),
                        observed_at=record.last_seen_at,
                    )
                    await session.execute(
                        update(ListingRecord)
                        .where(
                            ListingRecord.id == record.id,
                            ListingRecord.last_seen_at <= record.last_seen_at,
                        )
                        .values(metrics=stored_metrics(view))
                    )
                await session.commit()
                records += len(batch)
                last_id = batch[-1].id
        async with sessions() as session:
            last_id = None
            while True:
                observation_statement = (
                    select(ListingObservation).order_by(ListingObservation.id).limit(batch_size)
                )
                if last_id is not None:
                    observation_statement = observation_statement.where(
                        ListingObservation.id > last_id
                    )
                observation_batch = (await session.scalars(observation_statement)).all()
                if not observation_batch:
                    break
                for observation in observation_batch:
                    view = listing_view(
                        observation.snapshot,
                        listing_id=str(observation.listing_id),
                        observed_at=observation.observed_at,
                    )
                    await session.execute(
                        update(ListingObservation)
                        .where(ListingObservation.id == observation.id)
                        .values(metrics=stored_metrics(view))
                    )
                await session.commit()
                observations += len(observation_batch)
                last_id = observation_batch[-1].id
    finally:
        await engine.dispose()
    return records, observations


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "market-report":
        import json

        from real_estate_crawler.geography import MarketGeography
        from real_estate_crawler.market import MarketFilters, market_csv, report_from_database

        try:
            filters = MarketFilters(
                group_by=args.group_by,
                district=args.district,
                asset_type=args.asset_type,
                currency=args.currency,
                max_age_days=args.max_age_days,
                min_samples=args.min_samples,
            )
            geography = (
                MarketGeography.model_validate_json(args.geography.read_text(encoding="utf-8"))
                if args.geography is not None
                else None
            )
        except (OSError, ValueError) as exc:
            parser.exit(2, f"Invalid market-report input: {exc}\n")
        if args.out is not None and args.out.exists():
            parser.exit(2, "Output already exists; choose a new --out path.\n")
        report = asyncio.run(report_from_database(Settings(), filters, geography=geography))
        output = market_csv(report) if args.format == "csv" else json.dumps(report, indent=2)
        if args.out is None:
            print(output)
        else:
            try:
                with args.out.open("x", encoding="utf-8", newline="") as handle:
                    handle.write(output)
            except OSError as exc:
                parser.exit(1, f"Could not write market report: {exc}\n")
            print(f"Exported {len(report['statistics'])} statistical cells to {args.out}.")
        return 0

    if args.command == "serve":
        import uvicorn

        from real_estate_crawler.web.app import create_app

        settings = Settings()
        if args.collect:
            settings.web_schedule_enabled = True
        if not (settings.web_dist_directory / "index.html").is_file():
            parser.exit(1, "Build the website first: npm --prefix frontend run build\n")
        uvicorn.run(create_app(settings), host=args.host, port=args.port)
        return 0

    if args.command == "create-user":
        from getpass import getpass

        from fastapi import HTTPException

        from real_estate_crawler.db import create_engine, create_session_factory
        from real_estate_crawler.web.auth import create_user

        password = getpass("Password (at least 12 characters): ")
        if password != getpass("Confirm password: "):
            parser.exit(1, "Passwords do not match.\n")

        async def register() -> None:
            engine = create_engine(Settings())
            try:
                await create_user(
                    create_session_factory(engine),
                    email=args.email,
                    name=args.name,
                    password=password,
                    is_admin=args.admin,
                )
            finally:
                await engine.dispose()

        try:
            asyncio.run(register())
        except (HTTPException, ValueError) as exc:
            parser.exit(1, f"Could not create user: {getattr(exc, 'detail', str(exc))}\n")
        print(f"Created dashboard user {args.email}.")
        return 0

    if args.command == "validate-config":
        directory = args.directory or Settings().source_directory
        try:
            sources = load_source_configs(directory)
        except SourceConfigError as exc:
            parser.exit(1, f"Configuration error: {exc}\n")
        enabled = sum(source.enabled for source in sources.values())
        print(f"Validated {len(sources)} source(s); {enabled} enabled.")
        return 0

    if args.command == "crawl":
        source = _load_source(parser, args.directory or Settings().source_directory, args.source_id)
        _configure_logging()
        try:
            summary = asyncio.run(_crawl(source))
        except BackfillBusyError:
            parser.exit(1, f"Another collection is already running for {source.id}.\n")
        print(
            f"Crawl {summary.job_id}: {summary.discovered} discovered, "
            f"{summary.completed} completed, {summary.failed} failed."
        )
        return 1 if summary.failed else 0

    if args.command == "backfill":
        if args.pages < 1:
            parser.exit(2, "--pages must be at least 1\n")
        if args.from_page is not None and args.from_page < 1:
            parser.exit(2, "--from-page must be at least 1\n")
        source = _load_source(parser, args.directory or Settings().source_directory, args.source_id)
        if not source.backfill_url_templates:
            parser.exit(1, f"Source has no backfill_url_templates: {source.id}\n")
        _configure_logging()
        try:
            run = asyncio.run(
                run_backfill(
                    source,
                    Settings(),
                    pages=args.pages,
                    start_page=args.from_page,
                    reset=args.reset,
                )
            )
        except BackfillBusyError:
            parser.exit(1, f"Another collection is already running for {source.id}.\n")
        if run.summary is None or run.plan is None:
            print(f"Backfill {source.id} is already complete; nothing fetched.")
            return 0
        print(
            f"Backfill {source.id} [{run.catalogue}] pages "
            f"{run.plan.start_page}-{run.plan.end_page} (job {run.summary.job_id}): "
            f"{run.summary.discovered} discovered, {run.summary.completed} completed, "
            f"{run.summary.failed} failed."
        )
        if run.summary.blocked:
            print(
                f"Cursor unchanged at page {run.cursor.next_page} in {run.catalogue}: "
                "the source stopped the crawl."
            )
            return 1
        if run.stalled:
            if run.verified_through is None:
                detail = "no catalogue page in the range was fetched, so nothing could be verified."
            else:
                detail = (
                    f"the walk stopped at page {run.verified_through} before the end of the "
                    "range, so the remaining pages were not verified."
                )
            print(f"Cursor unchanged at page {run.cursor.next_page} in {run.catalogue}: {detail}")
            return 1
        if run.cursor.complete:
            print(f"All {run.catalogue_count} catalogue(s) complete.")
        else:
            print(
                f"Cursor: catalogue {run.cursor.catalogue_index + 1}/"
                f"{run.catalogue_count}, page {run.cursor.next_page}."
            )
        return 0

    if args.command == "maintain":
        if args.pages < 1:
            parser.exit(2, "--pages must be at least 1\n")
        if args.loop_minutes < 0:
            parser.exit(2, "--loop-minutes cannot be negative\n")
        if args.cooldown_hours <= 0:
            parser.exit(2, "--cooldown-hours must be positive\n")
        directory = args.directory or Settings().source_directory
        try:
            sources = load_source_configs(directory)
        except SourceConfigError as exc:
            parser.exit(1, f"Configuration error: {exc}\n")
        unknown = set(args.sources or ()) - set(sources)
        if unknown:
            parser.exit(1, f"Unknown source(s): {', '.join(sorted(unknown))}\n")
        selected = [
            source
            for source in sources.values()
            if source.enabled and (not args.sources or source.id in args.sources)
        ]
        if not selected:
            parser.exit(1, "No enabled sources selected.\n")
        _configure_logging()
        outcomes: list[SourceOutcome] = []
        while True:
            outcomes = asyncio.run(
                maintain_sources(
                    selected,
                    Settings(),
                    pages=args.pages,
                    cooldown_hours=args.cooldown_hours,
                )
            )
            for outcome in outcomes:
                print(
                    f"{outcome.source_id}: {outcome.mode}, {outcome.discovered} discovered, "
                    f"{outcome.completed} completed, {outcome.failed} failed. {outcome.detail}",
                    flush=True,
                )
            if not args.no_reindex and any(outcome.completed for outcome in outcomes):
                records, observations = asyncio.run(_reindex_metrics(500))
                print(
                    f"Reindexed metrics for {records} listing(s) and "
                    f"{observations} observation(s).",
                    flush=True,
                )
            if args.loop_minutes == 0:
                break
            print(f"Next collection pass in {args.loop_minutes} minute(s).", flush=True)
            time.sleep(args.loop_minutes * 60)
        return 1 if any(outcome.mode == "error" for outcome in outcomes) else 0

    if args.command == "reindex-metrics":
        if args.batch_size < 1:
            parser.exit(2, "--batch-size must be at least 1\n")
        records, observations = asyncio.run(_reindex_metrics(args.batch_size))
        print(f"Reindexed metrics for {records} listing(s) and {observations} observation(s).")
        return 0

    parser.error(f"unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
