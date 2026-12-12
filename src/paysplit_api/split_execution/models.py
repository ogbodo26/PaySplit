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

ExecutionStatus = Literal["pending", "completed", "partially_completed", "failed"]
ExecutionItemStatus = Literal[
    "allocated",
    "transfer_queued",
    "transfer_submitted",
    "transferred",
    "transfer_failed",
    "transfer_reversed",
    "skipped_insufficient_funds",
    "skipped_destination_unavailable",
    "skipped_rounded_to_zero",
    "skipped_provider_unavailable",
    "skipped_financial_eligibility",
]


class SplitExecution(Base):
    __tablename__ = "split_executions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'completed', 'partially_completed', 'failed')",
            name="ck_split_executions_status",
        ),
        CheckConstraint(
            "(trigger_type = 'automatic' AND salary_payin_id IS NOT NULL "
            "AND idempotency_key IS NULL) OR "
            "(trigger_type = 'manual' AND salary_payin_id IS NULL "
            "AND idempotency_key IS NOT NULL)",
            name="ck_split_executions_trigger_source",
        ),
        CheckConstraint("currency = 'NGN'", name="ck_split_executions_currency"),
        CheckConstraint("salary_amount_minor > 0", name="ck_split_executions_salary_amount"),
        CheckConstraint(
            "starting_available_minor >= 0",
            name="ck_split_executions_starting_available",
        ),
        CheckConstraint(
            "total_wallet_allocated_minor >= 0",
            name="ck_split_executions_wallet_allocated",
        ),
        CheckConstraint(
            "total_beneficiary_allocated_minor >= 0",
            name="ck_split_executions_beneficiary_allocated",
        ),
        CheckConstraint("remaining_amount_minor >= 0", name="ck_split_executions_remaining"),
        UniqueConstraint("salary_payin_id", name="uq_split_executions_salary_payin"),
        UniqueConstraint(
            "user_id",
            "idempotency_key",
            name="uq_split_executions_user_idempotency",
        ),
        Index("ix_split_executions_user_created", "user_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    salary_payin_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("salary_payins.id"),
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN")
    trigger_type: Mapped[Literal["automatic", "manual"]] = mapped_column(
        String(16),
        nullable=False,
        default="automatic",
    )
    status: Mapped[ExecutionStatus] = mapped_column(String(24), nullable=False)
    salary_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    starting_available_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_wallet_allocated_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_beneficiary_allocated_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    remaining_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SplitExecutionItem(Base):
    __tablename__ = "split_execution_items"
    __table_args__ = (
        CheckConstraint(
            "(destination_type = 'wallet' AND wallet_id IS NOT NULL "
            "AND beneficiary_id IS NULL) OR "
            "(destination_type = 'beneficiary' AND beneficiary_id IS NOT NULL "
            "AND wallet_id IS NULL)",
            name="ck_split_execution_items_one_destination",
        ),
        CheckConstraint(
            "status IN ('allocated', 'transfer_queued', 'transfer_submitted', "
            "'transferred', 'transfer_failed', 'transfer_reversed', "
            "'skipped_insufficient_funds', "
            "'skipped_destination_unavailable', 'skipped_rounded_to_zero', "
            "'skipped_provider_unavailable', 'skipped_financial_eligibility')",
            name="ck_split_execution_items_status",
        ),
        CheckConstraint(
            "requested_amount_minor >= 0",
            name="ck_split_execution_items_requested_amount",
        ),
        CheckConstraint(
            "actual_amount_minor >= 0",
            name="ck_split_execution_items_actual_amount",
        ),
        CheckConstraint(
            "(status IN ('allocated', 'transfer_queued', 'transfer_submitted', "
            "'transferred') AND actual_amount_minor > 0 "
            "AND ledger_transaction_id IS NOT NULL) OR "
            "(status IN ('transfer_failed', 'transfer_reversed') "
            "AND actual_amount_minor = 0 AND ledger_transaction_id IS NOT NULL) OR "
            "(status NOT IN ('allocated', 'transfer_queued', 'transfer_submitted', "
            "'transferred', 'transfer_failed', 'transfer_reversed') "
            "AND actual_amount_minor = 0 AND ledger_transaction_id IS NULL)",
            name="ck_split_execution_items_ledger_posting",
        ),
        UniqueConstraint("execution_id", "rule_id", name="uq_split_execution_items_rule"),
        UniqueConstraint(
            "ledger_transaction_id",
            name="uq_split_execution_items_ledger_transaction",
        ),
        Index("ix_split_execution_items_execution", "execution_id", "priority"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    execution_id: Mapped[UUID] = mapped_column(
        ForeignKey("split_executions.id"),
        nullable=False,
    )
    rule_id: Mapped[UUID] = mapped_column(ForeignKey("split_rules.id"), nullable=False)
    rule_name: Mapped[str] = mapped_column(String(100), nullable=False)
    destination_type: Mapped[str] = mapped_column(String(16), nullable=False)
    wallet_id: Mapped[UUID | None] = mapped_column(ForeignKey("wallets.id"))
    beneficiary_id: Mapped[UUID | None] = mapped_column(ForeignKey("beneficiaries.id"))
    destination_name: Mapped[str] = mapped_column(String(100), nullable=False)
    destination_category: Mapped[str] = mapped_column(String(50), nullable=False)
    priority: Mapped[int] = mapped_column(nullable=False)
    requested_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    actual_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[ExecutionItemStatus] = mapped_column(String(40), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(64))
    ledger_transaction_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("ledger_transactions.id")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
