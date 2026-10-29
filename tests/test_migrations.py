import runpy
from contextlib import nullcontext
from io import StringIO
from unittest.mock import MagicMock

import pytest
from alembic.config import Config
from sqlalchemy import Connection

from alembic import command, context


def test_online_comparison_excludes_only_extension_owned_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure = MagicMock()
    run_migrations = MagicMock()
    monkeypatch.setattr(context, "config", Config(), raising=False)
    monkeypatch.setattr(context, "is_offline_mode", lambda: True)
    monkeypatch.setattr(context, "configure", configure)
    monkeypatch.setattr(context, "begin_transaction", nullcontext)
    monkeypatch.setattr(context, "run_migrations", run_migrations)
    environment = runpy.run_path("alembic/env.py")
    configure.reset_mock()
    run_migrations.reset_mock()
    connection = MagicMock(spec=Connection)
    connection.scalars.return_value = ["spatial_ref_sys", "addr", "topology"]

    environment["run_sync_migrations"](connection)

    include_name = configure.call_args.kwargs["include_name"]
    for name in ("spatial_ref_sys", "addr", "topology"):
        assert not include_name(name, "table", {})
    for name in (
        "sources",
        "crawl_jobs",
        "fetch_records",
        "listings",
        "listing_observations",
        "obsolete_app_table",
    ):
        assert include_name(name, "table", {})
    assert include_name("addr", "column", {"table_name": "listings"})
    assert include_name(None, "schema", {})
    query = str(connection.scalars.call_args.args[0])
    assert "pg_extension" in query
    assert "pg_table_is_visible" in query
    assert configure.call_args.kwargs["compare_type"] is True
    connection.begin.assert_called_once()
    run_migrations.assert_called_once()


def test_offline_migrations_still_generate_upgrade_and_downgrade_sql() -> None:
    upgrade = StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=upgrade), "head", sql=True)
    for name in ("sources", "crawl_jobs", "fetch_records", "listings", "listing_observations"):
        assert f"CREATE TABLE {name}" in upgrade.getvalue()
    assert "uq_listings_source_listing" in upgrade.getvalue()
    downgrade = StringIO()
    command.downgrade(Config("alembic.ini", output_buffer=downgrade), "head:base", sql=True)
    for name in ("listing_observations", "listings", "fetch_records", "crawl_jobs", "sources"):
        assert f"DROP TABLE {name}" in downgrade.getvalue()
    assert "DROP TABLE spatial_ref_sys" not in downgrade.getvalue()
    assert downgrade.getvalue().index("DROP TABLE listing_observations") < (
        downgrade.getvalue().index("DROP TABLE listings")
    )


def test_observation_migration_creates_constraints_and_indexes_without_backfill() -> None:
    upgrade = StringIO()
    command.upgrade(
        Config("alembic.ini", output_buffer=upgrade), "20261023_0003:20261029_0004", sql=True
    )
    sql = " ".join(upgrade.getvalue().split())
    assert "CREATE TABLE listing_observations" in sql
    assert "id UUID NOT NULL" in sql
    assert "observed_at TIMESTAMP WITH TIME ZONE NOT NULL" in sql
    assert "snapshot JSONB NOT NULL" in sql
    assert "PRIMARY KEY (id)" in sql
    assert "UNIQUE (fetch_record_id)" in sql
    assert "FOREIGN KEY(listing_id) REFERENCES listings (id) ON DELETE RESTRICT" in sql
    assert "FOREIGN KEY(fetch_record_id) REFERENCES fetch_records (id) ON DELETE RESTRICT" in sql
    for column in ("listing_id", "observed_at"):
        assert (
            f"CREATE INDEX ix_listing_observations_{column} ON listing_observations ({column})"
        ) in sql
    assert "INSERT INTO listing_observations" not in sql
    assert "UPDATE listings" not in sql
    assert "now()" not in sql

    downgrade = StringIO()
    command.downgrade(
        Config("alembic.ini", output_buffer=downgrade), "20261029_0004:20261023_0003", sql=True
    )
    for column in ("observed_at", "listing_id"):
        assert f"DROP INDEX ix_listing_observations_{column}" in downgrade.getvalue()
    assert "DROP TABLE listing_observations" in downgrade.getvalue()
    assert "DROP TABLE listings" not in downgrade.getvalue()
    assert "DROP TABLE fetch_records" not in downgrade.getvalue()


def test_freshness_migration_is_additive_and_does_not_invent_sightings() -> None:
    output = StringIO()
    command.upgrade(
        Config("alembic.ini", output_buffer=output), "20261029_0005:20261029_0006", sql=True
    )
    sql = " ".join(output.getvalue().split())
    assert "CREATE TABLE listing_freshness" in sql
    assert "PRIMARY KEY (source_id, source_listing_id)" in sql
    assert "CREATE INDEX ix_listing_freshness_scope" in sql
    assert "FOREIGN KEY(source_id) REFERENCES sources (id) ON DELETE RESTRICT" in sql
    assert "FOREIGN KEY(last_missing_job_id) REFERENCES crawl_jobs (id) ON DELETE RESTRICT" in sql
    assert "INSERT INTO" not in sql
    assert "UPDATE listings" not in sql
    assert "UPDATE listing_observations" not in sql
    assert "now()" not in sql


def test_quality_and_review_migration_is_additive_without_backfill() -> None:
    output = StringIO()
    command.upgrade(
        Config("alembic.ini", output_buffer=output), "20261029_0006:20261029_0007", sql=True
    )
    sql = " ".join(output.getvalue().split())
    assert "CREATE TABLE parse_observations" in sql
    assert "PRIMARY KEY (fetch_record_id)" in sql
    assert "FOREIGN KEY(fetch_record_id) REFERENCES fetch_records (id) ON DELETE RESTRICT" in sql
    assert "FOREIGN KEY(source_id) REFERENCES sources (id) ON DELETE RESTRICT" in sql
    assert "FOREIGN KEY(job_id) REFERENCES crawl_jobs (id) ON DELETE RESTRICT" in sql
    assert "CHECK (outcome IN ('accepted', 'rejected', 'excluded', 'error'))" in sql
    assert "CREATE INDEX ix_parse_observations_source_time" in sql
    assert "CREATE INDEX ix_parse_observations_job" in sql
    assert "CREATE TABLE duplicate_decisions" in sql
    assert "PRIMARY KEY (left_id, right_id)" in sql
    assert "FOREIGN KEY(left_id) REFERENCES listings (id) ON DELETE RESTRICT" in sql
    assert "FOREIGN KEY(right_id) REFERENCES listings (id) ON DELETE RESTRICT" in sql
    assert "FOREIGN KEY(reviewed_by) REFERENCES dashboard_users (id) ON DELETE RESTRICT" in sql
    assert "CHECK (left_id < right_id)" in sql
    assert "CHECK (decision IN ('same_property', 'different_property'))" in sql
    assert "CREATE INDEX ix_duplicate_decisions_right" in sql
    assert "CREATE INDEX ix_duplicate_decisions_reviewer" in sql
    assert "INSERT INTO" not in sql
    assert "UPDATE listings" not in sql
    assert "UPDATE listing_observations" not in sql
    assert "now()" not in sql
    downgrade = StringIO()
    command.downgrade(
        Config("alembic.ini", output_buffer=downgrade), "20261029_0007:20261029_0006", sql=True
    )
    assert "DROP TABLE duplicate_decisions" in downgrade.getvalue()
    assert "DROP TABLE parse_observations" in downgrade.getvalue()
    assert "DROP TABLE listings" not in downgrade.getvalue()
