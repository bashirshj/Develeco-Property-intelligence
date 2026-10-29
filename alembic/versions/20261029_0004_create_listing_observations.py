from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261029_0004"
down_revision: str | None = "20261023_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "listing_observations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("listing_id", sa.Uuid(), nullable=False),
        sa.Column("fetch_record_id", sa.Uuid(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["listing_id"],
            ["listings.id"],
            name="fk_listing_observations_listing_id_listings",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["fetch_record_id"],
            ["fetch_records.id"],
            name="fk_listing_observations_fetch_record_id_fetch_records",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_listing_observations"),
        sa.UniqueConstraint("fetch_record_id", name="uq_listing_observations_fetch_record_id"),
    )
    op.create_index("ix_listing_observations_listing_id", "listing_observations", ["listing_id"])
    op.create_index("ix_listing_observations_observed_at", "listing_observations", ["observed_at"])


def downgrade() -> None:
    op.drop_index("ix_listing_observations_observed_at", table_name="listing_observations")
    op.drop_index("ix_listing_observations_listing_id", table_name="listing_observations")
    op.drop_table("listing_observations")
