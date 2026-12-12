from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from paysplit_api.auth.models import utc_now
from paysplit_api.database import Base

BeneficiaryTransferStatus = Literal[
    "queued",
    "submitted",
    "succeeded",
    "failed",
    "reversed",
]


class BeneficiaryTransfer(Base):
    __tablename__ = "beneficiary_transfers"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'submitted', 'succeeded', 'failed', 'reversed')",
            name="ck_beneficiary_transfers_status",
        ),
        CheckConstraint("amount_minor > 0", name="ck_beneficiary_transfers_amount"),
        CheckConstraint("attempt_count >= 0", name="ck_beneficiary_transfers_attempts"),
        UniqueConstraint("execution_item_id", name="uq_beneficiary_transfers_item"),
        UniqueConstraint("reference", name="uq_beneficiary_transfers_reference"),
        Index(
            "ix_beneficiary_transfers_outbox",
            "status",
            "next_attempt_at",
            "lease_expires_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    execution_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("split_execution_items.id"),
        nullable=False,
    )
    reference: Mapped[str] = mapped_column(String(100), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[BeneficiaryTransferStatus] = mapped_column(String(16), nullable=False)
    bank_code_snapshot: Mapped[str | None] = mapped_column(String(3))
    account_number_snapshot: Mapped[str | None] = mapped_column(String(10))
    attempt_count: Mapped[int] = mapped_column(nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_recipient_code: Mapped[str | None] = mapped_column(String(100))
    provider_transfer_code: Mapped[str | None] = mapped_column(String(100))
    failure_reason: Mapped[str | None] = mapped_column(String(64))
    settlement_ledger_transaction_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("ledger_transactions.id")
    )
    release_ledger_transaction_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("ledger_transactions.id")
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )
