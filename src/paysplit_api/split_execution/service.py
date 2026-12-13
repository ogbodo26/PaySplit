from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit_api.audit.service import record_audit_event
from paysplit_api.auth.models import utc_now
from paysplit_api.destinations.models import Beneficiary, Wallet
from paysplit_api.financial_eligibility import evaluate_financial_eligibility
from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.ledger.service import ledger_account_balance
from paysplit_api.notifications.service import (
    enqueue_insufficient_funds_alert,
    enqueue_split_execution_result,
)
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.split_execution.calculator import (
    AllocationRuleInput,
    PlannedAllocation,
    calculate_split_preview,
)
from paysplit_api.split_execution.models import SplitExecution, SplitExecutionItem
from paysplit_api.split_rules.models import SplitRule
from paysplit_api.transfers.service import queue_beneficiary_transfer


class ManualExecutionUnavailable(Exception):
    pass


def _salary_balance(db: Session, ledger_account_id: UUID) -> int:
    account = db.get(LedgerAccount, ledger_account_id)
    if account is None:
        raise RuntimeError("Salary ledger account was not found")
    if account.account_type != "liability":
        raise RuntimeError("Salary ledger account must be a liability")
    return ledger_account_balance(db, account)


def _wallet_ledger_account(db: Session, wallet: Wallet) -> LedgerAccount:
    account = db.scalar(
        select(LedgerAccount).where(LedgerAccount.wallet_id == wallet.id)
    )
    if account is None:
        account = LedgerAccount(
            code=f"wallet:{wallet.id}:NGN",
            account_type="liability",
            currency=wallet.currency,
            user_id=wallet.user_id,
            wallet_id=wallet.id,
        )
        db.add(account)
        db.flush()
    elif (
        account.account_type != "liability"
        or account.user_id != wallet.user_id
        or account.currency != wallet.currency
    ):
        raise RuntimeError("Wallet ledger account has an invalid configuration")
    return account


def _allocate_wallet(
    db: Session,
    execution: SplitExecution,
    item: SplitExecutionItem,
    salary_ledger_account: LedgerAccount,
    wallet: Wallet,
    amount_minor: int,
) -> None:
    wallet_account = _wallet_ledger_account(db, wallet)
    ledger_transaction = LedgerTransaction(
        salary_payin_id=None,
        currency=execution.currency,
        posted_at=execution.created_at,
    )
    db.add(ledger_transaction)
    db.flush()

    entries = [
        LedgerEntry(
            ledger_transaction_id=ledger_transaction.id,
            ledger_account_id=salary_ledger_account.id,
            side="debit",
            amount_minor=amount_minor,
        ),
        LedgerEntry(
            ledger_transaction_id=ledger_transaction.id,
            ledger_account_id=wallet_account.id,
            side="credit",
            amount_minor=amount_minor,
        ),
    ]
    debit_total = sum(entry.amount_minor for entry in entries if entry.side == "debit")
    credit_total = sum(entry.amount_minor for entry in entries if entry.side == "credit")
    if debit_total != credit_total:
        raise RuntimeError("Wallet allocation ledger transaction is not balanced")

    db.add_all(entries)
    item.ledger_transaction_id = ledger_transaction.id


def _item_reason(status: str) -> str | None:
    return {
        "skipped_insufficient_funds": "insufficient_funds",
        "skipped_destination_unavailable": "destination_archived",
        "skipped_rounded_to_zero": "rounds_to_zero_minor_units",
        "skipped_provider_unavailable": "beneficiary_transfer_not_configured",
        "skipped_financial_eligibility": "financial_eligibility_required",
    }.get(status)


def _item_status(plan: PlannedAllocation) -> str:
    if plan.status == "planned":
        return "allocated" if plan.destination_type == "wallet" else "transfer_queued"
    return plan.status


def execute_confirmed_salary_payin(
    db: Session,
    payin: SalaryPayin,
) -> SplitExecution:
    existing = db.scalar(
        select(SplitExecution).where(
            SplitExecution.salary_payin_id == payin.id,
        )
    )
    if existing is not None:
        return existing

    salary_account = db.get(SalaryAccount, payin.salary_account_id)
    if salary_account is None:
        raise RuntimeError("Salary pay-in references a missing salary account")
    salary_ledger_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.salary_account_id == salary_account.id,
        )
    )
    if salary_ledger_account is None:
        raise RuntimeError("Salary pay-in has no ledger account")
    db.flush()
    starting_available_minor = _salary_balance(db, salary_ledger_account.id)
    return _execute_split(
        db,
        salary_account=salary_account,
        salary_ledger_account=salary_ledger_account,
        salary_payin_id=payin.id,
        salary_amount_minor=payin.amount_minor,
        starting_available_minor=starting_available_minor,
        trigger_type="automatic",
    )


def execute_manual_split(
    db: Session,
    *,
    salary_account: SalaryAccount,
    idempotency_key: str,
) -> SplitExecution:
    existing = db.scalar(
        select(SplitExecution).where(
            SplitExecution.user_id == salary_account.user_id,
            SplitExecution.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        return existing

    salary_ledger_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.salary_account_id == salary_account.id,
        )
    )
    if salary_ledger_account is None:
        raise ManualExecutionUnavailable("Salary account has no ledger balance")
    if (
        salary_ledger_account.account_type != "liability"
        or salary_ledger_account.user_id != salary_account.user_id
        or salary_ledger_account.currency != salary_account.currency
    ):
        raise RuntimeError("Salary ledger account has an invalid configuration")

    db.flush()
    starting_available_minor = _salary_balance(db, salary_ledger_account.id)
    if starting_available_minor <= 0:
        raise ManualExecutionUnavailable("No available salary balance to split")

    return _execute_split(
        db,
        salary_account=salary_account,
        salary_ledger_account=salary_ledger_account,
        salary_payin_id=None,
        salary_amount_minor=starting_available_minor,
        starting_available_minor=starting_available_minor,
        trigger_type="manual",
        idempotency_key=idempotency_key,
        require_active_rules=True,
    )


def _execute_split(
    db: Session,
    *,
    salary_account: SalaryAccount,
    salary_ledger_account: LedgerAccount,
    salary_payin_id: UUID | None,
    salary_amount_minor: int,
    starting_available_minor: int,
    trigger_type: Literal["automatic", "manual"],
    idempotency_key: str | None = None,
    require_active_rules: bool = False,
) -> SplitExecution:
    eligible = evaluate_financial_eligibility(db, salary_account.user_id).eligible

    rules = list(
        db.scalars(
            select(SplitRule)
            .where(
                SplitRule.user_id == salary_account.user_id,
                SplitRule.status == "active",
                SplitRule.deleted_at.is_(None),
            )
            .order_by(SplitRule.priority, SplitRule.created_at, SplitRule.id)
        )
    )
    if require_active_rules and not rules:
        raise ManualExecutionUnavailable("No active split rules")
    wallet_ids = [rule.wallet_id for rule in rules if rule.wallet_id is not None]
    beneficiary_ids = [
        rule.beneficiary_id for rule in rules if rule.beneficiary_id is not None
    ]
    wallets = {
        wallet.id: wallet
        for wallet in db.scalars(
            select(Wallet).where(
                Wallet.user_id == salary_account.user_id,
                Wallet.id.in_(wallet_ids),
            )
        )
    } if wallet_ids else {}
    beneficiaries = {
        beneficiary.id: beneficiary
        for beneficiary in db.scalars(
            select(Beneficiary).where(
                Beneficiary.user_id == salary_account.user_id,
                Beneficiary.id.in_(beneficiary_ids),
            )
        )
    } if beneficiary_ids else {}

    candidate_destinations: dict[UUID, Wallet | Beneficiary] = {}
    candidates: list[AllocationRuleInput] = []
    for rule in rules:
        if rule.destination_type == "wallet":
            destination = wallets.get(rule.wallet_id)
        else:
            destination = beneficiaries.get(rule.beneficiary_id)
        if destination is None:
            raise RuntimeError(
                "Active split rule destination is missing or belongs to another user"
            )
        candidate_destinations[rule.id] = destination
        block_reason = (
            "financial_eligibility_required"
            if not eligible
            else None
        )
        candidates.append(
            AllocationRuleInput(
                id=rule.id,
                name=rule.name,
                destination_type=rule.destination_type,
                destination_id=destination.id,
                destination_name=destination.name,
                destination_category=destination.category,
                allocation_method=rule.allocation_method,
                amount_minor=rule.amount_minor,
                percentage=rule.percentage,
                priority=rule.priority,
                created_at=rule.created_at,
                destination_available=destination.archived_at is None,
                execution_block_reason=block_reason,
            )
        )

    db.flush()
    plan = calculate_split_preview(
        salary_amount_minor,
        candidates,
        available_amount_minor=starting_available_minor,
    )
    item_statuses = [_item_status(allocation) for allocation in plan.allocations]
    successful_count = sum(status in ("allocated", "transfer_queued") for status in item_statuses)
    if "transfer_queued" in item_statuses:
        execution_status = "pending"
    elif not item_statuses or successful_count == len(item_statuses):
        execution_status = "completed"
    elif successful_count:
        execution_status = "partially_completed"
    else:
        execution_status = "failed"

    execution = SplitExecution(
        user_id=salary_account.user_id,
        salary_payin_id=salary_payin_id,
        idempotency_key=idempotency_key,
        currency=salary_account.currency,
        trigger_type=trigger_type,
        status=execution_status,
        salary_amount_minor=salary_amount_minor,
        starting_available_minor=starting_available_minor,
        total_wallet_allocated_minor=sum(
            allocation.planned_amount_minor
            for allocation in plan.allocations
            if allocation.destination_type == "wallet" and allocation.status == "planned"
        ),
        total_beneficiary_allocated_minor=sum(
            allocation.planned_amount_minor
            for allocation in plan.allocations
            if allocation.destination_type == "beneficiary" and allocation.status == "planned"
        ),
        remaining_amount_minor=plan.remaining_amount_minor,
        created_at=utc_now(),
    )
    db.add(execution)
    db.flush()

    rules_by_id = {rule.id: rule for rule in rules}
    for allocation in plan.allocations:
        rule = rules_by_id[allocation.rule_id]
        destination = candidate_destinations[rule.id]
        item_status = _item_status(allocation)
        actual_amount_minor = (
            allocation.planned_amount_minor
            if item_status in ("allocated", "transfer_queued")
            else 0
        )
        item = SplitExecutionItem(
            id=uuid4(),
            execution_id=execution.id,
            rule_id=rule.id,
            rule_name=rule.name,
            destination_type=allocation.destination_type,
            wallet_id=destination.id if isinstance(destination, Wallet) else None,
            beneficiary_id=destination.id if isinstance(destination, Beneficiary) else None,
            destination_name=destination.name,
            destination_category=destination.category,
            priority=allocation.priority,
            requested_amount_minor=allocation.requested_amount_minor,
            actual_amount_minor=actual_amount_minor,
            status=item_status,
            reason=_item_reason(item_status),
        )
        if item_status == "allocated":
            if not isinstance(destination, Wallet):
                raise RuntimeError("Wallet allocation points at a non-Wallet destination")
            _allocate_wallet(
                db,
                execution,
                item,
                salary_ledger_account,
                destination,
                actual_amount_minor,
            )
        elif item_status == "transfer_queued":
            if not isinstance(destination, Beneficiary):
                raise RuntimeError("Beneficiary transfer points at a non-Beneficiary destination")
            queue_beneficiary_transfer(
                db,
                user_id=salary_account.user_id,
                item=item,
                beneficiary=destination,
                salary_ledger_account=salary_ledger_account,
                amount_minor=actual_amount_minor,
            )
        db.add(item)

    db.flush()
    record_audit_event(
        db,
        user_id=salary_account.user_id,
        actor_type="user" if trigger_type == "manual" else "system",
        actor_user_id=salary_account.user_id if trigger_type == "manual" else None,
        action="split_execution_created",
        entity_type="split_execution",
        entity_id=execution.id,
        details={
            "trigger_type": trigger_type,
            "status": execution.status,
            "salary_amount_minor": execution.salary_amount_minor,
            "wallet_allocated_minor": execution.total_wallet_allocated_minor,
            "beneficiary_allocated_minor": execution.total_beneficiary_allocated_minor,
            "remaining_amount_minor": execution.remaining_amount_minor,
        },
    )
    if execution.status != "pending":
        enqueue_split_execution_result(
            db,
            user_id=execution.user_id,
            execution_id=execution.id,
            execution_status=execution.status,
        )
    if any(
        allocation.status == "skipped_insufficient_funds"
        for allocation in plan.allocations
    ):
        enqueue_insufficient_funds_alert(
            db,
            user_id=execution.user_id,
            execution_id=execution.id,
        )
    return execution
