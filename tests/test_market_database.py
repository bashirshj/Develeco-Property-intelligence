import os
from datetime import datetime
from typing import cast

import pytest
from sqlalchemy import func, select, text

from real_estate_crawler.crawling.freshness import inactive_listing
from real_estate_crawler.db import create_engine, create_session_factory
from real_estate_crawler.db.models import FetchRecord, ListingObservation, ListingRecord
from real_estate_crawler.market import MarketFilters, load_market_rows, market_report
from real_estate_crawler.settings import Settings

pytestmark = pytest.mark.skipif(
    os.environ.get("CRAWLER_RUN_DB_TESTS") != "1", reason="requires migrated local PostgreSQL"
)


async def test_market_extraction_is_readonly_consistent_and_preserves_evidence() -> None:
    engine = create_engine(Settings()).execution_options(
        isolation_level="REPEATABLE READ", postgresql_readonly=True
    )
    try:
        async with create_session_factory(engine)() as session, session.begin():
            assert await session.scalar(text("SHOW transaction_read_only")) == "on"
            now = cast(datetime, await session.scalar(select(func.now())))
            before = [
                await session.scalar(select(func.count()).select_from(model))
                for model in (ListingRecord, ListingObservation, FetchRecord)
            ]
            expected = await session.scalar(
                select(func.count())
                .select_from(ListingRecord)
                .where(ListingRecord.status == "for_sale", ~inactive_listing())
            )
            rows = await load_market_rows(session)
            assert len(rows) == expected
            if rows:
                from uuid import UUID

                sample = await session.get(ListingRecord, UUID(rows[0]["id"]))
                assert sample is not None
                assert rows[0]["observed_at"] == sample.last_seen_at.isoformat()
                html = sample.source_payload.get("bazaraki_html") or {}
                expected_locality = (sample.address or {}).get("locality") or html.get("location")
                assert rows[0]["source_locality"] == expected_locality
                assert rows[0]["price"] == (
                    float(sample.price) if sample.price is not None else None
                )
            report = market_report(rows, MarketFilters(group_by="district"), now=now)
            assert (
                sum(cell["ad_count"] for cell in report["statistics"])
                == report["coverage"]["fresh_ad_count"]
            )
            assert (
                sum(cell["property_group_count"] for cell in report["statistics"])
                == report["coverage"]["property_group_count"]
            )
            after = [
                await session.scalar(select(func.count()).select_from(model))
                for model in (ListingRecord, ListingObservation, FetchRecord)
            ]
            assert after == before
    finally:
        await engine.dispose()
