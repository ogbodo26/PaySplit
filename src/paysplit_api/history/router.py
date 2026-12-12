from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User
from paysplit_api.database import get_db
from paysplit_api.history.schemas import (
    TransactionHistoryItemResponse,
    TransactionHistoryPageResponse,
)
from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.split_execution.models import SplitExecutionItem
from paysplit_api.transfers.models import BeneficiaryTransfer

router = APIRouter(tags=["Transaction history"])


def _owned_transaction_ids(user_id: UUID):
    return (
        select(LedgerEntry.ledger_transaction_id)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.ledger_account_id)
        .where(LedgerAccount.user_id == user_id)
    )


def _transaction_responses(
    db: Session,
    *,
    user_id: UUID,
    transactions: list[LedgerTransaction],
) -> list[TransactionHistoryItemResponse]:
    transaction_ids = [transaction.id for transaction in transactions]
    if not transaction_ids:
        return []

    execution_items = list(
        db.scalars(
            select(SplitExecutionItem).where(
                SplitExecutionItem.ledger_transaction_id.in_(transaction_ids),
            )
        )
    )
    items_by_transaction_id = {
        item.ledger_transaction_id: item
        for item in execution_items
        if item.ledger_transaction_id is not None
    }
    items_by_id = {item.id: item for item in execution_items}
    execution_item_ids = [item.id for item in execution_items]
    transfer_filter = or_(
        BeneficiaryTransfer.settlement_ledger_transaction_id.in_(transaction_ids),
        BeneficiaryTransfer.release_ledger_transaction_id.in_(transaction_ids),
        BeneficiaryTransfer.execution_item_id.in_(execution_item_ids),
    )
    transfers = list(db.scalars(select(BeneficiaryTransfer).where(transfer_filter)))
    transfers_by_transaction_id: dict[UUID, BeneficiaryTransfer] = {}
    for transfer in transfers:
        if transfer.settlement_ledger_transaction_id is not None:
            transfers_by_transaction_id[transfer.settlement_ledger_transaction_id] = transfer
        if transfer.release_ledger_transaction_id is not None:
            transfers_by_transaction_id[transfer.release_ledger_transaction_id] = transfer
        item = items_by_id.get(transfer.execution_item_id)
        if item is not None and item.ledger_transaction_id is not None:
            transfers_by_transaction_id[item.ledger_transaction_id] = transfer

    entries_by_transaction_id: dict[UUID, list[tuple[LedgerEntry, LedgerAccount]]] = {}
    for entry, account in db.execute(
        select(LedgerEntry, LedgerAccount)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.ledger_account_id)
        .where(
            LedgerEntry.ledger_transaction_id.in_(transaction_ids),
            LedgerAccount.user_id == user_id,
        )
        .order_by(LedgerAccount.id, LedgerEntry.id)
    ):
        entries_by_transaction_id.setdefault(entry.ledger_transaction_id, []).append(
            (entry, account)
        )

    responses = []
    for transaction in transactions:
        entries = entries_by_transaction_id.get(transaction.id, [])
        if not entries:
            raise RuntimeError("Owned ledger transaction has no user ledger entries")

        item = items_by_transaction_id.get(transaction.id)
        transfer = transfers_by_transaction_id.get(transaction.id)
        if transaction.salary_payin_id is not None:
            transaction_type = "salary_payin"
        elif item is not None:
            transaction_type = (
                "wallet_allocation"
                if item.destination_type == "wallet"
                else "beneficiary_reservation"
            )
        elif (
            transfer is not None
            and transfer.settlement_ledger_transaction_id == transaction.id
        ):
            transaction_type = "beneficiary_settlement"
        elif transfer is not None and transfer.release_ledger_transaction_id == transaction.id:
            transaction_type = "beneficiary_release"
        else:
            transaction_type = "other"

        debits = sum(entry.amount_minor for entry, _ in entries if entry.side == "debit")
        credits = sum(entry.amount_minor for entry, _ in entries if entry.side == "credit")
        direction = (
            "internal"
            if debits == credits
            else "debit"
            if debits > credits
            else "credit"
        )
        responses.append(
            TransactionHistoryItemResponse(
                id=transaction.id,
                posted_at=transaction.posted_at,
                currency=transaction.currency,
                transaction_type=transaction_type,
                amount_minor=max(debits, credits),
                direction=direction,
                salary_payin_id=transaction.salary_payin_id,
                execution_id=item.execution_id if item is not None else None,
                execution_item_id=item.id if item is not None else None,
                transfer_reference=transfer.reference if transfer is not None else None,
                transfer_status=transfer.status if transfer is not None else None,
                entries=[
                    {
                        "ledger_account_id": account.id,
                        "account_role": (
                            "salary"
                            if account.salary_account_id is not None
                            else "wallet"
                            if account.wallet_id is not None
                            else "transfer_hold"
                        ),
                        "side": entry.side,
                        "amount_minor": entry.amount_minor,
                    }
                    for entry, account in entries
                ],
            )
        )
    return responses


@router.get("/transactions", response_model=TransactionHistoryPageResponse)
def list_transactions(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    start_date: date | None = None,
    end_date: date | None = None,
) -> TransactionHistoryPageResponse:
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="start_date must be on or before end_date",
        )

    transaction_ids = _owned_transaction_ids(user.id)
    statement = select(LedgerTransaction).where(
        LedgerTransaction.id.in_(transaction_ids)
    )
    if start_date is not None:
        start_at = datetime.combine(start_date, time.min, tzinfo=UTC)
        statement = statement.where(LedgerTransaction.posted_at >= start_at)
    if end_date is not None:
        end_at = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=UTC)
        statement = statement.where(LedgerTransaction.posted_at < end_at)

    count_statement = select(func.count(LedgerTransaction.id)).where(
        LedgerTransaction.id.in_(transaction_ids)
    )
    if start_date is not None:
        count_statement = count_statement.where(
            LedgerTransaction.posted_at >= datetime.combine(
                start_date,
                time.min,
                tzinfo=UTC,
            )
        )
    if end_date is not None:
        count_statement = count_statement.where(
            LedgerTransaction.posted_at < datetime.combine(
                end_date + timedelta(days=1),
                time.min,
                tzinfo=UTC,
            )
        )
    total = db.scalar(count_statement) or 0
    transactions = list(
        db.scalars(
            statement.order_by(
                LedgerTransaction.posted_at.desc(),
                LedgerTransaction.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    )
    return TransactionHistoryPageResponse(
        items=_transaction_responses(db, user_id=user.id, transactions=transactions),
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/transactions/{transaction_id}",
    response_model=TransactionHistoryItemResponse,
)
def get_transaction(
    transaction_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> TransactionHistoryItemResponse:
    transaction = db.scalar(
        select(LedgerTransaction).where(
            LedgerTransaction.id == transaction_id,
            LedgerTransaction.id.in_(_owned_transaction_ids(user.id)),
        )
    )
    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transaction not found",
        )
    return _transaction_responses(
        db,
        user_id=user.id,
        transactions=[transaction],
    )[0]
