"""add profile fields and KYC verification

Revision ID: b25d21d6a443
Revises: 80ff3c0b4b36
Create Date: 2026-12-12 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b25d21d6a443"
down_revision: str | None = "80ff3c0b4b36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("country", sa.String(length=2), nullable=True))
    op.add_column("users", sa.Column("phone_number", sa.String(length=20), nullable=True))
    op.create_table(
        "kyc_verifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("document_type", sa.String(length=8), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("provider_status", sa.String(length=32), nullable=True),
        sa.Column("provider_reference", sa.String(length=128), nullable=True),
        sa.Column("provider_ucode", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "document_type IN ('bvn', 'nin')",
            name="ck_kyc_verifications_document_type",
        ),
        sa.CheckConstraint(
            "status IN "
            "('in_progress', 'pending_review', 'action_required', 'approved', 'rejected')",
            name="ck_kyc_verifications_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_kyc_verifications_user_id"),
        "kyc_verifications",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "uq_kyc_verifications_provider_reference",
        "kyc_verifications",
        ["provider_reference"],
        unique=True,
        postgresql_where=sa.text("provider_reference IS NOT NULL"),
        sqlite_where=sa.text("provider_reference IS NOT NULL"),
    )
    op.create_index(
        "uq_kyc_verifications_one_active_per_user",
        "kyc_verifications",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('in_progress', 'pending_review', 'action_required')"
        ),
        sqlite_where=sa.text("status IN ('in_progress', 'pending_review', 'action_required')"),
    )


def downgrade() -> None:
    op.drop_index("uq_kyc_verifications_one_active_per_user", table_name="kyc_verifications")
    op.drop_index("uq_kyc_verifications_provider_reference", table_name="kyc_verifications")
    op.drop_index(op.f("ix_kyc_verifications_user_id"), table_name="kyc_verifications")
    op.drop_table("kyc_verifications")
    op.drop_column("users", "phone_number")
    op.drop_column("users", "country")
