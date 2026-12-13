from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class AdminUserResponse(BaseModel):
    id: UUID
    first_name: str
    last_name: str
    email: str
    email_verified: bool
    country: str | None
    is_admin: bool
    created_at: datetime


class AdminTransactionResponse(BaseModel):
    id: UUID
    user_id: UUID
    salary_payin_id: UUID | None
    transaction_type: str
    currency: str
    amount_minor: int
    debit_total_minor: int
    credit_total_minor: int
    posted_at: datetime


class AdminTransactionPageResponse(BaseModel):
    items: list[AdminTransactionResponse]
    total: int
    limit: int
    offset: int


class SandboxPayinCreateRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"amount_minor": 100000}]},
    )

    amount_minor: int = Field(gt=0, le=9_223_372_036_854_775_807)


class SandboxPayinResponse(BaseModel):
    id: UUID
    provider_reference: str
    amount_minor: int
    currency: str
    received_at: datetime
    split_execution_id: UUID | None
    split_execution_status: str | None
