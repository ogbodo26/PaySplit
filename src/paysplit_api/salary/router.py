from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit_api.audit.service import record_audit_event
from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User, utc_now
from paysplit_api.database import get_db
from paysplit_api.financial_eligibility import require_financial_eligibility
from paysplit_api.ledger.models import LedgerAccount
from paysplit_api.ledger.service import ledger_account_balance, post_salary_payin
from paysplit_api.notifications.service import enqueue_notification
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.salary.providers.base import SalaryAccountProvider
from paysplit_api.salary.providers.paystack import (
    InvalidPaystackPayload,
    InvalidPaystackSignature,
    PaystackError,
    PaystackNotConfigured,
    PaystackUnavailable,
    get_salary_account_provider,
)
from paysplit_api.salary.schemas import (
    SalaryAccountBalanceResponse,
    SalaryAccountResponse,
    SalaryPayinResponse,
)
from paysplit_api.split_execution.service import execute_confirmed_salary_payin
from paysplit_api.transfers.service import apply_transfer_webhook

router = APIRouter(tags=["salary account"])
MAX_PAYSTACK_WEBHOOK_BYTES = 1_048_576


def _raise_paystack_error(exc: PaystackError) -> NoReturn:
    if isinstance(exc, (PaystackNotConfigured, PaystackUnavailable)):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Salary account provider is unavailable",
        ) from exc
    if isinstance(exc, InvalidPaystackSignature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        ) from exc
    if isinstance(exc, InvalidPaystackPayload):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment webhook payload",
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Salary account provider returned an invalid response",
    ) from exc


def _account_response(account: SalaryAccount) -> SalaryAccountResponse:
    return SalaryAccountResponse(
        id=account.id,
        account_number=account.account_number,
        account_name=account.account_name,
        bank_name=account.bank_name,
        currency=account.currency,
        status=account.status,
        created_at=account.created_at,
    )


def _payin_response(payin: SalaryPayin) -> SalaryPayinResponse:
    return SalaryPayinResponse(
        id=payin.id,
        provider_reference=payin.provider_reference,
        amount_minor=payin.amount_minor,
        currency=payin.currency,
        received_at=payin.received_at,
    )


async def _read_paystack_webhook_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_PAYSTACK_WEBHOOK_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="Webhook payload is too large",
            )
        body.extend(chunk)
    return bytes(body)


@router.post("/salary-account", response_model=SalaryAccountResponse)
def provision_salary_account(
    response: Response,
    user: Annotated[User, Depends(require_financial_eligibility)],
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[SalaryAccountProvider, Depends(get_salary_account_provider)],
) -> SalaryAccountResponse:
    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    account = db.scalar(select(SalaryAccount).where(SalaryAccount.user_id == user.id))
    if account is not None:
        response.status_code = status.HTTP_200_OK
        return _account_response(account)
    if locked_user.country != "NG" or locked_user.phone_number is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Complete your Nigerian phone profile before creating a salary account",
        )

    try:
        provider_account = provider.provision_salary_account(
            email=locked_user.email,
            first_name=locked_user.first_name,
            last_name=locked_user.last_name,
            phone_number=locked_user.phone_number,
        )
    except PaystackError as exc:
        db.rollback()
        _raise_paystack_error(exc)

    account = SalaryAccount(
        user_id=locked_user.id,
        provider_customer_code=provider_account.customer_code,
        account_number=provider_account.account_number,
        account_name=provider_account.account_name,
        bank_name=provider_account.bank_name,
        currency=provider_account.currency,
    )
    db.add(account)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        existing = db.scalar(select(SalaryAccount).where(SalaryAccount.user_id == user.id))
        if existing is not None:
            response.status_code = status.HTTP_200_OK
            return _account_response(existing)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Salary account could not be created",
        ) from exc
    response.status_code = status.HTTP_201_CREATED
    return _account_response(account)


@router.get("/salary-account", response_model=SalaryAccountResponse)
def get_salary_account(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SalaryAccountResponse:
    account = db.scalar(select(SalaryAccount).where(SalaryAccount.user_id == user.id))
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Salary account not found",
        )
    return _account_response(account)


@router.get(
    "/salary-account/balance",
    response_model=SalaryAccountBalanceResponse,
)
def get_salary_account_balance(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SalaryAccountBalanceResponse:
    account = db.scalar(select(SalaryAccount).where(SalaryAccount.user_id == user.id))
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Salary account not found",
        )
    ledger_account = db.scalar(
        select(LedgerAccount).where(
            LedgerAccount.salary_account_id == account.id,
        )
    )
    if ledger_account is None:
        balance_minor = 0
    else:
        if (
            ledger_account.account_type != "liability"
            or ledger_account.user_id != account.user_id
            or ledger_account.currency != account.currency
        ):
            raise RuntimeError("Salary ledger account has an invalid configuration")
        balance_minor = ledger_account_balance(db, ledger_account)
    return SalaryAccountBalanceResponse(
        salary_account_id=account.id,
        currency=account.currency,
        available_balance_minor=balance_minor,
    )


@router.get("/salary-account/payins", response_model=list[SalaryPayinResponse])
def list_salary_payins(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[SalaryPayinResponse]:
    payins = db.scalars(
        select(SalaryPayin)
        .join(SalaryAccount, SalaryAccount.id == SalaryPayin.salary_account_id)
        .where(SalaryAccount.user_id == user.id)
        .order_by(SalaryPayin.received_at.desc(), SalaryPayin.id.desc())
        .limit(limit)
    )
    return [_payin_response(payin) for payin in payins]


@router.post("/webhooks/paystack", status_code=status.HTTP_204_NO_CONTENT)
async def paystack_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[SalaryAccountProvider, Depends(get_salary_account_provider)],
    signature: Annotated[str | None, Header(alias="x-paystack-signature")] = None,
) -> Response:
    raw_body = await _read_paystack_webhook_body(request)
    try:
        transfer_event = provider.parse_transfer_webhook(raw_body, signature)
        if transfer_event is not None:
            apply_transfer_webhook(
                db,
                reference=transfer_event.reference,
                status=transfer_event.status,
            )
            db.commit()
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        payin = provider.parse_payin_webhook(raw_body, signature)
    except PaystackError as exc:
        _raise_paystack_error(exc)
    if payin is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    account = db.scalar(
        select(SalaryAccount).where(
            SalaryAccount.provider == "paystack",
            SalaryAccount.provider_customer_code == payin.customer_code,
        ).with_for_update()
    )
    if account is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    existing = db.scalar(
        select(SalaryPayin).where(
            SalaryPayin.provider == "paystack",
            SalaryPayin.provider_reference == payin.reference,
        )
    )
    if existing is not None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    salary_payin = SalaryPayin(
        salary_account_id=account.id,
        provider_reference=payin.reference,
        amount_minor=payin.amount_minor,
        currency=payin.currency,
        received_at=utc_now(),
    )
    try:
        db.add(salary_payin)
        db.flush()
        post_salary_payin(db, salary_payin)
        record_audit_event(
            db,
            user_id=account.user_id,
            actor_type="system",
            action="salary_payin_received",
            entity_type="salary_payin",
            entity_id=salary_payin.id,
            details={
                "amount_minor": salary_payin.amount_minor,
                "currency": salary_payin.currency,
            },
        )
        enqueue_notification(
            db,
            user_id=account.user_id,
            event_type="salary_received",
            event_key=f"salary-payin:{salary_payin.id}:received",
            title="Salary payment received",
            message="A salary payment was received and is available in your account.",
            mandatory=True,
        )
        execute_confirmed_salary_payin(db, salary_payin)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(SalaryPayin).where(
                SalaryPayin.provider == "paystack",
                SalaryPayin.provider_reference == payin.reference,
            )
        )
        if existing is None:
            raise
    return Response(status_code=status.HTTP_204_NO_CONTENT)
