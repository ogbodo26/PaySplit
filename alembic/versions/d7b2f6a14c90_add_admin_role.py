"""add administrator role

Revision ID: d7b2f6a14c90
Revises: f4a8d1c6b220
Create Date: 2026-12-13 02:15:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d7b2f6a14c90"
down_revision: str | None = "f4a8d1c6b220"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("is_admin", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    admin_count = op.get_bind().execute(
        sa.text("SELECT count(*) FROM users WHERE is_admin = true")
    ).scalar_one()
    if admin_count:
        raise RuntimeError("Cannot downgrade while administrator accounts exist")
    op.drop_column("users", "is_admin")
