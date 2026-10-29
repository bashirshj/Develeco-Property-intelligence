from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261029_0007"
down_revision = "20261029_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "parse_observations",
        sa.Column("fetch_record_id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.String(63), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("detail_url", sa.String(4096), nullable=False),
        sa.Column("parser_name", sa.String(128), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("property_type", sa.String(32), nullable=False),
        sa.Column("fields", postgresql.JSONB(), nullable=False),
        sa.Column("issues", postgresql.JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("fetch_record_id"),
        sa.ForeignKeyConstraint(["fetch_record_id"], ["fetch_records.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["source_id"], ["sources.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["job_id"], ["crawl_jobs.id"], ondelete="RESTRICT"),
        sa.CheckConstraint(
            "outcome IN ('accepted', 'rejected', 'excluded', 'error')", name="valid_parse_outcome"
        ),
    )
    op.create_index("ix_parse_observations_source_time", "parse_observations", ["source_id", "observed_at"])
    op.create_index("ix_parse_observations_job", "parse_observations", ["job_id"])
    op.create_table(
        "duplicate_decisions",
        sa.Column("left_id", sa.Uuid(), nullable=False),
        sa.Column("right_id", sa.Uuid(), nullable=False),
        sa.Column("decision", sa.String(24), nullable=False),
        sa.Column("reviewed_by", sa.Uuid(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("left_id", "right_id"),
        sa.ForeignKeyConstraint(["left_id"], ["listings.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["right_id"], ["listings.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["dashboard_users.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("left_id < right_id", name="ordered_duplicate_pair"),
        sa.CheckConstraint(
            "decision IN ('same_property', 'different_property')", name="valid_duplicate_decision"
        ),
    )
    op.create_index("ix_duplicate_decisions_right", "duplicate_decisions", ["right_id"])
    op.create_index("ix_duplicate_decisions_reviewer", "duplicate_decisions", ["reviewed_by"])


def downgrade() -> None:
    op.drop_table("duplicate_decisions")
    op.drop_table("parse_observations")
