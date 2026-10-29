from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261029_0005"
down_revision: str | None = "20261029_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dashboard_users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("password_hash", sa.String(length=512), nullable=False),
        sa.Column("is_admin", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dashboard_users")),
    )
    op.create_index(op.f("ix_dashboard_users_email"), "dashboard_users", ["email"], unique=True)


def downgrade() -> None:
    op.drop_index(op.f("ix_dashboard_users_email"), table_name="dashboard_users")
    op.drop_table("dashboard_users")
