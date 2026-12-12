from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.salary.models import SalaryAccount, SalaryPayin

PAYSTACK_CLEARING_ACCOUNT_CODE = "provider:paystack:clearing:NGN"


def post_salary_payin(db: Session, payin: SalaryPayin) -> LedgerTransaction:
    existing = db.scalar(
        select(LedgerTransaction).where(
            LedgerTransaction.salary_payin_id == payin.id,
        )
    )
    if existing is not None:
        return existing

    salary_account = db.get(SalaryAccount, payin.salary_account_id)
    if salary_account is None:
        raise RuntimeError("Salary pay-in references a missing salary account")

    provider_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.code == PAYSTACK_CLEARING_ACCOUNT_CODE,
        )
    )
    if provider_account is None:
        provider_account = LedgerAccount(
            code=PAYSTACK_CLEARING_ACCOUNT_CODE,
            account_type="asset",
            currency=payin.currency,
        )
        db.add(provider_account)
        db.flush()
    elif provider_account.account_type != "asset" or provider_account.currency != payin.currency:
        raise RuntimeError("Paystack clearing ledger account has an invalid configuration")

    user_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.salary_account_id == salary_account.id,
        )
    )
    if user_account is None:
        user_account = LedgerAccount(
            code=f"salary:{salary_account.id}:NGN",
            account_type="liability",
            currency=payin.currency,
            user_id=salary_account.user_id,
            salary_account_id=salary_account.id,
        )
        db.add(user_account)
        db.flush()
    elif (
        user_account.account_type != "liability"
        or user_account.user_id != salary_account.user_id
        or user_account.currency != payin.currency
    ):
        raise RuntimeError("Salary ledger account has an invalid configuration")

    transaction = LedgerTransaction(
        salary_payin_id=payin.id,
        currency=payin.currency,
        posted_at=payin.received_at,
    )
    db.add(transaction)
    db.flush()

    entries = [
        LedgerEntry(
            ledger_transaction_id=transaction.id,
            ledger_account_id=provider_account.id,
            side="debit",
            amount_minor=payin.amount_minor,
        ),
        LedgerEntry(
            ledger_transaction_id=transaction.id,
            ledger_account_id=user_account.id,
            side="credit",
            amount_minor=payin.amount_minor,
        ),
    ]
    debit_total = sum(entry.amount_minor for entry in entries if entry.side == "debit")
    credit_total = sum(entry.amount_minor for entry in entries if entry.side == "credit")
    if debit_total != credit_total:
        raise RuntimeError("Ledger transaction is not balanced")

    db.add_all(entries)
    return transaction
