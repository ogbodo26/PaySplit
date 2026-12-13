from typing import Annotated, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from paysplit_api.audit.service import record_audit_event
from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User
from paysplit_api.database import get_db
from paysplit_api.kyc.models import KycVerification
from paysplit_api.kyc.providers.base import (
    IdentityDocumentType,
    VerificationProvider,
    VerificationResult,
    VerificationStatus,
)
from paysplit_api.kyc.providers.dojah import (
    InvalidWebhookPayload,
    InvalidWebhookSignature,
    ProviderNotConfigured,
    ProviderResponseError,
    ProviderUnavailable,
    VerificationProviderError,
    get_verification_provider,
)
from paysplit_api.kyc.schemas import (
    VerificationResponse,
    VerificationStartRequest,
    VerificationStartResponse,
)
from paysplit_api.notifications.service import enqueue_notification

router = APIRouter(tags=["identity verification"])
ACTIVE_STATUSES = {
    VerificationStatus.IN_PROGRESS.value,
    VerificationStatus.PENDING_REVIEW.value,
    VerificationStatus.ACTION_REQUIRED.value,
}
TERMINAL_STATUSES = {
    VerificationStatus.APPROVED.value,
    VerificationStatus.REJECTED.value,
}


def _raise_provider_error(exc: VerificationProviderError) -> NoReturn:
    if isinstance(exc, (ProviderNotConfigured, ProviderUnavailable)):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity verification service is unavailable",
        ) from exc
    if isinstance(exc, InvalidWebhookSignature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        ) from exc
    if isinstance(exc, InvalidWebhookPayload):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid webhook payload",
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Identity verification service returned an invalid response",
    ) from exc


def _get_user_verification(
    db: Session,
    user_id: UUID,
    verification_id: UUID,
) -> KycVerification:
    verification = db.scalar(
        select(KycVerification).where(
            KycVerification.id == verification_id,
            KycVerification.user_id == user_id,
        )
    )
    if verification is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Verification not found",
        )
    return verification


def _response(verification: KycVerification) -> VerificationResponse:
    return VerificationResponse(
        id=verification.id,
        document_type=IdentityDocumentType(verification.document_type),
        status=VerificationStatus(verification.status),
        provider_status=verification.provider_status,
        created_at=verification.created_at,
        updated_at=verification.updated_at,
    )


def _refresh(
    verification: KycVerification,
    provider: VerificationProvider,
    db: Session,
) -> None:
    if verification.status in TERMINAL_STATUSES:
        return
    if verification.provider_reference is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Verification session has not been initialized",
        )
    result = provider.get_result(
        verification.provider_reference,
        IdentityDocumentType(verification.document_type),
    )
    if result.provider_reference != verification.provider_reference:
        raise ProviderResponseError("Dojah result reference did not match verification")
    previous_status = verification.status
    _apply_result(verification, result)
    _record_verification_change(db, verification, previous_status)
    db.commit()


def _apply_result(
    verification: KycVerification,
    result: VerificationResult,
) -> None:
    if verification.status in TERMINAL_STATUSES:
        return
    verification.status = result.status.value
    verification.provider_status = result.provider_status


def _record_verification_change(
    db: Session,
    verification: KycVerification,
    previous_status: str,
) -> None:
    if verification.status == previous_status:
        return
    record_audit_event(
        db,
        user_id=verification.user_id,
        actor_type="system",
        action="verification_status_changed",
        entity_type="kyc_verification",
        entity_id=verification.id,
        details={
            "previous_status": previous_status,
            "new_status": verification.status,
        },
    )
    if verification.status not in TERMINAL_STATUSES:
        return
    result_label = "approved" if verification.status == "approved" else "rejected"
    enqueue_notification(
        db,
        user_id=verification.user_id,
        event_type="verification_result",
        event_key=f"verification:{verification.id}:result:{verification.status}",
        title="Identity verification update",
        message=f"Your identity verification was {result_label}.",
        mandatory=True,
    )


@router.post(
    "/kyc/verifications",
    status_code=status.HTTP_201_CREATED,
    response_model=VerificationStartResponse,
)
def start_verification(
    payload: VerificationStartRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[VerificationProvider, Depends(get_verification_provider)],
) -> VerificationStartResponse:
    active = db.scalar(
        select(KycVerification.id).where(
            KycVerification.user_id == user.id,
            KycVerification.status.in_(ACTIVE_STATUSES),
        )
    )
    if active is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An identity verification is already in progress",
        )

    verification = KycVerification(
        user_id=user.id,
        document_type=payload.document_type.value,
        status=VerificationStatus.IN_PROGRESS.value,
    )
    db.add(verification)
    try:
        db.flush()
        session = provider.start_verification(
            document_type=payload.document_type,
        )
        verification.provider_reference = session.provider_reference
        verification.provider_ucode = session.session_code
        record_audit_event(
            db,
            user_id=user.id,
            actor_type="user",
            actor_user_id=user.id,
            action="verification_started",
            entity_type="kyc_verification",
            entity_id=verification.id,
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An identity verification is already in progress",
        ) from exc
    except VerificationProviderError as exc:
        db.rollback()
        _raise_provider_error(exc)

    return VerificationStartResponse(
        **_response(verification).model_dump(),
        verification_url=session.verification_url,
    )


@router.get(
    "/kyc/verifications/{verification_id}",
    response_model=VerificationResponse,
)
def get_verification(
    verification_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> VerificationResponse:
    return _response(_get_user_verification(db, user.id, verification_id))


@router.post(
    "/kyc/verifications/{verification_id}/refresh",
    response_model=VerificationResponse,
)
def refresh_verification(
    verification_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[VerificationProvider, Depends(get_verification_provider)],
) -> VerificationResponse:
    verification = _get_user_verification(db, user.id, verification_id)
    try:
        _refresh(verification, provider, db)
    except VerificationProviderError as exc:
        _raise_provider_error(exc)
    return _response(verification)


@router.post("/kyc/webhooks/dojah", status_code=status.HTTP_204_NO_CONTENT)
async def dojah_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[VerificationProvider, Depends(get_verification_provider)],
    signature: Annotated[str | None, Header(alias="x-dojah-signature")] = None,
) -> Response:
    raw_body = await request.body()
    try:
        provider_reference = provider.verify_webhook(raw_body, signature)
        verification = db.scalar(
            select(KycVerification).where(
                KycVerification.provider_reference == provider_reference
            )
        )
        if verification is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Verification not found",
            )
        if verification.status not in TERMINAL_STATUSES:
            if verification.provider_reference is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Verification session has not been initialized",
                )
            result = await run_in_threadpool(
                provider.get_result,
                verification.provider_reference,
                IdentityDocumentType(verification.document_type),
            )
            if result.provider_reference != verification.provider_reference:
                raise ProviderResponseError("Dojah result reference did not match verification")
            previous_status = verification.status
            _apply_result(verification, result)
            _record_verification_change(db, verification, previous_status)
            db.commit()
    except VerificationProviderError as exc:
        _raise_provider_error(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
