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


class LedgerAccount(Base):
    __tablename__ = "ledger_accounts"
    __table_args__ = (
        CheckConstraint(
            "account_type IN ('asset', 'liability')",
            name="ck_ledger_accounts_type",
        ),
        CheckConstraint("currency = 'NGN'", name="ck_ledger_accounts_currency"),
        UniqueConstraint("salary_account_id", name="uq_ledger_accounts_salary_account"),
        UniqueConstraint("wallet_id", name="uq_ledger_accounts_wallet"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    account_type: Mapped[str] = mapped_column(String(16), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN")
    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    salary_account_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("salary_accounts.id")
    )
    wallet_id: Mapped[UUID | None] = mapped_column(ForeignKey("wallets.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class LedgerTransaction(Base):
    __tablename__ = "ledger_transactions"
    __table_args__ = (
        CheckConstraint("currency = 'NGN'", name="ck_ledger_transactions_currency"),
        UniqueConstraint("salary_payin_id", name="uq_ledger_transactions_salary_payin"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    salary_payin_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("salary_payins.id"),
        nullable=True,
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN")
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint("side IN ('debit', 'credit')", name="ck_ledger_entries_side"),
        CheckConstraint("amount_minor > 0", name="ck_ledger_entries_positive_amount"),
        Index("ix_ledger_entries_transaction", "ledger_transaction_id"),
        Index("ix_ledger_entries_account", "ledger_account_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    ledger_transaction_id: Mapped[UUID] = mapped_column(
        ForeignKey("ledger_transactions.id"),
        nullable=False,
    )
    ledger_account_id: Mapped[UUID] = mapped_column(
        ForeignKey("ledger_accounts.id"),
        nullable=False,
    )
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
