"""add audit and notifications

Revision ID: f4a8d1c6b220
Revises: e3b17ac492d0
Create Date: 2026-12-14 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f4a8d1c6b220"
down_revision: str | None = "e3b17ac492d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("entity_type", sa.String(length=64), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=True),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(actor_type = 'user' AND actor_user_id IS NOT NULL) OR "
            "(actor_type = 'system' AND actor_user_id IS NULL)",
            name="ck_audit_events_actor",
        ),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_audit_events_user_created",
        "audit_events",
        ["user_id", "created_at"],
    )

    op.create_table(
        "notifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("event_key", sa.String(length=160), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("message", sa.String(length=500), nullable=False),
        sa.Column("is_mandatory", sa.Boolean(), nullable=False),
        sa.Column("deliver_in_app", sa.Boolean(), nullable=False),
        sa.Column("deliver_email", sa.Boolean(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("email_attempt_count", sa.Integer(), nullable=False),
        sa.Column("next_email_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("email_lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("email_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("email_last_error", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "event_type IN "
            "('login_alert', 'verification_result', 'salary_received', "
            "'split_execution_result', 'insufficient_funds', "
            "'beneficiary_transfer_retrying', 'beneficiary_transfer_failed', "
            "'disbursement_receipt')",
            name="ck_notifications_event_type",
        ),
        sa.CheckConstraint(
            "email_attempt_count >= 0",
            name="ck_notifications_email_attempt_count",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "event_key", name="uq_notifications_user_event_key"),
    )
    op.create_index(
        "ix_notifications_user_created",
        "notifications",
        ["user_id", "created_at"],
    )
    op.create_index(
        "ix_notifications_email_outbox",
        "notifications",
        ["deliver_email", "next_email_attempt_at", "email_lease_expires_at"],
    )

    op.create_table(
        "notification_preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("optional_email_enabled", sa.Boolean(), nullable=False),
        sa.Column("optional_in_app_enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("user_id"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    audit_count = bind.execute(sa.text("SELECT count(*) FROM audit_events")).scalar_one()
    notification_count = bind.execute(
        sa.text("SELECT count(*) FROM notifications")
    ).scalar_one()
    preference_count = bind.execute(
        sa.text("SELECT count(*) FROM notification_preferences")
    ).scalar_one()
    if audit_count or notification_count or preference_count:
        raise RuntimeError("Cannot downgrade while audit or notification records exist")

    op.drop_table("notification_preferences")
    op.drop_index("ix_notifications_email_outbox", table_name="notifications")
    op.drop_index("ix_notifications_user_created", table_name="notifications")
    op.drop_table("notifications")
    op.drop_index("ix_audit_events_user_created", table_name="audit_events")
    op.drop_table("audit_events")
