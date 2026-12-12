"""add ledger for salary pay-ins

Revision ID: 2d54a8b19c70
Revises: 4a82f56c91d3
Create Date: 2026-12-12 19:45:17.000000

"""

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid5

import sqlalchemy as sa

from alembic import op

revision: str = "2d54a8b19c70"
down_revision: str | None = "4a82f56c91d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SYSTEM_ACCOUNT_ID = UUID("81c055e5-61f0-4ed0-b32c-39d7fa2d5a74")


def upgrade() -> None:
    op.create_table(
        "ledger_accounts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=100), nullable=False),
        sa.Column("account_type", sa.String(length=16), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("salary_account_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "account_type IN ('asset', 'liability')",
            name="ck_ledger_accounts_type",
        ),
        sa.CheckConstraint("currency = 'NGN'", name="ck_ledger_accounts_currency"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["salary_account_id"], ["salary_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code"),
        sa.UniqueConstraint(
            "salary_account_id",
            name="uq_ledger_accounts_salary_account",
        ),
    )
    op.create_table(
        "ledger_transactions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("salary_payin_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("currency = 'NGN'", name="ck_ledger_transactions_currency"),
        sa.ForeignKeyConstraint(["salary_payin_id"], ["salary_payins.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "salary_payin_id",
            name="uq_ledger_transactions_salary_payin",
        ),
    )
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ledger_transaction_id", sa.Uuid(), nullable=False),
        sa.Column("ledger_account_id", sa.Uuid(), nullable=False),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("side IN ('debit', 'credit')", name="ck_ledger_entries_side"),
        sa.CheckConstraint(
            "amount_minor > 0",
            name="ck_ledger_entries_positive_amount",
        ),
        sa.ForeignKeyConstraint(["ledger_account_id"], ["ledger_accounts.id"]),
        sa.ForeignKeyConstraint(["ledger_transaction_id"], ["ledger_transactions.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_ledger_entries_transaction",
        "ledger_entries",
        ["ledger_transaction_id"],
    )
    op.create_index("ix_ledger_entries_account", "ledger_entries", ["ledger_account_id"])

    if op.get_context().as_sql:
        op.execute(
            sa.text(
                "INSERT INTO ledger_accounts "
                "(id, code, account_type, currency, user_id, salary_account_id, created_at) "
                f"VALUES ('{SYSTEM_ACCOUNT_ID}', 'provider:paystack:clearing:NGN', "
                "'asset', 'NGN', NULL, NULL, CURRENT_TIMESTAMP)"
            )
        )
        op.execute(
            sa.text(
                "INSERT INTO ledger_accounts "
                "(id, code, account_type, currency, user_id, salary_account_id, created_at) "
                "SELECT md5('salary-ledger:' || id::text)::uuid, "
                "'salary:' || id::text || ':NGN', 'liability', 'NGN', user_id, id, "
                "CURRENT_TIMESTAMP FROM salary_accounts"
            )
        )
        op.execute(
            sa.text(
                "INSERT INTO ledger_transactions "
                "(id, salary_payin_id, currency, posted_at, created_at) "
                "SELECT md5('salary-payin-ledger:' || id::text)::uuid, id, currency, "
                "received_at, received_at FROM salary_payins"
            )
        )
        op.execute(
            sa.text(
                "INSERT INTO ledger_entries "
                "(id, ledger_transaction_id, ledger_account_id, side, amount_minor, created_at) "
                "SELECT md5('salary-payin-debit:' || payin.id::text)::uuid, "
                "ledger_tx.id, provider.id, 'debit', payin.amount_minor, payin.received_at "
                "FROM salary_payins AS payin "
                "JOIN ledger_transactions AS ledger_tx "
                "ON ledger_tx.salary_payin_id = payin.id "
                "CROSS JOIN ledger_accounts AS provider "
                "WHERE provider.code = 'provider:paystack:clearing:NGN' "
                "UNION ALL "
                "SELECT md5('salary-payin-credit:' || payin.id::text)::uuid, "
                "ledger_tx.id, salary.id, 'credit', payin.amount_minor, payin.received_at "
                "FROM salary_payins AS payin "
                "JOIN ledger_transactions AS ledger_tx "
                "ON ledger_tx.salary_payin_id = payin.id "
                "JOIN ledger_accounts AS salary "
                "ON salary.salary_account_id = payin.salary_account_id"
            )
        )
        return

    bind = op.get_bind()
    accounts = sa.table(
        "ledger_accounts",
        sa.column("id", sa.Uuid()),
        sa.column("code", sa.String()),
        sa.column("account_type", sa.String()),
        sa.column("currency", sa.String()),
        sa.column("user_id", sa.Uuid()),
        sa.column("salary_account_id", sa.Uuid()),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    transactions = sa.table(
        "ledger_transactions",
        sa.column("id", sa.Uuid()),
        sa.column("salary_payin_id", sa.Uuid()),
        sa.column("currency", sa.String()),
        sa.column("posted_at", sa.DateTime(timezone=True)),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    entries = sa.table(
        "ledger_entries",
        sa.column("id", sa.Uuid()),
        sa.column("ledger_transaction_id", sa.Uuid()),
        sa.column("ledger_account_id", sa.Uuid()),
        sa.column("side", sa.String()),
        sa.column("amount_minor", sa.BigInteger()),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    salary_accounts = sa.table(
        "salary_accounts",
        sa.column("id", sa.Uuid()),
        sa.column("user_id", sa.Uuid()),
    )
    salary_payins = sa.table(
        "salary_payins",
        sa.column("id", sa.Uuid()),
        sa.column("salary_account_id", sa.Uuid()),
        sa.column("amount_minor", sa.BigInteger()),
        sa.column("currency", sa.String()),
        sa.column("received_at", sa.DateTime(timezone=True)),
    )

    migration_time = datetime.now(UTC)
    bind.execute(
        accounts.insert().values(
            id=SYSTEM_ACCOUNT_ID,
            code="provider:paystack:clearing:NGN",
            account_type="asset",
            currency="NGN",
            user_id=None,
            salary_account_id=None,
            created_at=migration_time,
        )
    )
    account_ids: dict[UUID, UUID] = {}
    account_rows = []
    for salary_account in bind.execute(
        sa.select(salary_accounts.c.id, salary_accounts.c.user_id)
    ):
        ledger_account_id = uuid5(SYSTEM_ACCOUNT_ID, f"salary:{salary_account.id}")
        account_ids[salary_account.id] = ledger_account_id
        account_rows.append(
            {
                "id": ledger_account_id,
                "code": f"salary:{salary_account.id}:NGN",
                "account_type": "liability",
                "currency": "NGN",
                "user_id": salary_account.user_id,
                "salary_account_id": salary_account.id,
                "created_at": migration_time,
            }
        )
    if account_rows:
        bind.execute(accounts.insert(), account_rows)

    transaction_rows = []
    entry_rows = []
    for payin in bind.execute(
        sa.select(
            salary_payins.c.id,
            salary_payins.c.salary_account_id,
            salary_payins.c.amount_minor,
            salary_payins.c.currency,
            salary_payins.c.received_at,
        )
    ):
        transaction_id = uuid5(SYSTEM_ACCOUNT_ID, f"payin:{payin.id}")
        transaction_rows.append(
            {
                "id": transaction_id,
                "salary_payin_id": payin.id,
                "currency": payin.currency,
                "posted_at": payin.received_at,
                "created_at": payin.received_at,
            }
        )
        for account_id, side in (
            (SYSTEM_ACCOUNT_ID, "debit"),
            (account_ids[payin.salary_account_id], "credit"),
        ):
            entry_rows.append(
                {
                    "id": uuid5(SYSTEM_ACCOUNT_ID, f"payin:{payin.id}:{side}"),
                    "ledger_transaction_id": transaction_id,
                    "ledger_account_id": account_id,
                    "side": side,
                    "amount_minor": payin.amount_minor,
                    "created_at": payin.received_at,
                }
            )
    if transaction_rows:
        bind.execute(transactions.insert(), transaction_rows)
        bind.execute(entries.insert(), entry_rows)


def downgrade() -> None:
    op.drop_index("ix_ledger_entries_account", table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_transaction", table_name="ledger_entries")
    op.drop_table("ledger_entries")
    op.drop_table("ledger_transactions")
    op.drop_table("ledger_accounts")
