from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261029_0006"
down_revision: str | None = "20261029_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "listing_freshness",
        sa.Column("source_id", sa.String(63), nullable=False),
        sa.Column("source_listing_id", sa.String(255), nullable=False),
        sa.Column("scope_key", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64)),
        sa.Column("catalogue_seen_at", sa.DateTime(timezone=True)),
        sa.Column("detail_verified_at", sa.DateTime(timezone=True)),
        sa.Column("missing_since", sa.DateTime(timezone=True)),
        sa.Column("missing_sweeps", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_missing_job_id", sa.Uuid()),
        sa.Column("inactive_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["source_id"], ["sources.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["last_missing_job_id"], ["crawl_jobs.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("source_id", "source_listing_id"),
    )
    op.create_index("ix_listing_freshness_scope", "listing_freshness", ["source_id", "scope_key"])


def downgrade() -> None:
    op.drop_index("ix_listing_freshness_scope", table_name="listing_freshness")
    op.drop_table("listing_freshness")
