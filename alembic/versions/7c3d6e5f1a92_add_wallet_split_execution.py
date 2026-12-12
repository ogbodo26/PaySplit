"""add wallet split execution

Revision ID: 7c3d6e5f1a92
Revises: 2d54a8b19c70
Create Date: 2026-12-12 19:50:53.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "7c3d6e5f1a92"
down_revision: str | None = "2d54a8b19c70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "split_executions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("salary_payin_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("trigger_type", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("salary_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("starting_available_minor", sa.BigInteger(), nullable=False),
        sa.Column("total_wallet_allocated_minor", sa.BigInteger(), nullable=False),
        sa.Column("total_beneficiary_allocated_minor", sa.BigInteger(), nullable=False),
        sa.Column("remaining_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('completed', 'partially_completed', 'failed')",
            name="ck_split_executions_status",
        ),
        sa.CheckConstraint("currency = 'NGN'", name="ck_split_executions_currency"),
        sa.CheckConstraint("salary_amount_minor > 0", name="ck_split_executions_salary_amount"),
        sa.CheckConstraint(
            "starting_available_minor >= 0",
            name="ck_split_executions_starting_available",
        ),
        sa.CheckConstraint(
            "total_wallet_allocated_minor >= 0",
            name="ck_split_executions_wallet_allocated",
        ),
        sa.CheckConstraint(
            "total_beneficiary_allocated_minor >= 0",
            name="ck_split_executions_beneficiary_allocated",
        ),
        sa.CheckConstraint("remaining_amount_minor >= 0", name="ck_split_executions_remaining"),
        sa.ForeignKeyConstraint(["salary_payin_id"], ["salary_payins.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "salary_payin_id",
            name="uq_split_executions_salary_payin",
        ),
    )
    op.create_index(
        "ix_split_executions_user_created",
        "split_executions",
        ["user_id", "created_at"],
    )
    op.create_index(
        op.f("ix_split_executions_user_id"),
        "split_executions",
        ["user_id"],
        unique=False,
    )
    op.create_table(
        "split_execution_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("rule_id", sa.Uuid(), nullable=False),
        sa.Column("rule_name", sa.String(length=100), nullable=False),
        sa.Column("destination_type", sa.String(length=16), nullable=False),
        sa.Column("wallet_id", sa.Uuid(), nullable=True),
        sa.Column("beneficiary_id", sa.Uuid(), nullable=True),
        sa.Column("destination_name", sa.String(length=100), nullable=False),
        sa.Column("destination_category", sa.String(length=50), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("requested_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("actual_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=40), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column("ledger_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(destination_type = 'wallet' AND wallet_id IS NOT NULL "
            "AND beneficiary_id IS NULL) OR "
            "(destination_type = 'beneficiary' AND beneficiary_id IS NOT NULL "
            "AND wallet_id IS NULL)",
            name="ck_split_execution_items_one_destination",
        ),
        sa.CheckConstraint(
            "status IN ('allocated', 'skipped_insufficient_funds', "
            "'skipped_destination_unavailable', 'skipped_rounded_to_zero', "
            "'skipped_provider_unavailable', 'skipped_financial_eligibility')",
            name="ck_split_execution_items_status",
        ),
        sa.CheckConstraint(
            "requested_amount_minor >= 0",
            name="ck_split_execution_items_requested_amount",
        ),
        sa.CheckConstraint(
            "actual_amount_minor >= 0",
            name="ck_split_execution_items_actual_amount",
        ),
        sa.CheckConstraint(
            "(status = 'allocated' AND actual_amount_minor > 0 "
            "AND ledger_transaction_id IS NOT NULL) OR "
            "(status != 'allocated' AND actual_amount_minor = 0 "
            "AND ledger_transaction_id IS NULL)",
            name="ck_split_execution_items_ledger_posting",
        ),
        sa.ForeignKeyConstraint(["beneficiary_id"], ["beneficiaries.id"]),
        sa.ForeignKeyConstraint(["execution_id"], ["split_executions.id"]),
        sa.ForeignKeyConstraint(["ledger_transaction_id"], ["ledger_transactions.id"]),
        sa.ForeignKeyConstraint(["rule_id"], ["split_rules.id"]),
        sa.ForeignKeyConstraint(["wallet_id"], ["wallets.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("execution_id", "rule_id", name="uq_split_execution_items_rule"),
        sa.UniqueConstraint(
            "ledger_transaction_id",
            name="uq_split_execution_items_ledger_transaction",
        ),
    )
    op.create_index(
        "ix_split_execution_items_execution",
        "split_execution_items",
        ["execution_id", "priority"],
    )
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("ledger_accounts") as batch_op:
            batch_op.add_column(sa.Column("wallet_id", sa.Uuid(), nullable=True))
            batch_op.create_foreign_key(
                "fk_ledger_accounts_wallet_id_wallets",
                "wallets",
                ["wallet_id"],
                ["id"],
            )
            batch_op.create_unique_constraint(
                "uq_ledger_accounts_wallet",
                ["wallet_id"],
            )
        with op.batch_alter_table("ledger_transactions") as batch_op:
            batch_op.alter_column(
                "salary_payin_id",
                existing_type=sa.Uuid(),
                nullable=True,
            )
    else:
        op.add_column("ledger_accounts", sa.Column("wallet_id", sa.Uuid(), nullable=True))
        op.create_foreign_key(
            "fk_ledger_accounts_wallet_id_wallets",
            "ledger_accounts",
            "wallets",
            ["wallet_id"],
            ["id"],
        )
        op.create_unique_constraint(
            "uq_ledger_accounts_wallet",
            "ledger_accounts",
            ["wallet_id"],
        )
        op.alter_column(
            "ledger_transactions",
            "salary_payin_id",
            existing_type=sa.Uuid(),
            nullable=True,
        )


def downgrade() -> None:
    ledger_entries = sa.table(
        "ledger_entries",
        sa.column("ledger_transaction_id", sa.Uuid()),
    )
    ledger_transactions = sa.table(
        "ledger_transactions",
        sa.column("id", sa.Uuid()),
        sa.column("salary_payin_id", sa.Uuid()),
    )
    ledger_accounts = sa.table("ledger_accounts", sa.column("wallet_id", sa.Uuid()))
    op.execute(
        sa.delete(ledger_entries).where(
            ledger_entries.c.ledger_transaction_id.in_(
                sa.select(ledger_transactions.c.id).where(
                    ledger_transactions.c.salary_payin_id.is_(None)
                )
            )
        )
    )
    op.drop_index("ix_split_execution_items_execution", table_name="split_execution_items")
    op.drop_table("split_execution_items")
    op.execute(
        sa.delete(ledger_transactions).where(ledger_transactions.c.salary_payin_id.is_(None))
    )
    op.execute(sa.delete(ledger_accounts).where(ledger_accounts.c.wallet_id.is_not(None)))
    op.drop_index(op.f("ix_split_executions_user_id"), table_name="split_executions")
    op.drop_index("ix_split_executions_user_created", table_name="split_executions")
    op.drop_table("split_executions")
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("ledger_accounts") as batch_op:
            batch_op.drop_constraint("uq_ledger_accounts_wallet", type_="unique")
            batch_op.drop_constraint(
                "fk_ledger_accounts_wallet_id_wallets",
                type_="foreignkey",
            )
            batch_op.drop_column("wallet_id")
        with op.batch_alter_table("ledger_transactions") as batch_op:
            batch_op.alter_column(
                "salary_payin_id",
                existing_type=sa.Uuid(),
                nullable=False,
            )
    else:
        op.drop_constraint(
            "uq_ledger_accounts_wallet",
            "ledger_accounts",
            type_="unique",
        )
        op.drop_constraint(
            "fk_ledger_accounts_wallet_id_wallets",
            "ledger_accounts",
            type_="foreignkey",
        )
        op.drop_column("ledger_accounts", "wallet_id")
        op.alter_column(
            "ledger_transactions",
            "salary_payin_id",
            existing_type=sa.Uuid(),
            nullable=False,
        )
