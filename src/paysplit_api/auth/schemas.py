from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    model_validator,
)

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Password = Annotated[str, StringConstraints(min_length=12, max_length=128)]


class RegisterRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "first_name": "Ari",
                    "last_name": "User",
                    "email": "ari@example.com",
                    "password": "replace-with-a-strong-password",
                    "confirm_password": "replace-with-a-strong-password",
                }
            ]
        }
    )

    first_name: Name
    last_name: Name
    email: EmailStr
    password: Password
    confirm_password: Password

    @model_validator(mode="after")
    def passwords_match(self) -> "RegisterRequest":
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm password must match")
        return self


class VerifyEmailRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"token": "<verification-token-from-email>"}]},
    )

    token: Annotated[str, Field(min_length=20, max_length=256)]


class ResendVerificationRequest(BaseModel):
    email: EmailStr


class LoginRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"email": "ari@example.com", "password": "replace-with-your-password"}
            ]
        }
    )

    email: EmailStr
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class PasswordResetRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"email": "ari@example.com"}]},
    )

    email: EmailStr


class PasswordResetConfirmRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "token": "<reset-token-from-email>",
                    "password": "replace-with-a-strong-password",
                    "confirm_password": "replace-with-a-strong-password",
                }
            ]
        }
    )

    token: Annotated[str, Field(min_length=20, max_length=256)]
    password: Password
    confirm_password: Password

    @model_validator(mode="after")
    def passwords_match(self) -> "PasswordResetConfirmRequest":
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm password must match")
        return self


class MessageResponse(BaseModel):
    message: str


class UserResponse(BaseModel):
    id: UUID
    first_name: str
    last_name: str
    email: EmailStr
    email_verified: bool


class SessionResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    user: UserResponse
