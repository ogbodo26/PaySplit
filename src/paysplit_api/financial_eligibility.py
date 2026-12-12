from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User
from paysplit_api.database import get_db
from paysplit_api.kyc.models import KycVerification
from paysplit_api.kyc.providers.base import VerificationStatus

router = APIRouter(prefix="/financial-eligibility", tags=["financial eligibility"])


class IneligibilityReason(StrEnum):
    KYC_REQUIRED = "kyc_required"
    KYC_IN_PROGRESS = "kyc_in_progress"
    KYC_PENDING_REVIEW = "kyc_pending_review"
    KYC_ACTION_REQUIRED = "kyc_action_required"
    KYC_REJECTED = "kyc_rejected"
    KYC_NOT_APPROVED = "kyc_not_approved"


class FinancialEligibilityResponse(BaseModel):
    eligible: bool
    reason: IneligibilityReason | None


@dataclass(frozen=True)
class EligibilityDecision:
    eligible: bool
    reason: IneligibilityReason | None = None


def evaluate_financial_eligibility(db: Session, user_id: UUID) -> EligibilityDecision:
    approved_id = db.scalar(
        select(KycVerification.id)
        .where(
            KycVerification.user_id == user_id,
            KycVerification.status == VerificationStatus.APPROVED.value,
        )
        .limit(1)
    )
    if approved_id is not None:
        return EligibilityDecision(eligible=True)

    latest_status = db.scalar(
        select(KycVerification.status)
        .where(KycVerification.user_id == user_id)
        .order_by(KycVerification.created_at.desc(), KycVerification.id.desc())
        .limit(1)
    )
    if latest_status is None:
        return EligibilityDecision(eligible=False, reason=IneligibilityReason.KYC_REQUIRED)

    reason_by_status = {
        VerificationStatus.IN_PROGRESS.value: IneligibilityReason.KYC_IN_PROGRESS,
        VerificationStatus.PENDING_REVIEW.value: IneligibilityReason.KYC_PENDING_REVIEW,
        VerificationStatus.ACTION_REQUIRED.value: IneligibilityReason.KYC_ACTION_REQUIRED,
        VerificationStatus.REJECTED.value: IneligibilityReason.KYC_REJECTED,
    }
    return EligibilityDecision(
        eligible=False,
        reason=reason_by_status.get(latest_status, IneligibilityReason.KYC_NOT_APPROVED),
    )


def require_financial_eligibility(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> User:
    decision = evaluate_financial_eligibility(db, user.id)
    if not decision.eligible:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "financial_eligibility_required",
                "reason": decision.reason.value if decision.reason is not None else None,
            },
        )
    return user


@router.get("", response_model=FinancialEligibilityResponse)
def read_financial_eligibility(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> FinancialEligibilityResponse:
    decision = evaluate_financial_eligibility(db, user.id)
    return FinancialEligibilityResponse(
        eligible=decision.eligible,
        reason=decision.reason,
    )
