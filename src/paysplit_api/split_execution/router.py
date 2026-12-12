from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User
from paysplit_api.database import get_db
from paysplit_api.destinations.models import Beneficiary, Wallet
from paysplit_api.financial_eligibility import (
    evaluate_financial_eligibility,
    require_financial_eligibility,
)
from paysplit_api.ledger.models import LedgerAccount
from paysplit_api.ledger.service import ledger_account_balance
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.split_execution.calculator import (
    AllocationRuleInput,
    calculate_split_preview,
)
from paysplit_api.split_execution.models import (
    ExecutionStatus,
    SplitExecution,
    SplitExecutionItem,
)
from paysplit_api.split_execution.schemas import (
    PlannedAllocationResponse,
    SplitExecutionHistoryPageResponse,
    SplitExecutionItemResponse,
    SplitExecutionResponse,
    SplitExecutionSummaryResponse,
    SplitPreviewResponse,
)
from paysplit_api.split_execution.service import (
    ManualExecutionUnavailable,
    execute_manual_split,
)
from paysplit_api.split_rules.models import SplitRule
from paysplit_api.transfers.models import BeneficiaryTransfer

router = APIRouter(tags=["Split previews"])


def _execution_response(
    db: Session,
    execution: SplitExecution,
) -> SplitExecutionResponse:
    items = list(db.scalars(
        select(SplitExecutionItem)
        .where(SplitExecutionItem.execution_id == execution.id)
        .order_by(SplitExecutionItem.priority, SplitExecutionItem.created_at)
    ))
    item_ids = [item.id for item in items]
    transfers = {
        transfer.execution_item_id: transfer
        for transfer in db.scalars(
            select(BeneficiaryTransfer).where(
                BeneficiaryTransfer.execution_item_id.in_(item_ids),
            )
        )
    } if item_ids else {}
    allocations = []
    for item in items:
        destination_id = item.wallet_id or item.beneficiary_id
        if destination_id is None:
            raise RuntimeError("Split execution item has no destination")
        allocations.append(
            SplitExecutionItemResponse(
                rule_id=item.rule_id,
                rule_name=item.rule_name,
                destination_type=item.destination_type,
                destination_id=destination_id,
                destination_name=item.destination_name,
                destination_category=item.destination_category,
                priority=item.priority,
                requested_amount_minor=item.requested_amount_minor,
                actual_amount_minor=item.actual_amount_minor,
                status=item.status,
                reason=item.reason,
                ledger_transaction_id=item.ledger_transaction_id,
                transfer_status=(
                    transfers[item.id].status if item.id in transfers else None
                ),
                transfer_reference=(
                    transfers[item.id].reference if item.id in transfers else None
                ),
            )
        )
    return SplitExecutionResponse(
        id=execution.id,
        salary_payin_id=execution.salary_payin_id,
        currency=execution.currency,
        trigger_type=execution.trigger_type,
        status=execution.status,
        salary_amount_minor=execution.salary_amount_minor,
        starting_available_minor=execution.starting_available_minor,
        total_wallet_allocated_minor=execution.total_wallet_allocated_minor,
        total_beneficiary_allocated_minor=execution.total_beneficiary_allocated_minor,
        remaining_amount_minor=execution.remaining_amount_minor,
        created_at=execution.created_at,
        allocations=allocations,
    )


@router.get(
    "/salary-account/payins/{payin_id}/split-preview",
    response_model=SplitPreviewResponse,
)
def preview_salary_split(
    payin_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitPreviewResponse:
    payin = db.scalar(
        select(SalaryPayin)
        .join(SalaryAccount, SalaryAccount.id == SalaryPayin.salary_account_id)
        .where(
            SalaryPayin.id == payin_id,
            SalaryAccount.user_id == user.id,
        )
    )
    if payin is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Salary pay-in not found",
        )
    existing_execution_id = db.scalar(
        select(SplitExecution.id).where(SplitExecution.salary_payin_id == payin_id)
    )
    if existing_execution_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This pay-in already has an execution; retrieve its execution details",
        )
    salary_ledger_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.salary_account_id == payin.salary_account_id,
        )
    )
    if salary_ledger_account is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Salary pay-in has no ledger posting",
        )
    available_amount_minor = ledger_account_balance(db, salary_ledger_account)
    eligible = evaluate_financial_eligibility(db, user.id).eligible

    rules = list(
        db.scalars(
            select(SplitRule)
            .where(
                SplitRule.user_id == user.id,
                SplitRule.status == "active",
                SplitRule.deleted_at.is_(None),
            )
            .order_by(SplitRule.priority, SplitRule.created_at, SplitRule.id)
        )
    )
    wallet_ids = [rule.wallet_id for rule in rules if rule.wallet_id is not None]
    beneficiary_ids = [
        rule.beneficiary_id for rule in rules if rule.beneficiary_id is not None
    ]
    wallets = {
        wallet.id: wallet
        for wallet in db.scalars(
            select(Wallet).where(
                Wallet.user_id == user.id,
                Wallet.id.in_(wallet_ids),
            )
        )
    } if wallet_ids else {}
    beneficiaries = {
        beneficiary.id: beneficiary
        for beneficiary in db.scalars(
            select(Beneficiary).where(
                Beneficiary.user_id == user.id,
                Beneficiary.id.in_(beneficiary_ids),
            )
        )
    } if beneficiary_ids else {}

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
        block_reason = "financial_eligibility_required" if not eligible else None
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

    preview = calculate_split_preview(
        payin.amount_minor,
        candidates,
        available_amount_minor=available_amount_minor,
    )
    return SplitPreviewResponse(
        salary_payin_id=payin.id,
        currency=payin.currency,
        salary_amount_minor=preview.salary_amount_minor,
        total_planned_amount_minor=preview.total_planned_amount_minor,
        remaining_amount_minor=preview.remaining_amount_minor,
        allocations=[
            PlannedAllocationResponse(
                rule_id=allocation.rule_id,
                rule_name=allocation.rule_name,
                destination_type=allocation.destination_type,
                destination_id=allocation.destination_id,
                destination_name=allocation.destination_name,
                destination_category=allocation.destination_category,
                priority=allocation.priority,
                requested_amount_minor=allocation.requested_amount_minor,
                available_before_minor=allocation.available_before_minor,
                planned_amount_minor=allocation.planned_amount_minor,
                status=allocation.status,
            )
            for allocation in preview.allocations
        ],
    )


@router.post(
    "/salary-account/split-executions/run-now",
    response_model=SplitExecutionResponse,
)
def run_salary_split_now(
    user: Annotated[User, Depends(require_financial_eligibility)],
    db: Annotated[Session, Depends(get_db)],
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r".*\S.*"),
    ],
) -> SplitExecutionResponse:
    salary_account = db.scalar(
        select(SalaryAccount)
        .where(SalaryAccount.user_id == user.id)
        .with_for_update()
    )
    if salary_account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Salary account not found",
        )

    try:
        execution = execute_manual_split(
            db,
            salary_account=salary_account,
            idempotency_key=idempotency_key,
        )
        db.commit()
    except ManualExecutionUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except IntegrityError:
        db.rollback()
        execution = db.scalar(
            select(SplitExecution).where(
                SplitExecution.user_id == user.id,
                SplitExecution.idempotency_key == idempotency_key,
            )
        )
        if execution is None:
            raise

    return _execution_response(db, execution)


@router.get(
    "/salary-account/payins/{payin_id}/split-execution",
    response_model=SplitExecutionResponse,
)
def get_salary_split_execution(
    payin_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitExecutionResponse:
    execution = db.scalar(
        select(SplitExecution).where(
            SplitExecution.salary_payin_id == payin_id,
            SplitExecution.user_id == user.id,
        )
    )
    if execution is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Split execution not found",
        )
    return _execution_response(db, execution)


@router.get(
    "/split-executions/{execution_id}",
    response_model=SplitExecutionResponse,
)
def get_split_execution(
    execution_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitExecutionResponse:
    execution = db.scalar(
        select(SplitExecution).where(
            SplitExecution.id == execution_id,
            SplitExecution.user_id == user.id,
        )
    )
    if execution is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Split execution not found",
        )
    return _execution_response(db, execution)


@router.get(
    "/split-executions",
    response_model=SplitExecutionHistoryPageResponse,
)
def list_split_executions(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    status_filter: Annotated[
        ExecutionStatus | None,
        Query(alias="status"),
    ] = None,
    trigger_type: Literal["automatic", "manual"] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> SplitExecutionHistoryPageResponse:
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="start_date must be on or before end_date",
        )

    statement = select(SplitExecution).where(SplitExecution.user_id == user.id)
    if status_filter is not None:
        statement = statement.where(SplitExecution.status == status_filter)
    if trigger_type is not None:
        statement = statement.where(SplitExecution.trigger_type == trigger_type)
    if start_date is not None:
        statement = statement.where(
            SplitExecution.created_at
            >= datetime.combine(start_date, time.min, tzinfo=UTC)
        )
    if end_date is not None:
        statement = statement.where(
            SplitExecution.created_at
            < datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=UTC)
        )

    total = db.scalar(
        select(func.count(SplitExecution.id)).where(
            statement.whereclause,
        )
    ) or 0
    executions = list(
        db.scalars(
            statement.order_by(SplitExecution.created_at.desc(), SplitExecution.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return SplitExecutionHistoryPageResponse(
        items=[
            SplitExecutionSummaryResponse(
                id=execution.id,
                salary_payin_id=execution.salary_payin_id,
                currency=execution.currency,
                trigger_type=execution.trigger_type,
                status=execution.status,
                salary_amount_minor=execution.salary_amount_minor,
                total_wallet_allocated_minor=execution.total_wallet_allocated_minor,
                total_beneficiary_allocated_minor=(
                    execution.total_beneficiary_allocated_minor
                ),
                remaining_amount_minor=execution.remaining_amount_minor,
                created_at=execution.created_at,
            )
            for execution in executions
        ],
        total=total,
        limit=limit,
        offset=offset,
    )
