"""add manual split execution

Revision ID: e3b17ac492d0
Revises: a6c9142f3b80
Create Date: 2026-12-13 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e3b17ac492d0"
down_revision: str | None = "a6c9142f3b80"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("split_executions") as batch_op:
        batch_op.alter_column(
            "salary_payin_id",
            existing_type=sa.Uuid(),
            nullable=True,
        )
        batch_op.add_column(sa.Column("idempotency_key", sa.String(length=128)))
        batch_op.create_check_constraint(
            "ck_split_executions_trigger_source",
            "(trigger_type = 'automatic' AND salary_payin_id IS NOT NULL "
            "AND idempotency_key IS NULL) OR "
            "(trigger_type = 'manual' AND salary_payin_id IS NULL "
            "AND idempotency_key IS NOT NULL)",
        )
        batch_op.create_unique_constraint(
            "uq_split_executions_user_idempotency",
            ["user_id", "idempotency_key"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    manual_execution_count = bind.execute(
        sa.text(
            "SELECT count(*) FROM split_executions "
            "WHERE salary_payin_id IS NULL OR trigger_type = 'manual'"
        )
    ).scalar_one()
    if manual_execution_count:
        raise RuntimeError("Cannot downgrade while manual split executions exist")

    with op.batch_alter_table("split_executions") as batch_op:
        batch_op.drop_constraint("uq_split_executions_user_idempotency", type_="unique")
        batch_op.drop_constraint("ck_split_executions_trigger_source", type_="check")
        batch_op.drop_column("idempotency_key")
        batch_op.alter_column(
            "salary_payin_id",
            existing_type=sa.Uuid(),
            nullable=False,
        )
