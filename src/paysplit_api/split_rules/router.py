from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit_api.audit.service import record_audit_event
from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User, utc_now
from paysplit_api.database import get_db
from paysplit_api.destinations.models import Beneficiary, Wallet
from paysplit_api.split_rules.models import (
    AllocationMethod,
    DestinationType,
    RuleStatus,
    SplitRule,
)
from paysplit_api.split_rules.schemas import (
    FixedAmountAllocation,
    PercentageAllocation,
    SplitRuleCreateRequest,
    SplitRuleResponse,
    SplitRuleUpdateRequest,
)

router = APIRouter(prefix="/split-rules", tags=["Split rules"])
Destination = Wallet | Beneficiary


def _get_destination(
    db: Session,
    user_id: UUID,
    destination_type: DestinationType,
    destination_id: UUID,
    *,
    include_archived: bool = False,
) -> Destination:
    if destination_type == "wallet":
        statement = select(Wallet).where(
            Wallet.id == destination_id,
            Wallet.user_id == user_id,
        )
        if not include_archived:
            statement = statement.where(Wallet.archived_at.is_(None))
        destination = db.scalar(statement)
    else:
        statement = select(Beneficiary).where(
            Beneficiary.id == destination_id,
            Beneficiary.user_id == user_id,
        )
        if not include_archived:
            statement = statement.where(Beneficiary.archived_at.is_(None))
        destination = db.scalar(statement)
    if destination is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{destination_type.title()} destination not found",
        )
    return destination


def _get_rule(db: Session, user_id: UUID, rule_id: UUID) -> SplitRule:
    rule = db.scalar(
        select(SplitRule).where(
            SplitRule.id == rule_id,
            SplitRule.user_id == user_id,
            SplitRule.deleted_at.is_(None),
        )
    )
    if rule is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Split rule not found")
    return rule


def _ensure_rule_destination_active(db: Session, rule: SplitRule) -> None:
    destination_id = rule.wallet_id if rule.destination_type == "wallet" else rule.beneficiary_id
    if destination_id is None:
        raise RuntimeError("Split rule destination is inconsistent with its destination type")
    _get_destination(db, rule.user_id, rule.destination_type, destination_id)


def _ensure_destination_available(
    db: Session,
    user_id: UUID,
    destination_type: DestinationType,
    destination_id: UUID,
    *,
    exclude_rule_id: UUID | None = None,
) -> None:
    destination_column = (
        SplitRule.wallet_id if destination_type == "wallet" else SplitRule.beneficiary_id
    )
    statement = select(SplitRule.id).where(
        SplitRule.user_id == user_id,
        destination_column == destination_id,
        SplitRule.deleted_at.is_(None),
    )
    if exclude_rule_id is not None:
        statement = statement.where(SplitRule.id != exclude_rule_id)
    if db.scalar(statement) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This destination already has a split rule",
        )


def _allocation_values(
    allocation: FixedAmountAllocation | PercentageAllocation,
) -> tuple[AllocationMethod, int | None, Decimal | None]:
    if isinstance(allocation, FixedAmountAllocation):
        return allocation.method, allocation.amount_minor, None
    return allocation.method, None, allocation.percentage


def _rule_response(db: Session, rule: SplitRule) -> SplitRuleResponse:
    destination_id = rule.wallet_id if rule.destination_type == "wallet" else rule.beneficiary_id
    if destination_id is None:
        raise RuntimeError("Split rule destination is inconsistent with its destination type")
    destination = _get_destination(
        db,
        rule.user_id,
        rule.destination_type,
        destination_id,
        include_archived=True,
    )
    if rule.allocation_method == "fixed_amount":
        if rule.amount_minor is None:
            raise RuntimeError("Fixed-amount split rule is missing its amount")
        allocation = FixedAmountAllocation(method="fixed_amount", amount_minor=rule.amount_minor)
    else:
        if rule.percentage is None:
            raise RuntimeError("Percentage split rule is missing its percentage")
        allocation = PercentageAllocation(method="percentage", percentage=rule.percentage)
    return SplitRuleResponse(
        id=rule.id,
        name=rule.name,
        destination_type=rule.destination_type,
        destination_id=destination_id,
        destination_name=destination.name,
        destination_category=destination.category,
        allocation=allocation,
        priority=rule.priority,
        status=rule.status,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This destination already has a split rule",
        ) from error


def _set_allocation(
    rule: SplitRule,
    allocation: FixedAmountAllocation | PercentageAllocation,
) -> None:
    method, amount_minor, percentage = _allocation_values(allocation)
    rule.allocation_method = method
    rule.amount_minor = amount_minor
    rule.percentage = percentage


def _audit_rule_change(
    db: Session,
    user: User,
    rule: SplitRule,
    action: str,
    changed_fields: list[str] | None = None,
) -> None:
    record_audit_event(
        db,
        user_id=user.id,
        actor_type="user",
        actor_user_id=user.id,
        action=action,
        entity_type="split_rule",
        entity_id=rule.id,
        details={
            "status": rule.status,
            "changed_fields": changed_fields or [],
        },
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SplitRuleResponse)
def create_split_rule(
    payload: SplitRuleCreateRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitRuleResponse:
    _get_destination(db, user.id, payload.destination_type, payload.destination_id)
    _ensure_destination_available(
        db,
        user.id,
        payload.destination_type,
        payload.destination_id,
    )
    destination_values = (
        {"wallet_id": payload.destination_id}
        if payload.destination_type == "wallet"
        else {"beneficiary_id": payload.destination_id}
    )
    method, amount_minor, percentage = _allocation_values(payload.allocation)
    rule = SplitRule(
        user_id=user.id,
        name=payload.name,
        destination_type=payload.destination_type,
        **destination_values,
        allocation_method=method,
        amount_minor=amount_minor,
        percentage=percentage,
        priority=payload.priority,
        status="draft",
    )
    db.add(rule)
    db.flush()
    _audit_rule_change(db, user, rule, "split_rule_created")
    _commit(db)
    return _rule_response(db, rule)


@router.get("", response_model=list[SplitRuleResponse])
def list_split_rules(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    rule_status: Annotated[RuleStatus | None, Query(alias="status")] = None,
) -> list[SplitRuleResponse]:
    statement = select(SplitRule).where(
        SplitRule.user_id == user.id,
        SplitRule.deleted_at.is_(None),
    )
    if rule_status is not None:
        statement = statement.where(SplitRule.status == rule_status)
    rules = db.scalars(
        statement.order_by(SplitRule.priority, SplitRule.created_at, SplitRule.id)
    )
    return [_rule_response(db, rule) for rule in rules]


@router.get("/{rule_id}", response_model=SplitRuleResponse)
def get_split_rule(
    rule_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitRuleResponse:
    return _rule_response(db, _get_rule(db, user.id, rule_id))


@router.patch("/{rule_id}", response_model=SplitRuleResponse)
def update_split_rule(
    rule_id: UUID,
    payload: SplitRuleUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitRuleResponse:
    rule = _get_rule(db, user.id, rule_id)
    changes = payload.model_dump(exclude_unset=True)
    destination_type = changes.get("destination_type", rule.destination_type)
    destination_id = changes.get(
        "destination_id",
        rule.wallet_id if rule.destination_type == "wallet" else rule.beneficiary_id,
    )
    if "destination_id" in changes:
        _get_destination(db, user.id, destination_type, destination_id)
        _ensure_destination_available(
            db,
            user.id,
            destination_type,
            destination_id,
            exclude_rule_id=rule.id,
        )
        rule.destination_type = destination_type
        rule.wallet_id = destination_id if destination_type == "wallet" else None
        rule.beneficiary_id = destination_id if destination_type == "beneficiary" else None
    if "name" in changes:
        rule.name = changes["name"]
    if payload.allocation is not None:
        _set_allocation(rule, payload.allocation)
        changes["allocation"] = True
    if "priority" in changes:
        rule.priority = changes["priority"]
    if changes:
        _audit_rule_change(
            db,
            user,
            rule,
            "split_rule_updated",
            sorted(changes),
        )
        _commit(db)
    return _rule_response(db, rule)


@router.post("/{rule_id}/activate", response_model=SplitRuleResponse)
def activate_split_rule(
    rule_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitRuleResponse:
    rule = _get_rule(db, user.id, rule_id)
    _ensure_rule_destination_active(db, rule)
    if rule.status == "paused":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Paused split rules must be resumed",
        )
    if rule.status != "active":
        rule.status = "active"
        _audit_rule_change(db, user, rule, "split_rule_activated", ["status"])
        _commit(db)
    return _rule_response(db, rule)


@router.post("/{rule_id}/resume", response_model=SplitRuleResponse)
def resume_split_rule(
    rule_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitRuleResponse:
    rule = _get_rule(db, user.id, rule_id)
    _ensure_rule_destination_active(db, rule)
    if rule.status != "paused":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only paused split rules can be resumed",
        )
    rule.status = "active"
    _audit_rule_change(db, user, rule, "split_rule_resumed", ["status"])
    _commit(db)
    return _rule_response(db, rule)


@router.post("/{rule_id}/pause", response_model=SplitRuleResponse)
def pause_split_rule(
    rule_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SplitRuleResponse:
    rule = _get_rule(db, user.id, rule_id)
    if rule.status == "draft":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Draft split rules cannot be paused",
        )
    if rule.status != "paused":
        rule.status = "paused"
        _audit_rule_change(db, user, rule, "split_rule_paused", ["status"])
        _commit(db)
    return _rule_response(db, rule)


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_split_rule(
    rule_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    rule = _get_rule(db, user.id, rule_id)
    rule.deleted_at = utc_now()
    _audit_rule_change(db, user, rule, "split_rule_deleted", ["deleted_at"])
    _commit(db)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
