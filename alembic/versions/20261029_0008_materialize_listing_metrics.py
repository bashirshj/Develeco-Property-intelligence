from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261029_0008"
down_revision = "20261029_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("listings", sa.Column("metrics", postgresql.JSONB(), nullable=True))
    op.add_column(
        "listing_observations", sa.Column("metrics", postgresql.JSONB(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("listing_observations", "metrics")
    op.drop_column("listings", "metrics")
