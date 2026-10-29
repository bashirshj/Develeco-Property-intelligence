from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.schema import ColumnDefault

from real_estate_crawler.db import Base
from real_estate_crawler.db.models import DuplicateDecision, ListingObservation, ParseObservation


def test_initial_tables_are_registered() -> None:
    assert {
        "sources",
        "crawl_jobs",
        "fetch_records",
        "listings",
        "listing_observations",
        "parse_observations",
        "duplicate_decisions",
    } <= set(Base.metadata.tables)
    default = Base.metadata.tables["crawl_jobs"].c.status.default
    assert isinstance(default, ColumnDefault)
    assert default.arg == "queued"


def test_quality_and_review_tables_schema() -> None:
    parse = ParseObservation.__table__
    assert list(parse.primary_key.columns.keys()) == ["fetch_record_id"]
    assert {index.name for index in parse.indexes} == {
        "ix_parse_observations_source_time",
        "ix_parse_observations_job",
    }
    assert {foreign_key.ondelete for foreign_key in parse.foreign_keys} == {"RESTRICT"}
    assert {
        constraint.name
        for constraint in parse.constraints
        if isinstance(constraint, CheckConstraint)
    } == {"ck_parse_observations_valid_parse_outcome"}
    review = DuplicateDecision.__table__
    assert list(review.primary_key.columns.keys()) == ["left_id", "right_id"]
    assert {index.name for index in review.indexes} == {
        "ix_duplicate_decisions_right",
        "ix_duplicate_decisions_reviewer",
    }
    assert {foreign_key.target_fullname for foreign_key in review.foreign_keys} == {
        "listings.id",
        "dashboard_users.id",
    }
    assert {
        constraint.name
        for constraint in review.constraints
        if isinstance(constraint, CheckConstraint)
    } == {
        "ck_duplicate_decisions_ordered_duplicate_pair",
        "ck_duplicate_decisions_valid_duplicate_decision",
    }


def test_listing_observation_schema() -> None:
    table = ListingObservation.__table__
    assert table is Base.metadata.tables["listing_observations"]
    assert set(table.c.keys()) == {
        "id",
        "listing_id",
        "fetch_record_id",
        "observed_at",
        "snapshot",
        "metrics",
    }
    assert list(table.primary_key.columns.keys()) == ["id"]
    for name in ("id", "listing_id", "fetch_record_id"):
        assert isinstance(table.c[name].type, Uuid)
    assert all(not column.nullable for column in table.c if column.name != "metrics")
    default = table.c.id.default
    assert isinstance(default, ColumnDefault)
    assert callable(default.arg)
    generated_id = default.arg(None)
    assert isinstance(generated_id, UUID)
    assert generated_id.version == 4
    assert {
        (foreign_key.parent.name, foreign_key.target_fullname, foreign_key.ondelete)
        for foreign_key in table.foreign_keys
    } == {
        ("listing_id", "listings.id", "RESTRICT"),
        ("fetch_record_id", "fetch_records.id", "RESTRICT"),
    }
    assert {
        tuple(constraint.columns.keys())
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    } == {("fetch_record_id",)}
    assert {index.name for index in table.indexes} == {
        "ix_listing_observations_listing_id",
        "ix_listing_observations_observed_at",
    }
    assert isinstance(table.c.observed_at.type, DateTime)
    assert table.c.observed_at.type.timezone
    assert table.c.observed_at.default is None
    assert table.c.observed_at.server_default is None
    assert isinstance(table.c.snapshot.type, JSONB)
