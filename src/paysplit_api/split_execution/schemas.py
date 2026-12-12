from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from paysplit_api.split_execution.models import ExecutionItemStatus, ExecutionStatus
from paysplit_api.split_rules.models import DestinationType
from paysplit_api.transfers.models import BeneficiaryTransferStatus


class PlannedAllocationResponse(BaseModel):
    rule_id: UUID
    rule_name: str
    destination_type: DestinationType
    destination_id: UUID
    destination_name: str
    destination_category: str
    priority: int
    requested_amount_minor: int
    available_before_minor: int
    planned_amount_minor: int
    status: Literal[
        "planned",
        "skipped_insufficient_funds",
        "skipped_destination_unavailable",
        "skipped_rounded_to_zero",
        "skipped_provider_unavailable",
        "skipped_financial_eligibility",
    ]


class SplitPreviewResponse(BaseModel):
    salary_payin_id: UUID
    currency: Literal["NGN"]
    salary_amount_minor: int
    total_planned_amount_minor: int
    remaining_amount_minor: int
    allocations: list[PlannedAllocationResponse]


class SplitExecutionItemResponse(BaseModel):
    rule_id: UUID
    rule_name: str
    destination_type: DestinationType
    destination_id: UUID
    destination_name: str
    destination_category: str
    priority: int
    requested_amount_minor: int
    actual_amount_minor: int
    status: ExecutionItemStatus
    reason: str | None
    ledger_transaction_id: UUID | None
    transfer_status: BeneficiaryTransferStatus | None
    transfer_reference: str | None


class SplitExecutionResponse(BaseModel):
    id: UUID
    salary_payin_id: UUID | None
    currency: Literal["NGN"]
    trigger_type: Literal["automatic", "manual"]
    status: ExecutionStatus
    salary_amount_minor: int
    starting_available_minor: int
    total_wallet_allocated_minor: int
    total_beneficiary_allocated_minor: int
    remaining_amount_minor: int
    created_at: datetime
    allocations: list[SplitExecutionItemResponse]


class SplitExecutionSummaryResponse(BaseModel):
    id: UUID
    salary_payin_id: UUID | None
    currency: Literal["NGN"]
    trigger_type: Literal["automatic", "manual"]
    status: ExecutionStatus
    salary_amount_minor: int
    total_wallet_allocated_minor: int
    total_beneficiary_allocated_minor: int
    remaining_amount_minor: int
    created_at: datetime


class SplitExecutionHistoryPageResponse(BaseModel):
    items: list[SplitExecutionSummaryResponse]
    total: int
    limit: int
    offset: int
