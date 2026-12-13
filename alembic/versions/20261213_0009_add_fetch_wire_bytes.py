from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261213_0009"
down_revision: str | None = "20261029_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("fetch_records", sa.Column("wire_bytes", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("fetch_records", "wire_bytes")