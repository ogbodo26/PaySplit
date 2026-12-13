from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from paysplit_api.split_rules.models import DestinationType, RuleStatus

RuleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Priority = Annotated[int, Field(ge=1, le=10)]
PositiveAmount = Annotated[int, Field(gt=0, le=2**63 - 1)]
Percentage = Annotated[Decimal, Field(gt=0, le=100, max_digits=5, decimal_places=2)]


class FixedAmountAllocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["fixed_amount"]
    amount_minor: PositiveAmount


class PercentageAllocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["percentage"]
    percentage: Percentage


Allocation = Annotated[
    FixedAmountAllocation | PercentageAllocation,
    Field(discriminator="method"),
]


class SplitRuleCreateRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "Emergency savings",
                    "destination_type": "wallet",
                    "destination_id": "8fd27f2c-9904-4f4a-9c75-b0cd8858bfc2",
                    "allocation": {"method": "fixed_amount", "amount_minor": 250000},
                    "priority": 1,
                },
                {
                    "name": "Long-term savings",
                    "destination_type": "wallet",
                    "destination_id": "4fc1102c-08df-4c62-9c8d-86345f21b4bf",
                    "allocation": {"method": "percentage", "percentage": 10},
                    "priority": 2,
                },
            ]
        },
    )

    name: RuleName
    destination_type: DestinationType
    destination_id: UUID
    allocation: Allocation
    priority: Priority


class SplitRuleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: RuleName | None = None
    destination_type: DestinationType | None = None
    destination_id: UUID | None = None
    allocation: Allocation | None = None
    priority: Priority | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> "SplitRuleUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("At least one split-rule field must be provided")
        for field in ("name", "destination_type", "destination_id", "allocation", "priority"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be cleared")
        if ("destination_type" in self.model_fields_set) != (
            "destination_id" in self.model_fields_set
        ):
            raise ValueError("destination_type and destination_id must be updated together")
        return self


class SplitRuleResponse(BaseModel):
    id: UUID
    name: str
    destination_type: DestinationType
    destination_id: UUID
    destination_name: str
    destination_category: str
    allocation: Allocation
    priority: int
    status: RuleStatus
    created_at: datetime
    updated_at: datetime
