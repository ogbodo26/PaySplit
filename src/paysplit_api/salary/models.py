from datetime import datetime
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


class SalaryAccount(Base):
    __tablename__ = "salary_accounts"
    __table_args__ = (
        CheckConstraint("currency = 'NGN'", name="ck_salary_accounts_currency"),
        CheckConstraint(
            "status IN ('active', 'inactive')",
            name="ck_salary_accounts_status",
        ),
        UniqueConstraint(
            "provider",
            "provider_customer_code",
            name="uq_salary_accounts_provider_customer",
        ),
        UniqueConstraint(
            "provider",
            "account_number",
            name="uq_salary_accounts_provider_number",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id"),
        unique=True,
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="paystack")
    provider_customer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    account_number: Mapped[str] = mapped_column(String(32), nullable=False)
    account_name: Mapped[str] = mapped_column(String(128), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        onupdate=utc_now,
    )


class SalaryPayin(Base):
    __tablename__ = "salary_payins"
    __table_args__ = (
        CheckConstraint("amount_minor > 0", name="ck_salary_payins_positive_amount"),
        CheckConstraint("currency = 'NGN'", name="ck_salary_payins_currency"),
        UniqueConstraint(
            "provider",
            "provider_reference",
            name="uq_salary_payins_provider_reference",
        ),
        Index(
            "ix_salary_payins_account_received",
            "salary_account_id",
            "received_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    salary_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("salary_accounts.id"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="paystack")
    provider_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
