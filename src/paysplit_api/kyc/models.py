from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from paysplit_api.auth.models import utc_now
from paysplit_api.database import Base


class KycVerification(Base):
    __tablename__ = "kyc_verifications"
    __table_args__ = (
        CheckConstraint(
            "document_type IN ('bvn', 'nin')",
            name="ck_kyc_verifications_document_type",
        ),
        CheckConstraint(
            "status IN "
            "('in_progress', 'pending_review', 'action_required', 'approved', 'rejected')",
            name="ck_kyc_verifications_status",
        ),
        Index(
            "uq_kyc_verifications_provider_reference",
            "provider_reference",
            unique=True,
            postgresql_where=text("provider_reference IS NOT NULL"),
            sqlite_where=text("provider_reference IS NOT NULL"),
        ),
        Index(
            "uq_kyc_verifications_one_active_per_user",
            "user_id",
            unique=True,
            postgresql_where=text(
                "status IN ('in_progress', 'pending_review', 'action_required')"
            ),
            sqlite_where=text("status IN ('in_progress', 'pending_review', 'action_required')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="dojah")
    document_type: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="in_progress")
    provider_status: Mapped[str | None] = mapped_column(String(32))
    provider_reference: Mapped[str | None] = mapped_column(String(128))
    provider_ucode: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )
