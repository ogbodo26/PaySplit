"""add split rules

Revision ID: 4a82f56c91d3
Revises: f5d21bd18c9a
Create Date: 2026-12-12 19:31:44.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "4a82f56c91d3"
down_revision: str | None = "f5d21bd18c9a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "split_rules",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("destination_type", sa.String(length=16), nullable=False),
        sa.Column("wallet_id", sa.Uuid(), nullable=True),
        sa.Column("beneficiary_id", sa.Uuid(), nullable=True),
        sa.Column("allocation_method", sa.String(length=16), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("percentage", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(destination_type = 'wallet' AND wallet_id IS NOT NULL "
            "AND beneficiary_id IS NULL) OR "
            "(destination_type = 'beneficiary' AND beneficiary_id IS NOT NULL "
            "AND wallet_id IS NULL)",
            name="ck_split_rules_one_destination",
        ),
        sa.CheckConstraint(
            "(allocation_method = 'fixed_amount' AND amount_minor IS NOT NULL "
            "AND amount_minor > 0 AND percentage IS NULL) OR "
            "(allocation_method = 'percentage' AND amount_minor IS NULL "
            "AND percentage IS NOT NULL AND percentage > 0 AND percentage <= 100)",
            name="ck_split_rules_allocation_value",
        ),
        sa.CheckConstraint("priority BETWEEN 1 AND 10", name="ck_split_rules_priority"),
        sa.CheckConstraint(
            "status IN ('draft', 'active', 'paused')",
            name="ck_split_rules_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["wallet_id"], ["wallets.id"]),
        sa.ForeignKeyConstraint(["beneficiary_id"], ["beneficiaries.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_split_rules_wallet",
        "split_rules",
        ["wallet_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
        sqlite_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "uq_split_rules_beneficiary",
        "split_rules",
        ["beneficiary_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
        sqlite_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "ix_split_rules_user_priority",
        "split_rules",
        ["user_id", "priority", "created_at"],
    )
    op.create_index(
        op.f("ix_split_rules_user_id"),
        "split_rules",
        ["user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_split_rules_user_id"), table_name="split_rules")
    op.drop_index("ix_split_rules_user_priority", table_name="split_rules")
    op.drop_index("uq_split_rules_beneficiary", table_name="split_rules")
    op.drop_index("uq_split_rules_wallet", table_name="split_rules")
    op.drop_table("split_rules")
