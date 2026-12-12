"""add beneficiary transfer outbox

Revision ID: a6c9142f3b80
Revises: 7c3d6e5f1a92
Create Date: 2026-12-12 20:05:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a6c9142f3b80"
down_revision: str | None = "7c3d6e5f1a92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


EXECUTION_STATUS_CHECK = "ck_split_executions_status"
ITEM_STATUS_CHECK = "ck_split_execution_items_status"
ITEM_LEDGER_CHECK = "ck_split_execution_items_ledger_posting"


def _update_check_constraints(*, downgrade: bool) -> None:
    if downgrade:
        execution_status = "status IN ('completed', 'partially_completed', 'failed')"
        item_status = (
            "status IN ('allocated', 'skipped_insufficient_funds', "
            "'skipped_destination_unavailable', 'skipped_rounded_to_zero', "
            "'skipped_provider_unavailable', 'skipped_financial_eligibility')"
        )
        item_ledger = (
            "(status = 'allocated' AND actual_amount_minor > 0 "
            "AND ledger_transaction_id IS NOT NULL) OR "
            "(status != 'allocated' AND actual_amount_minor = 0 "
            "AND ledger_transaction_id IS NULL)"
        )
    else:
        execution_status = "status IN ('pending', 'completed', 'partially_completed', 'failed')"
        item_status = (
            "status IN ('allocated', 'transfer_queued', 'transfer_submitted', "
            "'transferred', 'transfer_failed', 'transfer_reversed', "
            "'skipped_insufficient_funds', 'skipped_destination_unavailable', "
            "'skipped_rounded_to_zero', 'skipped_provider_unavailable', "
            "'skipped_financial_eligibility')"
        )
        item_ledger = (
            "(status IN ('allocated', 'transfer_queued', 'transfer_submitted', "
            "'transferred') AND actual_amount_minor > 0 "
            "AND ledger_transaction_id IS NOT NULL) OR "
            "(status IN ('transfer_failed', 'transfer_reversed') "
            "AND actual_amount_minor = 0 AND ledger_transaction_id IS NOT NULL) OR "
            "(status NOT IN ('allocated', 'transfer_queued', 'transfer_submitted', "
            "'transferred', 'transfer_failed', 'transfer_reversed') "
            "AND actual_amount_minor = 0 AND ledger_transaction_id IS NULL)"
        )

    with op.batch_alter_table("split_executions") as batch_op:
        batch_op.drop_constraint(EXECUTION_STATUS_CHECK, type_="check")
        batch_op.create_check_constraint(EXECUTION_STATUS_CHECK, execution_status)
    with op.batch_alter_table("split_execution_items") as batch_op:
        batch_op.drop_constraint(ITEM_STATUS_CHECK, type_="check")
        batch_op.drop_constraint(ITEM_LEDGER_CHECK, type_="check")
        batch_op.create_check_constraint(ITEM_STATUS_CHECK, item_status)
        batch_op.create_check_constraint(ITEM_LEDGER_CHECK, item_ledger)


def upgrade() -> None:
    op.create_table(
        "beneficiary_transfers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_item_id", sa.Uuid(), nullable=False),
        sa.Column("reference", sa.String(length=100), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("bank_code_snapshot", sa.String(length=3), nullable=True),
        sa.Column("account_number_snapshot", sa.String(length=10), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_recipient_code", sa.String(length=100), nullable=True),
        sa.Column("provider_transfer_code", sa.String(length=100), nullable=True),
        sa.Column("failure_reason", sa.String(length=64), nullable=True),
        sa.Column("settlement_ledger_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("release_ledger_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('queued', 'submitted', 'succeeded', 'failed', 'reversed')",
            name="ck_beneficiary_transfers_status",
        ),
        sa.CheckConstraint("amount_minor > 0", name="ck_beneficiary_transfers_amount"),
        sa.CheckConstraint("attempt_count >= 0", name="ck_beneficiary_transfers_attempts"),
        sa.ForeignKeyConstraint(
            ["execution_item_id"],
            ["split_execution_items.id"],
        ),
        sa.ForeignKeyConstraint(
            ["release_ledger_transaction_id"],
            ["ledger_transactions.id"],
        ),
        sa.ForeignKeyConstraint(
            ["settlement_ledger_transaction_id"],
            ["ledger_transactions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("execution_item_id", name="uq_beneficiary_transfers_item"),
        sa.UniqueConstraint("reference", name="uq_beneficiary_transfers_reference"),
    )
    op.create_index(
        "ix_beneficiary_transfers_outbox",
        "beneficiary_transfers",
        ["status", "next_attempt_at", "lease_expires_at"],
    )
    _update_check_constraints(downgrade=False)


def downgrade() -> None:
    bind = op.get_bind()
    transfer_count = bind.execute(
        sa.text("SELECT count(*) FROM beneficiary_transfers")
    ).scalar_one()
    if transfer_count:
        raise RuntimeError("Cannot downgrade while beneficiary transfer records exist")
    pending_count = bind.execute(
        sa.text(
            "SELECT count(*) FROM split_execution_items "
            "WHERE status IN ('transfer_queued', 'transfer_submitted', 'transferred', "
            "'transfer_failed', 'transfer_reversed')"
        )
    ).scalar_one()
    if pending_count:
        raise RuntimeError("Cannot downgrade while beneficiary transfer outcomes exist")
    op.drop_index("ix_beneficiary_transfers_outbox", table_name="beneficiary_transfers")
    op.drop_table("beneficiary_transfers")
    _update_check_constraints(downgrade=True)
