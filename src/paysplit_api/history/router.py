import csv
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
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
MAX_STATEMENT_TRANSACTIONS = 10_000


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


def _statement_transactions(
    db: Session,
    *,
    user_id: UUID,
    start_date: date,
    end_date: date,
) -> list[TransactionHistoryItemResponse]:
    if start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="start_date must be on or before end_date",
        )

    start_at = datetime.combine(start_date, time.min, tzinfo=UTC)
    end_at = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=UTC)
    transaction_ids = _owned_transaction_ids(user_id)
    matching = select(LedgerTransaction).where(
        LedgerTransaction.id.in_(transaction_ids),
        LedgerTransaction.posted_at >= start_at,
        LedgerTransaction.posted_at < end_at,
    )
    count = db.scalar(
        select(func.count(LedgerTransaction.id)).where(
            LedgerTransaction.id.in_(transaction_ids),
            LedgerTransaction.posted_at >= start_at,
            LedgerTransaction.posted_at < end_at,
        )
    ) or 0
    if count > MAX_STATEMENT_TRANSACTIONS:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"Statement contains more than {MAX_STATEMENT_TRANSACTIONS} transactions; "
                "request a shorter date range"
            ),
        )

    transactions = list(
        db.scalars(
            matching.order_by(LedgerTransaction.posted_at, LedgerTransaction.id)
        )
    )
    return _transaction_responses(db, user_id=user_id, transactions=transactions)


def _statement_totals(
    transactions: list[TransactionHistoryItemResponse],
) -> dict[str, int]:
    return {
        direction: sum(
            transaction.amount_minor
            for transaction in transactions
            if transaction.direction == direction
        )
        for direction in ("debit", "credit", "internal")
    }


def _format_amount(amount_minor: int) -> str:
    return f"NGN {Decimal(amount_minor) / Decimal(100):,.2f}"


def _attachment_response(
    content: bytes | str,
    *,
    media_type: str,
    filename: str,
) -> Response:
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


def _csv_statement(
    transactions: list[TransactionHistoryItemResponse],
) -> str:
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(
        [
            "record_type",
            "posted_at",
            "transaction_id",
            "transaction_type",
            "direction",
            "amount_minor",
            "currency",
            "salary_payin_id",
            "execution_id",
            "transfer_reference",
            "transfer_status",
        ]
    )
    for transaction in transactions:
        writer.writerow(
            [
                "transaction",
                transaction.posted_at.isoformat(),
                transaction.id,
                transaction.transaction_type,
                transaction.direction,
                transaction.amount_minor,
                transaction.currency,
                transaction.salary_payin_id or "",
                transaction.execution_id or "",
                transaction.transfer_reference or "",
                transaction.transfer_status or "",
            ]
        )
    for direction, amount_minor in _statement_totals(transactions).items():
        writer.writerow(
            [
                "summary",
                "",
                "",
                f"{direction}_total",
                direction,
                amount_minor,
                "NGN",
                "",
                "",
                "",
                "",
            ]
        )
    return output.getvalue()


def _pdf_statement(
    transactions: list[TransactionHistoryItemResponse],
    *,
    start_date: date,
    end_date: date,
) -> bytes:
    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        leftMargin=28,
        rightMargin=28,
        topMargin=28,
        bottomMargin=28,
        title="PaySplit statement",
    )
    styles = getSampleStyleSheet()
    totals = _statement_totals(transactions)
    rows = [["Posted (UTC)", "Type", "Direction", "Amount", "Transfer reference", "Status"]]
    rows.extend(
        [
            transaction.posted_at.strftime("%Y-%m-%d %H:%M"),
            transaction.transaction_type.replace("_", " ").title(),
            transaction.direction.title(),
            _format_amount(transaction.amount_minor),
            transaction.transfer_reference or "",
            transaction.transfer_status or "",
        ]
        for transaction in transactions
    )
    table = Table(
        rows,
        repeatRows=1,
        colWidths=[100, 120, 75, 100, 180, 75],
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#183153")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#B8C2CC")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F2F5F8")]),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story = [
        Paragraph("PaySplit account statement", styles["Title"]),
        Paragraph(
            f"Period: {start_date.isoformat()} to {end_date.isoformat()} (UTC)",
            styles["Normal"],
        ),
        Spacer(1, 10),
        Paragraph(
            "Totals — "
            f"Debits: {_format_amount(totals['debit'])}; "
            f"Credits: {_format_amount(totals['credit'])}; "
            f"Internal movements: {_format_amount(totals['internal'])}",
            styles["Normal"],
        ),
        Spacer(1, 10),
        table,
    ]
    document.build(story)
    return output.getvalue()


def _pdf_receipt(transaction: TransactionHistoryItemResponse) -> bytes:
    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        title="PaySplit transaction receipt",
    )
    styles = getSampleStyleSheet()
    entries = [["Account", "Side", "Amount"]]
    entries.extend(
        [
            entry.account_role.replace("_", " ").title(),
            entry.side.title(),
            _format_amount(entry.amount_minor),
        ]
        for entry in transaction.entries
    )
    table = Table(entries, repeatRows=1, colWidths=[180, 100, 150])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#183153")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#B8C2CC")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    story = [
        Paragraph("PaySplit transaction receipt", styles["Title"]),
        Paragraph(f"Transaction ID: {transaction.id}", styles["Normal"]),
        Paragraph(
            f"Posted (UTC): {transaction.posted_at.isoformat()}",
            styles["Normal"],
        ),
        Paragraph(
            "Type: "
            f"{transaction.transaction_type.replace('_', ' ').title()}",
            styles["Normal"],
        ),
        Paragraph(
            f"Amount: {_format_amount(transaction.amount_minor)} "
            f"({transaction.direction})",
            styles["Normal"],
        ),
        Paragraph(
            f"Salary pay-in ID: {transaction.salary_payin_id or 'N/A'}",
            styles["Normal"],
        ),
        Paragraph(
            f"Transfer reference: {transaction.transfer_reference or 'N/A'}",
            styles["Normal"],
        ),
        Paragraph(
            f"Transfer status: {transaction.transfer_status or 'N/A'}",
            styles["Normal"],
        ),
        Spacer(1, 12),
        table,
    ]
    document.build(story)
    return output.getvalue()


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


@router.get(
    "/transactions/{transaction_id}/receipt.pdf",
    response_class=Response,
)
def download_transaction_receipt(
    transaction_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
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
    receipt = _transaction_responses(
        db,
        user_id=user.id,
        transactions=[transaction],
    )[0]
    return _attachment_response(
        _pdf_receipt(receipt),
        media_type="application/pdf",
        filename=f"paysplit-receipt-{transaction.id}.pdf",
    )


@router.get("/statements.csv", response_class=Response)
def download_csv_statement(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    start_date: Annotated[date, Query()],
    end_date: Annotated[date, Query()],
) -> Response:
    transactions = _statement_transactions(
        db,
        user_id=user.id,
        start_date=start_date,
        end_date=end_date,
    )
    return _attachment_response(
        _csv_statement(transactions),
        media_type="text/csv",
        filename=f"paysplit-statement-{start_date.isoformat()}-to-{end_date.isoformat()}.csv",
    )


@router.get("/statements.pdf", response_class=Response)
def download_pdf_statement(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    start_date: Annotated[date, Query()],
    end_date: Annotated[date, Query()],
) -> Response:
    transactions = _statement_transactions(
        db,
        user_id=user.id,
        start_date=start_date,
        end_date=end_date,
    )
    return _attachment_response(
        _pdf_statement(transactions, start_date=start_date, end_date=end_date),
        media_type="application/pdf",
        filename=f"paysplit-statement-{start_date.isoformat()}-to-{end_date.isoformat()}.pdf",
    )
