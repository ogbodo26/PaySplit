from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User
from paysplit_api.database import get_db
from paysplit_api.destinations.models import Beneficiary, Wallet
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.split_execution.calculator import (
    AllocationRuleInput,
    calculate_split_preview,
)
from paysplit_api.split_execution.schemas import (
    PlannedAllocationResponse,
    SplitPreviewResponse,
)
from paysplit_api.split_rules.models import SplitRule

router = APIRouter(tags=["Split previews"])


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
                destination_available=(
                    destination.archived_at is None
                ),
            )
        )

    preview = calculate_split_preview(payin.amount_minor, candidates)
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
