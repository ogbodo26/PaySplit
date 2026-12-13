from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from paysplit_api.auth.schemas import Name

Category = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
BankName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
BankCode = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{3}$"),
]
AccountNumber = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{10}$"),
]
PositiveAmount = Annotated[int, Field(gt=0, le=2**63 - 1)]


class WalletCreateRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "Emergency savings",
                    "category": "Savings",
                    "target_amount_minor": 5000000,
                }
            ]
        },
    )

    name: Name
    category: Category
    target_amount_minor: PositiveAmount | None = None


class WalletUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    category: Category | None = None
    target_amount_minor: PositiveAmount | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> "WalletUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("At least one Wallet field must be provided")
        for field in ("name", "category"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be cleared")
        return self


class WalletResponse(BaseModel):
    id: UUID
    name: str
    category: str
    target_amount_minor: int | None
    currency: str
    created_at: datetime
    updated_at: datetime


class WalletBalanceResponse(BaseModel):
    wallet_id: UUID
    currency: str
    balance_minor: int


class BeneficiaryCreateRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "Rent",
                    "category": "Housing",
                    "bank_name": "Example Bank",
                    "bank_code": "058",
                    "account_number": "1234567890",
                }
            ]
        },
    )

    name: Name
    category: Category
    bank_name: BankName
    bank_code: BankCode
    account_number: AccountNumber


class BeneficiaryUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    category: Category | None = None
    bank_name: BankName | None = None
    bank_code: BankCode | None = None
    account_number: AccountNumber | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> "BeneficiaryUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("At least one Beneficiary field must be provided")
        for field in ("name", "category", "bank_name", "bank_code", "account_number"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be cleared")
        if ("bank_name" in self.model_fields_set) != ("bank_code" in self.model_fields_set):
            raise ValueError("bank_name and bank_code must be updated together")
        return self


class BeneficiaryResponse(BaseModel):
    id: UUID
    name: str
    category: str
    bank_name: str
    bank_code: str
    masked_account_number: str
    created_at: datetime
    updated_at: datetime
