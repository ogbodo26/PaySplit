from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from paysplit_api.kyc.providers.base import IdentityDocumentType, VerificationStatus


class VerificationStartRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"document_type": "bvn"}]},
    )

    document_type: IdentityDocumentType


class VerificationResponse(BaseModel):
    id: UUID
    document_type: IdentityDocumentType
    status: VerificationStatus
    provider_status: str | None
    created_at: datetime
    updated_at: datetime


class VerificationStartResponse(VerificationResponse):
    verification_url: str
