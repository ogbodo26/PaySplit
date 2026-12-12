from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class IdentityDocumentType(StrEnum):
    BVN = "bvn"
    NIN = "nin"


class VerificationStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    PENDING_REVIEW = "pending_review"
    ACTION_REQUIRED = "action_required"
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True)
class VerificationSession:
    provider_reference: str
    session_code: str
    verification_url: str


@dataclass(frozen=True)
class VerificationResult:
    provider_reference: str
    provider_status: str
    status: VerificationStatus


class VerificationProvider(Protocol):
    def start_verification(
        self,
        *,
        document_type: IdentityDocumentType,
    ) -> VerificationSession: ...

    def get_result(
        self,
        provider_reference: str,
        document_type: IdentityDocumentType,
    ) -> VerificationResult: ...

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> str: ...
