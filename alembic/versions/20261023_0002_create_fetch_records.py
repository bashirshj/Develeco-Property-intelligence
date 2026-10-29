from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261023_0002"
down_revision: str | None = "20261023_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "fetch_records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.String(length=63), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("work_item_id", sa.String(length=64), nullable=False),
        sa.Column("requested_url", sa.String(length=4096), nullable=False),
        sa.Column("final_url", sa.String(length=4096), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("redirect_chain", postgresql.JSONB(), nullable=False),
        sa.Column("status_code", sa.SmallInteger(), nullable=True),
        sa.Column("content_type", sa.String(length=255), nullable=True),
        sa.Column("content_sha256", sa.String(length=64), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("stored_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("raw_object_reference", sa.String(length=2048), nullable=True),
        sa.Column("error_type", sa.String(length=128), nullable=True),
        sa.Column("error_detail", sa.String(length=2000), nullable=True),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["crawl_jobs.id"],
            name="fk_fetch_records_job_id_crawl_jobs",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name="fk_fetch_records_source_id_sources",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_fetch_records"),
    )
    op.create_index("ix_fetch_records_job_item", "fetch_records", ["job_id", "work_item_id"])
    op.create_index(
        "ix_fetch_records_source_fetched",
        "fetch_records",
        ["source_id", "fetched_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_fetch_records_source_fetched", table_name="fetch_records")
    op.drop_index("ix_fetch_records_job_item", table_name="fetch_records")
    op.drop_table("fetch_records")
