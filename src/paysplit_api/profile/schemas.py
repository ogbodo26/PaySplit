from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, StringConstraints, model_validator

from paysplit_api.auth.schemas import Name

PhoneNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=32)]


class ProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "first_name": "Ari",
                    "last_name": "User",
                    "phone_number": "+2348031234567",
                }
            ]
        }
    )

    first_name: Name | None = None
    last_name: Name | None = None
    phone_number: PhoneNumber | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> "ProfileUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("At least one profile field must be provided")
        for field in ("first_name", "last_name"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be cleared")
        return self


class ProfileResponse(BaseModel):
    id: UUID
    first_name: str
    last_name: str
    email: EmailStr
    country: str | None
    phone_number: str | None
