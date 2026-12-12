from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from paysplit_api.split_rules.models import DestinationType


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
    ]


class SplitPreviewResponse(BaseModel):
    salary_payin_id: UUID
    currency: Literal["NGN"]
    salary_amount_minor: int
    total_planned_amount_minor: int
    remaining_amount_minor: int
    allocations: list[PlannedAllocationResponse]
