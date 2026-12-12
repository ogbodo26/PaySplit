from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class SalaryAccountResponse(BaseModel):
    id: UUID
    account_number: str
    account_name: str
    bank_name: str
    currency: str
    status: str
    created_at: datetime


class SalaryPayinResponse(BaseModel):
    id: UUID
    provider_reference: str
    amount_minor: int
    currency: str
    received_at: datetime
