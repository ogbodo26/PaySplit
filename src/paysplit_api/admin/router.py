import hashlib
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit_api.admin.dependencies import get_admin_user
from paysplit_api.admin.schemas import (
    AdminTransactionPageResponse,
    AdminTransactionResponse,
    AdminUserResponse,
    SandboxPayinCreateRequest,
    SandboxPayinResponse,
)
from paysplit_api.audit.service import record_audit_event
from paysplit_api.auth.models import User, utc_now
from paysplit_api.config import get_settings
from paysplit_api.database import get_db
from paysplit_api.financial_eligibility import evaluate_financial_eligibility
from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.ledger.service import post_salary_payin
from paysplit_api.notifications.service import enqueue_notification
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.split_execution.models import SplitExecution
from paysplit_api.split_execution.service import execute_confirmed_salary_payin

router = APIRouter(prefix="/admin", tags=["administrator"])


def _admin_user_response(user: User) -> AdminUserResponse:
    return AdminUserResponse(
        id=user.id,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        email_verified=user.email_verified_at is not None,
        country=user.country,
        is_admin=user.is_admin,
        created_at=user.created_at,
    )


def _sandbox_reference(
    admin_id: UUID,
    target_user_id: UUID,
    idempotency_key: str,
) -> str:
    digest = hashlib.sha256(
        f"{admin_id}:{target_user_id}:{idempotency_key}".encode()
    ).hexdigest()
    return f"admin-sandbox-{digest}"


def _sandbox_payin_response(
    db: Session,
    payin: SalaryPayin,
) -> SandboxPayinResponse:
    execution = db.scalar(
        select(SplitExecution).where(SplitExecution.salary_payin_id == payin.id)
    )
    return SandboxPayinResponse(
        id=payin.id,
        provider_reference=payin.provider_reference,
        amount_minor=payin.amount_minor,
        currency=payin.currency,
        received_at=payin.received_at,
        split_execution_id=execution.id if execution is not None else None,
        split_execution_status=execution.status if execution is not None else None,
    )


@router.get("/users", response_model=list[AdminUserResponse])
def list_users(
    admin: Annotated[User, Depends(get_admin_user)],
    db: Annotated[Session, Depends(get_db)],
    email: Annotated[str | None, Query(min_length=3, max_length=320)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AdminUserResponse]:
    statement = select(User)
    if email is not None:
        statement = statement.where(User.email == email.strip().casefold())
    users = db.scalars(
        statement.order_by(User.created_at.desc(), User.id.desc())
        .limit(limit)
        .offset(offset)
    )
    responses = [_admin_user_response(user) for user in users]
    record_audit_event(
        db,
        user_id=admin.id,
        actor_type="user",
        actor_user_id=admin.id,
        action="admin_users_listed",
        entity_type="user_listing",
        details={"returned_count": len(responses)},
    )
    db.commit()
    return responses


@router.get("/users/{user_id}", response_model=AdminUserResponse)
def get_user(
    user_id: UUID,
    admin: Annotated[User, Depends(get_admin_user)],
    db: Annotated[Session, Depends(get_db)],
) -> AdminUserResponse:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    response = _admin_user_response(user)
    record_audit_event(
        db,
        user_id=user.id,
        actor_type="user",
        actor_user_id=admin.id,
        action="admin_user_viewed",
        entity_type="user",
        entity_id=user.id,
    )
    db.commit()
    return response


@router.get("/transactions", response_model=AdminTransactionPageResponse)
def list_transactions(
    admin: Annotated[User, Depends(get_admin_user)],
    db: Annotated[Session, Depends(get_db)],
    user_id: UUID | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> AdminTransactionPageResponse:
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="start_date must be on or before end_date",
        )

    statement = (
        select(LedgerTransaction, LedgerAccount.user_id)
        .join(LedgerEntry, LedgerEntry.ledger_transaction_id == LedgerTransaction.id)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.ledger_account_id)
    )
    if user_id is not None:
        statement = statement.where(LedgerAccount.user_id == user_id)
    if start_date is not None:
        statement = statement.where(
            LedgerTransaction.posted_at >= datetime.combine(
                start_date,
                time.min,
                tzinfo=UTC,
            )
        )
    if end_date is not None:
        statement = statement.where(
            LedgerTransaction.posted_at < datetime.combine(
                end_date + timedelta(days=1),
                time.min,
                tzinfo=UTC,
            )
        )

    records = statement.group_by(LedgerTransaction.id, LedgerAccount.user_id).subquery()
    total = db.scalar(select(func.count()).select_from(records)) or 0
    transactions = list(
        db.execute(
            statement.group_by(LedgerTransaction.id, LedgerAccount.user_id)
            .order_by(LedgerTransaction.posted_at.desc(), LedgerTransaction.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    transaction_ids = [transaction.id for transaction, _ in transactions]
    user_ids = [owner_id for _, owner_id in transactions]
    totals: dict[tuple[UUID, UUID], dict[str, int]] = {}
    if transaction_ids:
        for transaction_id, owner_id, side, amount in db.execute(
            select(
                LedgerEntry.ledger_transaction_id,
                LedgerAccount.user_id,
                LedgerEntry.side,
                func.sum(LedgerEntry.amount_minor),
            )
            .join(LedgerAccount, LedgerAccount.id == LedgerEntry.ledger_account_id)
            .where(
                LedgerEntry.ledger_transaction_id.in_(transaction_ids),
                LedgerAccount.user_id.in_(user_ids),
            )
            .group_by(
                LedgerEntry.ledger_transaction_id,
                LedgerAccount.user_id,
                LedgerEntry.side,
            )
        ):
            totals.setdefault((transaction_id, owner_id), {})[side] = amount

    items = []
    for transaction, owner_id in transactions:
        amounts = totals.get((transaction.id, owner_id), {})
        debits = amounts.get("debit", 0)
        credits = amounts.get("credit", 0)
        items.append(
            AdminTransactionResponse(
                id=transaction.id,
                user_id=owner_id,
                salary_payin_id=transaction.salary_payin_id,
                transaction_type=(
                    "salary_payin" if transaction.salary_payin_id is not None else "ledger"
                ),
                currency=transaction.currency,
                amount_minor=max(debits, credits),
                debit_total_minor=debits,
                credit_total_minor=credits,
                posted_at=transaction.posted_at,
            )
        )
    response = AdminTransactionPageResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )
    record_audit_event(
        db,
        user_id=admin.id,
        actor_type="user",
        actor_user_id=admin.id,
        action="admin_transactions_listed",
        entity_type="ledger_transaction_listing",
        details={
            "filtered_user": user_id is not None,
            "returned_count": len(items),
            "total_count": total,
        },
    )
    db.commit()
    return response


@router.post(
    "/users/{user_id}/sandbox-payins",
    response_model=SandboxPayinResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_sandbox_payin(
    user_id: UUID,
    payload: SandboxPayinCreateRequest,
    response: Response,
    admin: Annotated[User, Depends(get_admin_user)],
    db: Annotated[Session, Depends(get_db)],
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=8, max_length=128),
    ],
) -> SandboxPayinResponse:
    if get_settings().app_env not in {"development", "test"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sandbox pay-ins are disabled outside development and test environments",
        )

    target_user = db.get(User, user_id)
    if target_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    reference = _sandbox_reference(admin.id, target_user.id, idempotency_key)
    existing = db.scalar(
        select(SalaryPayin).where(
            SalaryPayin.provider == "admin_sandbox",
            SalaryPayin.provider_reference == reference,
        )
    )
    if existing is not None:
        if existing.amount_minor != payload.amount_minor:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key was already used with a different amount",
            )
        response.status_code = status.HTTP_200_OK
        return _sandbox_payin_response(db, existing)

    eligibility = evaluate_financial_eligibility(db, target_user.id)
    if not eligibility.eligible:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "financial_eligibility_required",
                "reason": eligibility.reason.value if eligibility.reason is not None else None,
            },
        )

    salary_account = db.scalar(
        select(SalaryAccount)
        .where(
            SalaryAccount.user_id == target_user.id,
            SalaryAccount.status == "active",
        )
        .with_for_update()
    )
    if salary_account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active salary account not found",
        )

    payin = SalaryPayin(
        salary_account_id=salary_account.id,
        provider="admin_sandbox",
        provider_reference=reference,
        amount_minor=payload.amount_minor,
        currency=salary_account.currency,
        received_at=utc_now(),
    )
    try:
        db.add(payin)
        db.flush()
        post_salary_payin(db, payin)
        record_audit_event(
            db,
            user_id=target_user.id,
            actor_type="user",
            actor_user_id=admin.id,
            action="admin_sandbox_payin_created",
            entity_type="salary_payin",
            entity_id=payin.id,
            details={
                "amount_minor": payin.amount_minor,
                "currency": payin.currency,
                "provider": payin.provider,
            },
        )
        enqueue_notification(
            db,
            user_id=target_user.id,
            event_type="salary_received",
            event_key=f"admin-sandbox-payin:{payin.id}:received",
            title="Sandbox salary payment recorded",
            message="A sandbox salary payment was added to your account for testing.",
            mandatory=True,
        )
        execute_confirmed_salary_payin(db, payin)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        existing = db.scalar(
            select(SalaryPayin).where(
                SalaryPayin.provider == "admin_sandbox",
                SalaryPayin.provider_reference == reference,
            )
        )
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Sandbox pay-in could not be recorded",
            ) from exc
        if existing.amount_minor != payload.amount_minor:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key was already used with a different amount",
            ) from exc
        response.status_code = status.HTTP_200_OK
        return _sandbox_payin_response(db, existing)
    return _sandbox_payin_response(db, payin)
