from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from paysplit_api.transfers.models import BeneficiaryTransferStatus

TransactionKind = Literal[
    "salary_payin",
    "wallet_allocation",
    "beneficiary_reservation",
    "beneficiary_settlement",
    "beneficiary_release",
    "other",
]


class TransactionEntryResponse(BaseModel):
    ledger_account_id: UUID
    account_role: Literal["salary", "wallet", "transfer_hold"]
    side: Literal["debit", "credit"]
    amount_minor: int


class TransactionHistoryItemResponse(BaseModel):
    id: UUID
    posted_at: datetime
    currency: Literal["NGN"]
    transaction_type: TransactionKind
    amount_minor: int
    direction: Literal["debit", "credit", "internal"]
    salary_payin_id: UUID | None
    execution_id: UUID | None
    execution_item_id: UUID | None
    transfer_reference: str | None
    transfer_status: BeneficiaryTransferStatus | None
    entries: list[TransactionEntryResponse]


class TransactionHistoryPageResponse(BaseModel):
    items: list[TransactionHistoryItemResponse]
    total: int
    limit: int
    offset: int
