from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from paysplit_api.auth.models import utc_now
from paysplit_api.database import Base

DestinationType = Literal["wallet", "beneficiary"]
AllocationMethod = Literal["fixed_amount", "percentage"]
RuleStatus = Literal["draft", "active", "paused"]


class SplitRule(Base):
    __tablename__ = "split_rules"
    __table_args__ = (
        CheckConstraint(
            "(destination_type = 'wallet' AND wallet_id IS NOT NULL "
            "AND beneficiary_id IS NULL) OR "
            "(destination_type = 'beneficiary' AND beneficiary_id IS NOT NULL "
            "AND wallet_id IS NULL)",
            name="ck_split_rules_one_destination",
        ),
        CheckConstraint(
            "(allocation_method = 'fixed_amount' AND amount_minor IS NOT NULL "
            "AND amount_minor > 0 AND percentage IS NULL) OR "
            "(allocation_method = 'percentage' AND amount_minor IS NULL "
            "AND percentage IS NOT NULL AND percentage > 0 AND percentage <= 100)",
            name="ck_split_rules_allocation_value",
        ),
        CheckConstraint("priority BETWEEN 1 AND 10", name="ck_split_rules_priority"),
        CheckConstraint(
            "status IN ('draft', 'active', 'paused')",
            name="ck_split_rules_status",
        ),
        Index(
            "uq_split_rules_wallet",
            "wallet_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
        Index(
            "uq_split_rules_beneficiary",
            "beneficiary_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
        Index("ix_split_rules_user_priority", "user_id", "priority", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    destination_type: Mapped[DestinationType] = mapped_column(String(16), nullable=False)
    wallet_id: Mapped[UUID | None] = mapped_column(ForeignKey("wallets.id"))
    beneficiary_id: Mapped[UUID | None] = mapped_column(ForeignKey("beneficiaries.id"))
    allocation_method: Mapped[AllocationMethod] = mapped_column(String(16), nullable=False)
    amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    percentage: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    priority: Mapped[int] = mapped_column(nullable=False)
    status: Mapped[RuleStatus] = mapped_column(String(16), nullable=False, default="draft")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )
