from dataclasses import dataclass
from typing import Literal, Protocol

ProviderTransferStatus = Literal["pending", "success", "failed", "reversed", "otp"]
ProviderTransferEventStatus = Literal["success", "failed", "reversed"]


@dataclass(frozen=True)
class ProviderTransfer:
    reference: str
    status: ProviderTransferStatus
    transfer_code: str | None


@dataclass(frozen=True)
class ProviderTransferEvent:
    reference: str
    status: ProviderTransferEventStatus


class TransferProvider(Protocol):
    def create_transfer_recipient(
        self,
        *,
        name: str,
        bank_code: str,
        account_number: str,
    ) -> str: ...

    def initiate_transfer(
        self,
        *,
        amount_minor: int,
        recipient_code: str,
        reference: str,
        reason: str,
    ) -> ProviderTransfer: ...

    def verify_transfer(self, reference: str) -> ProviderTransfer | None: ...

    def parse_transfer_webhook(
        self,
        raw_body: bytes,
        signature: str | None,
    ) -> ProviderTransferEvent | None: ...
