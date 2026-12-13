from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from real_estate_crawler.db.base import Base


class CrawlJobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=False, server_default="false")
    configuration: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    jobs: Mapped[list["CrawlJob"]] = relationship(back_populates="source")


class CrawlJob(Base):
    __tablename__ = "crawl_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'paused')",
            name="valid_status",
        ),
        Index("ix_crawl_jobs_source_status_scheduled", "source_id", "status", "scheduled_for"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(String(16), default=CrawlJobStatus.QUEUED.value)
    scheduled_for: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    urls_discovered: Mapped[int] = mapped_column(default=0, server_default="0")
    urls_completed: Mapped[int] = mapped_column(default=0, server_default="0")
    urls_failed: Mapped[int] = mapped_column(default=0, server_default="0")
    error_summary: Mapped[str | None] = mapped_column(String(2000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    source: Mapped[Source] = relationship(back_populates="jobs")


class FetchRecord(Base):
    __tablename__ = "fetch_records"
    __table_args__ = (
        Index("ix_fetch_records_job_item", "job_id", "work_item_id"),
        Index("ix_fetch_records_source_fetched", "source_id", "fetched_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="RESTRICT"))
    job_id: Mapped[UUID] = mapped_column(ForeignKey("crawl_jobs.id", ondelete="RESTRICT"))
    work_item_id: Mapped[str] = mapped_column(String(64))
    requested_url: Mapped[str] = mapped_column(String(4096))
    final_url: Mapped[str] = mapped_column(String(4096))
    attempt: Mapped[int]
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int]
    redirect_chain: Mapped[list[str]] = mapped_column(JSONB)
    status_code: Mapped[int | None] = mapped_column(SmallInteger)
    content_type: Mapped[str | None] = mapped_column(String(255))
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    stored_size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    wire_bytes: Mapped[int | None] = mapped_column(BigInteger)
    raw_object_reference: Mapped[str | None] = mapped_column(String(2048))
    error_type: Mapped[str | None] = mapped_column(String(128))
    error_detail: Mapped[str | None] = mapped_column(String(2000))


class ListingRecord(Base):
    __tablename__ = "listings"
    __table_args__ = (
        UniqueConstraint("source_id", "source_listing_id", name="uq_listings_source_listing"),
        Index("ix_listings_source_status", "source_id", "status"),
        Index("ix_listings_last_seen", "last_seen_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_id: Mapped[str] = mapped_column(
        String(63), ForeignKey("sources.id", ondelete="RESTRICT")
    )
    source_listing_id: Mapped[str] = mapped_column(String(255))
    canonical_url: Mapped[str] = mapped_column(String(4096))
    property_type: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    price: Mapped[Decimal | None] = mapped_column(Numeric)
    currency: Mapped[str | None] = mapped_column(String(3))
    bedrooms: Mapped[int | None] = mapped_column(SmallInteger)
    bathrooms: Mapped[Decimal | None] = mapped_column(Numeric)
    living_area: Mapped[Decimal | None] = mapped_column(Numeric)
    living_area_unit: Mapped[str | None] = mapped_column(String(16))
    address: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    latitude: Mapped[Decimal | None] = mapped_column(Numeric)
    longitude: Mapped[Decimal | None] = mapped_column(Numeric)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ListingFreshness(Base):
    __tablename__ = "listing_freshness"
    __table_args__ = (Index("ix_listing_freshness_scope", "source_id", "scope_key"),)

    source_id: Mapped[str] = mapped_column(
        String(63), ForeignKey("sources.id", ondelete="RESTRICT"), primary_key=True
    )
    source_listing_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    catalogue_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    detail_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    missing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    missing_sweeps: Mapped[int] = mapped_column(default=0, server_default="0")
    last_missing_job_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("crawl_jobs.id", ondelete="RESTRICT")
    )
    inactive_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ListingObservation(Base):
    __tablename__ = "listing_observations"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    listing_id: Mapped[UUID] = mapped_column(
        ForeignKey("listings.id", ondelete="RESTRICT"), index=True
    )
    fetch_record_id: Mapped[UUID] = mapped_column(
        ForeignKey("fetch_records.id", ondelete="RESTRICT"), unique=True
    )
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class ParseObservation(Base):
    __tablename__ = "parse_observations"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('accepted', 'rejected', 'excluded', 'error')", name="valid_parse_outcome"
        ),
        Index("ix_parse_observations_source_time", "source_id", "observed_at"),
        Index("ix_parse_observations_job", "job_id"),
    )

    fetch_record_id: Mapped[UUID] = mapped_column(
        ForeignKey("fetch_records.id", ondelete="RESTRICT"), primary_key=True
    )
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="RESTRICT"))
    job_id: Mapped[UUID] = mapped_column(ForeignKey("crawl_jobs.id", ondelete="RESTRICT"))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    detail_url: Mapped[str] = mapped_column(String(4096))
    parser_name: Mapped[str] = mapped_column(String(128))
    outcome: Mapped[str] = mapped_column(String(16))
    property_type: Mapped[str] = mapped_column(String(32))
    fields: Mapped[dict[str, Any]] = mapped_column(JSONB)
    issues: Mapped[list[dict[str, str]]] = mapped_column(JSONB)


class DuplicateDecision(Base):
    __tablename__ = "duplicate_decisions"
    __table_args__ = (
        CheckConstraint("left_id < right_id", name="ordered_duplicate_pair"),
        CheckConstraint(
            "decision IN ('same_property', 'different_property')", name="valid_duplicate_decision"
        ),
        Index("ix_duplicate_decisions_right", "right_id"),
        Index("ix_duplicate_decisions_reviewer", "reviewed_by"),
    )

    left_id: Mapped[UUID] = mapped_column(
        ForeignKey("listings.id", ondelete="RESTRICT"), primary_key=True
    )
    right_id: Mapped[UUID] = mapped_column(
        ForeignKey("listings.id", ondelete="RESTRICT"), primary_key=True
    )
    decision: Mapped[str] = mapped_column(String(24))
    reviewed_by: Mapped[UUID] = mapped_column(ForeignKey("dashboard_users.id", ondelete="RESTRICT"))
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
