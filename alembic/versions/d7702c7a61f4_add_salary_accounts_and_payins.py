"""add salary accounts and confirmed pay-ins

Revision ID: d7702c7a61f4
Revises: b25d21d6a443
Create Date: 2026-12-12 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d7702c7a61f4"
down_revision: str | None = "b25d21d6a443"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "salary_accounts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_customer_code", sa.String(length=64), nullable=False),
        sa.Column("account_number", sa.String(length=32), nullable=False),
        sa.Column("account_name", sa.String(length=128), nullable=False),
        sa.Column("bank_name", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("currency = 'NGN'", name="ck_salary_accounts_currency"),
        sa.CheckConstraint(
            "status IN ('active', 'inactive')",
            name="ck_salary_accounts_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id"),
        sa.UniqueConstraint(
            "provider",
            "provider_customer_code",
            name="uq_salary_accounts_provider_customer",
        ),
        sa.UniqueConstraint(
            "provider",
            "account_number",
            name="uq_salary_accounts_provider_number",
        ),
    )
    op.create_table(
        "salary_payins",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("salary_account_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("provider_reference", sa.String(length=128), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount_minor > 0", name="ck_salary_payins_positive_amount"),
        sa.CheckConstraint("currency = 'NGN'", name="ck_salary_payins_currency"),
        sa.ForeignKeyConstraint(["salary_account_id"], ["salary_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "provider_reference",
            name="uq_salary_payins_provider_reference",
        ),
    )
    op.create_index(
        "ix_salary_payins_account_received",
        "salary_payins",
        ["salary_account_id", "received_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_salary_payins_account_received", table_name="salary_payins")
    op.drop_table("salary_payins")
    op.drop_table("salary_accounts")
