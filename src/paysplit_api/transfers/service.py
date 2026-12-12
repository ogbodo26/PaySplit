import logging
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from paysplit_api.audit.service import record_audit_event
from paysplit_api.auth.models import utc_now
from paysplit_api.destinations.models import Beneficiary
from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.ledger.service import PAYSTACK_CLEARING_ACCOUNT_CODE
from paysplit_api.notifications.service import (
    enqueue_split_execution_result,
    enqueue_transfer_result,
    enqueue_transfer_retry_alert,
)
from paysplit_api.salary.models import SalaryAccount
from paysplit_api.salary.providers.paystack import (
    PaystackNotConfigured,
    PaystackRequestRejected,
    PaystackResponseError,
    PaystackUnavailable,
)
from paysplit_api.split_execution.models import SplitExecution, SplitExecutionItem
from paysplit_api.transfers.models import BeneficiaryTransfer
from paysplit_api.transfers.providers.base import ProviderTransferStatus, TransferProvider

logger = logging.getLogger(__name__)
TRANSFER_HOLD_ACCOUNT_PREFIX = "beneficiary-transfer-hold"
TRANSFER_LEASE_SECONDS = 120
MAX_RETRY_SECONDS = 600


def queue_beneficiary_transfer(
    db: Session,
    *,
    user_id: UUID,
    item: SplitExecutionItem,
    beneficiary: Beneficiary,
    salary_ledger_account: LedgerAccount,
    amount_minor: int,
) -> BeneficiaryTransfer:
    if amount_minor <= 0 or salary_ledger_account.account_type != "liability":
        raise RuntimeError("Beneficiary transfer reservation has an invalid amount or account")
    if item.id is None:
        item.id = uuid4()
    hold_account = _get_or_create_hold_account(db, user_id)
    reservation = _post_ledger_transaction(
        db,
        currency=salary_ledger_account.currency,
        entries=[
            (salary_ledger_account, "debit", amount_minor),
            (hold_account, "credit", amount_minor),
        ],
    )
    item.status = "transfer_queued"
    item.actual_amount_minor = amount_minor
    item.ledger_transaction_id = reservation.id
    transfer = BeneficiaryTransfer(
        execution_item_id=item.id,
        reference=f"ps-{item.id.hex}",
        amount_minor=amount_minor,
        status="queued",
        bank_code_snapshot=beneficiary.bank_code,
        account_number_snapshot=beneficiary.account_number,
        attempt_count=0,
        next_attempt_at=utc_now(),
    )
    db.add(transfer)
    return transfer


def process_next_transfer(
    session_factory: sessionmaker[Session],
    provider: TransferProvider,
) -> bool:
    transfer_id = _claim_next_transfer(session_factory)
    if transfer_id is None:
        return False

    with session_factory() as db:
        transfer = db.scalar(
            select(BeneficiaryTransfer)
            .where(BeneficiaryTransfer.id == transfer_id)
            .with_for_update()
        )
        if transfer is None:
            raise RuntimeError("Claimed beneficiary transfer no longer exists")
        status = transfer.status
        if status not in ("queued", "submitted"):
            return True
        reference = transfer.reference
        recipient_code = transfer.provider_recipient_code
        item = db.get(SplitExecutionItem, transfer.execution_item_id)
        if item is None or item.beneficiary_id is None:
            raise RuntimeError("Beneficiary transfer has no execution destination")
        destination_name = item.destination_name
        bank_code = transfer.bank_code_snapshot
        account_number = transfer.account_number_snapshot
        amount_minor = transfer.amount_minor
        db.commit()

    try:
        result = provider.verify_transfer(reference)
        if result is None:
            if status == "submitted":
                _retry_transfer(session_factory, transfer_id)
                return True
            if recipient_code is None:
                if bank_code is None or account_number is None:
                    raise RuntimeError("Queued transfer is missing its bank-account snapshot")
                recipient_code = provider.create_transfer_recipient(
                    name=destination_name,
                    bank_code=bank_code,
                    account_number=account_number,
                )
                _save_recipient_code(session_factory, transfer_id, recipient_code)
            result = provider.initiate_transfer(
                amount_minor=amount_minor,
                recipient_code=recipient_code,
                reference=reference,
                reason="PaySplit beneficiary allocation",
            )
        _apply_provider_status(session_factory, transfer_id, result.status, result.transfer_code)
    except (PaystackNotConfigured, PaystackUnavailable) as exc:
        logger.warning(
            "Paystack transfer %s deferred after %s",
            reference,
            type(exc).__name__,
        )
        _retry_transfer(session_factory, transfer_id)
    except PaystackRequestRejected as exc:
        logger.warning(
            "Paystack transfer %s rejected with %s",
            reference,
            type(exc).__name__,
        )
        try:
            recovered = provider.verify_transfer(reference)
        except (PaystackNotConfigured, PaystackUnavailable, PaystackResponseError):
            _retry_transfer(session_factory, transfer_id)
        else:
            if recovered is not None:
                _apply_provider_status(
                    session_factory,
                    transfer_id,
                    recovered.status,
                    recovered.transfer_code,
                )
            elif status == "submitted":
                _retry_transfer(session_factory, transfer_id)
            else:
                _apply_provider_status(
                    session_factory,
                    transfer_id,
                    "failed",
                    failure_reason="provider_rejected_transfer",
                )
    except PaystackResponseError:
        logger.warning(
            "Paystack transfer %s deferred after invalid response",
            reference,
        )
        _retry_transfer(session_factory, transfer_id)
    return True


def apply_transfer_webhook(
    db: Session,
    *,
    reference: str,
    status: Literal["success", "failed", "reversed"],
) -> bool:
    transfer_id = db.scalar(
        select(BeneficiaryTransfer.id).where(
            BeneficiaryTransfer.reference == reference,
        )
    )
    if transfer_id is None:
        return False
    _apply_provider_status_in_session(db, transfer_id, status)
    return True


def _claim_next_transfer(session_factory: sessionmaker[Session]) -> UUID | None:
    now = utc_now()
    with session_factory() as db:
        transfer = db.scalar(
            select(BeneficiaryTransfer)
            .where(
                BeneficiaryTransfer.status.in_(("queued", "submitted")),
                BeneficiaryTransfer.next_attempt_at <= now,
                or_(
                    BeneficiaryTransfer.lease_expires_at.is_(None),
                    BeneficiaryTransfer.lease_expires_at <= now,
                ),
            )
            .order_by(BeneficiaryTransfer.next_attempt_at, BeneficiaryTransfer.created_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if transfer is None:
            return None
        transfer.lease_expires_at = now + timedelta(seconds=TRANSFER_LEASE_SECONDS)
        transfer.attempt_count += 1
        transfer.updated_at = now
        transfer_id = transfer.id
        db.commit()
        return transfer_id


def _save_recipient_code(
    session_factory: sessionmaker[Session],
    transfer_id: UUID,
    recipient_code: str,
) -> None:
    with session_factory() as db:
        transfer = db.scalar(
            select(BeneficiaryTransfer)
            .where(BeneficiaryTransfer.id == transfer_id)
            .with_for_update()
        )
        if transfer is None:
            raise RuntimeError("Beneficiary transfer no longer exists")
        if transfer.status in ("succeeded", "failed", "reversed"):
            return
        transfer.provider_recipient_code = recipient_code
        transfer.bank_code_snapshot = None
        transfer.account_number_snapshot = None
        transfer.updated_at = utc_now()
        db.commit()


def _retry_transfer(
    session_factory: sessionmaker[Session],
    transfer_id: UUID,
) -> None:
    with session_factory() as db:
        transfer = db.scalar(
            select(BeneficiaryTransfer)
            .where(BeneficiaryTransfer.id == transfer_id)
            .with_for_update()
        )
        if transfer is None or transfer.status not in ("queued", "submitted"):
            return
        delay = min(30 * 2 ** min(transfer.attempt_count - 1, 5), MAX_RETRY_SECONDS)
        transfer.next_attempt_at = utc_now() + timedelta(seconds=delay)
        transfer.lease_expires_at = None
        transfer.updated_at = utc_now()
        item = _transfer_item(db, transfer)
        execution = db.get(SplitExecution, item.execution_id)
        if execution is None:
            raise RuntimeError("Beneficiary transfer execution no longer exists")
        record_audit_event(
            db,
            user_id=execution.user_id,
            actor_type="system",
            action="beneficiary_transfer_retry_scheduled",
            entity_type="beneficiary_transfer",
            entity_id=transfer.id,
            details={
                "status": transfer.status,
                "attempt_count": transfer.attempt_count,
            },
        )
        enqueue_transfer_retry_alert(
            db,
            user_id=execution.user_id,
            transfer_id=transfer.id,
        )
        db.commit()


def _apply_provider_status(
    session_factory: sessionmaker[Session],
    transfer_id: UUID,
    status: ProviderTransferStatus,
    transfer_code: str | None = None,
    failure_reason: str | None = None,
) -> None:
    with session_factory() as db:
        _apply_provider_status_in_session(
            db,
            transfer_id,
            status,
            transfer_code=transfer_code,
            failure_reason=failure_reason,
        )
        db.commit()


def _apply_provider_status_in_session(
    db: Session,
    transfer_id: UUID,
    status: ProviderTransferStatus,
    *,
    transfer_code: str | None = None,
    failure_reason: str | None = None,
) -> None:
    transfer = db.scalar(
        select(BeneficiaryTransfer)
        .where(BeneficiaryTransfer.id == transfer_id)
        .with_for_update()
    )
    if transfer is None:
        raise RuntimeError("Beneficiary transfer no longer exists")
    previous_status = transfer.status
    if transfer_code is not None:
        transfer.provider_transfer_code = transfer_code
    if transfer.status in ("succeeded", "failed", "reversed"):
        same_terminal_status = transfer.status == status or (
            transfer.status == "succeeded" and status == "success"
        )
        if same_terminal_status or status in ("pending", "otp"):
            transfer.lease_expires_at = None
            return
        if transfer.status == "succeeded" and status == "reversed":
            transfer.failure_reason = "provider_reversed_transfer"
            _reverse_succeeded_transfer(db, transfer)
            transfer.status = "reversed"
            transfer.resolved_at = utc_now()
            transfer.lease_expires_at = None
            transfer.updated_at = utc_now()
            _record_transfer_status_change(db, transfer, previous_status)
            return
        raise RuntimeError(
            f"Conflicting terminal Paystack transfer status: {transfer.status} -> {status}"
        )

    if status in ("pending", "otp"):
        if status == "otp":
            transfer.failure_reason = "provider_authorization_required"
            _release_failed_transfer(db, transfer)
            transfer.status = "failed"
            transfer.resolved_at = utc_now()
            transfer.bank_code_snapshot = None
            transfer.account_number_snapshot = None
        else:
            transfer.status = "submitted"
            transfer.submitted_at = transfer.submitted_at or utc_now()
            transfer.next_attempt_at = utc_now() + timedelta(seconds=30)
            item = _transfer_item(db, transfer)
            transfer.bank_code_snapshot = None
            transfer.account_number_snapshot = None
            item.status = "transfer_submitted"
        transfer.lease_expires_at = None
        transfer.updated_at = utc_now()
        execution = (
            db.get(SplitExecution, item.execution_id)
            if status == "pending"
            else None
        )
        if execution is not None:
            _refresh_execution_status(db, execution)
        _record_transfer_status_change(db, transfer, previous_status)
        return

    if status == "success":
        _settle_successful_transfer(db, transfer)
        transfer.status = "succeeded"
        transfer.failure_reason = None
        transfer.resolved_at = utc_now()
        transfer.lease_expires_at = None
        transfer.updated_at = utc_now()
        item = _transfer_item(db, transfer)
        transfer.bank_code_snapshot = None
        transfer.account_number_snapshot = None
        execution = db.get(SplitExecution, item.execution_id)
        if execution is None:
            raise RuntimeError("Beneficiary transfer execution no longer exists")
        _refresh_execution_status(db, execution)
        _record_transfer_status_change(db, transfer, previous_status)
        return

    if status in ("failed", "reversed"):
        transfer.failure_reason = failure_reason or f"provider_transfer_{status}"
        _release_failed_transfer(db, transfer)
        transfer.status = status
        item = _transfer_item(db, transfer)
        if status == "reversed":
            item.status = "transfer_reversed"
        transfer.bank_code_snapshot = None
        transfer.account_number_snapshot = None
        transfer.resolved_at = utc_now()
        transfer.lease_expires_at = None
        transfer.updated_at = utc_now()
        _record_transfer_status_change(db, transfer, previous_status)
        return

    raise RuntimeError(f"Unsupported Paystack transfer status: {status}")


def _settle_successful_transfer(db: Session, transfer: BeneficiaryTransfer) -> None:
    if transfer.settlement_ledger_transaction_id is not None:
        return
    hold_account, _, clearing_account = _transfer_accounts(db, transfer)
    settlement = _post_ledger_transaction(
        db,
        currency=hold_account.currency,
        entries=[
            (hold_account, "debit", transfer.amount_minor),
            (clearing_account, "credit", transfer.amount_minor),
        ],
    )
    transfer.settlement_ledger_transaction_id = settlement.id
    item = _transfer_item(db, transfer)
    item.status = "transferred"
    item.reason = None


def _release_failed_transfer(db: Session, transfer: BeneficiaryTransfer) -> None:
    if transfer.release_ledger_transaction_id is not None:
        return
    item = _transfer_item(db, transfer)
    execution = db.get(SplitExecution, item.execution_id)
    if execution is None:
        raise RuntimeError("Beneficiary transfer execution no longer exists")
    hold_account, salary_account, clearing_account = _transfer_accounts(db, transfer)
    if transfer.settlement_ledger_transaction_id is not None:
        entries = [
            (clearing_account, "debit", transfer.amount_minor),
            (salary_account, "credit", transfer.amount_minor),
        ]
    else:
        entries = [
            (hold_account, "debit", transfer.amount_minor),
            (salary_account, "credit", transfer.amount_minor),
        ]
    release = _post_ledger_transaction(
        db,
        currency=salary_account.currency,
        entries=entries,
    )
    transfer.release_ledger_transaction_id = release.id
    execution.total_beneficiary_allocated_minor -= transfer.amount_minor
    execution.remaining_amount_minor += transfer.amount_minor
    item.actual_amount_minor = 0
    item.status = (
        "transfer_reversed"
        if transfer.settlement_ledger_transaction_id
        else "transfer_failed"
    )
    item.reason = transfer.failure_reason
    _refresh_execution_status(db, execution)


def _reverse_succeeded_transfer(db: Session, transfer: BeneficiaryTransfer) -> None:
    _release_failed_transfer(db, transfer)


def _transfer_accounts(
    db: Session,
    transfer: BeneficiaryTransfer,
) -> tuple[LedgerAccount, LedgerAccount, LedgerAccount]:
    item = _transfer_item(db, transfer)
    execution = db.get(SplitExecution, item.execution_id)
    if execution is None:
        raise RuntimeError("Beneficiary transfer execution no longer exists")
    salary_account = db.scalar(
        select(SalaryAccount)
        .where(SalaryAccount.user_id == execution.user_id)
        .with_for_update()
    )
    if salary_account is None:
        raise RuntimeError("Beneficiary transfer salary account no longer exists")
    salary_ledger_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.salary_account_id == salary_account.id,
        )
    )
    hold_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.code == f"{TRANSFER_HOLD_ACCOUNT_PREFIX}:{execution.user_id}:NGN",
        )
    )
    clearing_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.code == PAYSTACK_CLEARING_ACCOUNT_CODE,
        )
    )
    if (
        salary_ledger_account is None
        or hold_account is None
        or clearing_account is None
        or salary_ledger_account.account_type != "liability"
        or hold_account.account_type != "liability"
        or clearing_account.account_type != "asset"
        or salary_ledger_account.currency != "NGN"
        or hold_account.currency != "NGN"
        or clearing_account.currency != "NGN"
    ):
        raise RuntimeError("Beneficiary transfer ledger accounts are missing")
    return hold_account, salary_ledger_account, clearing_account


def _transfer_item(db: Session, transfer: BeneficiaryTransfer) -> SplitExecutionItem:
    item = db.scalar(
        select(SplitExecutionItem)
        .where(SplitExecutionItem.id == transfer.execution_item_id)
        .with_for_update()
    )
    if item is None:
        raise RuntimeError("Beneficiary transfer execution item no longer exists")
    return item


def _get_or_create_hold_account(db: Session, user_id: UUID) -> LedgerAccount:
    code = f"{TRANSFER_HOLD_ACCOUNT_PREFIX}:{user_id}:NGN"
    account = db.scalar(select(LedgerAccount).where(LedgerAccount.code == code))
    if account is None:
        account = LedgerAccount(
            code=code,
            account_type="liability",
            currency="NGN",
            user_id=user_id,
        )
        db.add(account)
        db.flush()
    elif (
        account.account_type != "liability"
        or account.user_id != user_id
        or account.currency != "NGN"
    ):
        raise RuntimeError("Beneficiary transfer hold account has an invalid configuration")
    return account


def _post_ledger_transaction(
    db: Session,
    *,
    currency: str,
    entries: list[tuple[LedgerAccount, Literal["debit", "credit"], int]],
) -> LedgerTransaction:
    debit_total = sum(amount for _, side, amount in entries if side == "debit")
    credit_total = sum(amount for _, side, amount in entries if side == "credit")
    if debit_total <= 0 or debit_total != credit_total:
        raise RuntimeError("Beneficiary transfer ledger transaction is not balanced")
    transaction = LedgerTransaction(
        salary_payin_id=None,
        currency=currency,
        posted_at=utc_now(),
    )
    db.add(transaction)
    db.flush()
    db.add_all(
        [
            LedgerEntry(
                ledger_transaction_id=transaction.id,
                ledger_account_id=account.id,
                side=side,
                amount_minor=amount,
            )
            for account, side, amount in entries
        ]
    )
    return transaction


def _refresh_execution_status(db: Session, execution: SplitExecution) -> None:
    previous_status = execution.status
    db.flush()
    statuses = list(
        db.scalars(
            select(SplitExecutionItem.status).where(
                SplitExecutionItem.execution_id == execution.id,
            )
        )
    )
    if any(item_status in ("transfer_queued", "transfer_submitted") for item_status in statuses):
        execution.status = "pending"
    else:
        successful = sum(item_status in ("allocated", "transferred") for item_status in statuses)
        if not statuses or successful == len(statuses):
            execution.status = "completed"
        elif successful:
            execution.status = "partially_completed"
        else:
            execution.status = "failed"
    if execution.status != previous_status:
        record_audit_event(
            db,
            user_id=execution.user_id,
            actor_type="system",
            action="split_execution_status_changed",
            entity_type="split_execution",
            entity_id=execution.id,
            details={
                "previous_status": previous_status,
                "new_status": execution.status,
            },
        )
        if execution.status != "pending":
            enqueue_split_execution_result(
                db,
                user_id=execution.user_id,
                execution_id=execution.id,
                execution_status=execution.status,
            )


def _record_transfer_status_change(
    db: Session,
    transfer: BeneficiaryTransfer,
    previous_status: str,
) -> None:
    if transfer.status == previous_status:
        return
    item = _transfer_item(db, transfer)
    execution = db.get(SplitExecution, item.execution_id)
    if execution is None:
        raise RuntimeError("Beneficiary transfer execution no longer exists")
    record_audit_event(
        db,
        user_id=execution.user_id,
        actor_type="system",
        action="beneficiary_transfer_status_changed",
        entity_type="beneficiary_transfer",
        entity_id=transfer.id,
        details={
            "previous_status": previous_status,
            "new_status": transfer.status,
            "amount_minor": transfer.amount_minor,
        },
    )
    if transfer.status in ("succeeded", "failed", "reversed"):
        enqueue_transfer_result(
            db,
            user_id=execution.user_id,
            transfer_id=transfer.id,
            status=transfer.status,
            reference=transfer.reference,
            amount_minor=transfer.amount_minor,
            currency=execution.currency,
            receipt_transaction_id=transfer.settlement_ledger_transaction_id,
        )
