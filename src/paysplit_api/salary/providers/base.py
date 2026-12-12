from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ProviderSalaryAccount:
    customer_code: str
    account_number: str
    account_name: str
    bank_name: str
    currency: str


@dataclass(frozen=True)
class ProviderPayin:
    customer_code: str
    reference: str
    amount_minor: int
    currency: str


class SalaryAccountProvider(Protocol):
    def provision_salary_account(
        self,
        *,
        email: str,
        first_name: str,
        last_name: str,
        phone_number: str,
    ) -> ProviderSalaryAccount: ...

    def parse_payin_webhook(
        self,
        raw_body: bytes,
        signature: str | None,
    ) -> ProviderPayin | None: ...
