import hashlib
import hmac
import json
from typing import Any
from urllib.parse import quote

import httpx

from paysplit_api.config import Settings, get_settings
from paysplit_api.salary.providers.base import ProviderPayin, ProviderSalaryAccount
from paysplit_api.transfers.providers.base import (
    ProviderTransfer,
    ProviderTransferEvent,
    ProviderTransferEventStatus,
    ProviderTransferStatus,
)

PAYSTACK_API_URL = "https://api.paystack.co"
MAX_AMOUNT_MINOR = 2**63 - 1


class PaystackError(Exception):
    pass


class PaystackNotConfigured(PaystackError):
    pass


class PaystackUnavailable(PaystackError):
    pass


class PaystackResponseError(PaystackError):
    pass


class PaystackRequestRejected(PaystackResponseError):
    pass


class InvalidPaystackSignature(PaystackError):
    pass


class InvalidPaystackPayload(PaystackError):
    pass


class PaystackProvider:
    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.transport = transport

    def provision_salary_account(
        self,
        *,
        email: str,
        first_name: str,
        last_name: str,
        phone_number: str,
    ) -> ProviderSalaryAccount:
        existing_customer = self._request(
            "GET",
            f"/customer/{quote(email, safe='')}",
            allow_not_found=True,
        )
        if existing_customer is None:
            existing_customer = self._request(
                "POST",
                "/customer",
                json_body={
                    "email": email,
                    "first_name": first_name,
                    "last_name": last_name,
                    "phone": phone_number,
                },
            )
        customer_data = self._data_object(existing_customer, "customer")
        customer_code = customer_data.get("customer_code")
        if (
            not isinstance(customer_code, str)
            or not customer_code.strip()
            or len(customer_code) > 64
        ):
            raise PaystackResponseError("Paystack customer response is missing its customer code")
        customer_id = customer_data.get("id")
        if type(customer_id) is not int or customer_id <= 0:
            raise PaystackResponseError("Paystack customer response is missing its customer ID")

        accounts_response = self._request(
            "GET",
            "/dedicated_account",
            params={"customer": str(customer_id)},
            allow_not_found=True,
        )
        account = self._find_existing_account(accounts_response, customer_code)
        if account is None:
            account_response = self._request(
                "POST",
                "/dedicated_account",
                json_body={"customer": customer_code},
            )
            account = self._data_object(account_response, "dedicated account")
        return self._parse_account(account, customer_code)

    def parse_payin_webhook(
        self,
        raw_body: bytes,
        signature: str | None,
    ) -> ProviderPayin | None:
        self._verify_webhook_signature(raw_body, signature)

        try:
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InvalidPaystackPayload("Paystack webhook body is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise InvalidPaystackPayload("Paystack webhook body must be an object")
        if payload.get("event") != "charge.success":
            return None

        data = payload.get("data")
        if not isinstance(data, dict):
            raise InvalidPaystackPayload("Paystack charge webhook is missing transaction data")
        if data.get("status") != "success":
            return None

        customer = data.get("customer")
        customer_code = customer.get("customer_code") if isinstance(customer, dict) else None
        reference = data.get("reference")
        amount = data.get("amount")
        currency = data.get("currency")
        if (
            not isinstance(customer_code, str)
            or not customer_code.strip()
            or len(customer_code) > 64
        ):
            raise InvalidPaystackPayload("Paystack charge webhook is missing its customer code")
        if (
            not isinstance(reference, str)
            or not reference.strip()
            or len(reference) > 128
        ):
            raise InvalidPaystackPayload("Paystack charge webhook has an invalid reference")
        if type(amount) is not int or not 0 < amount <= MAX_AMOUNT_MINOR:
            raise InvalidPaystackPayload("Paystack charge webhook has an invalid amount")
        if not isinstance(currency, str):
            raise InvalidPaystackPayload("Paystack charge webhook is missing its currency")
        if currency != "NGN":
            return None

        return ProviderPayin(
            customer_code=customer_code,
            reference=reference,
            amount_minor=amount,
            currency=currency,
        )

    def create_transfer_recipient(
        self,
        *,
        name: str,
        bank_code: str,
        account_number: str,
    ) -> str:
        if (
            not name.strip()
            or len(name) > 100
            or len(bank_code) != 3
            or not bank_code.isdecimal()
            or len(account_number) != 10
            or not account_number.isdecimal()
        ):
            raise ValueError("Invalid Nigerian transfer-recipient details")
        response = self._request(
            "POST",
            "/transferrecipient",
            json_body={
                "type": "nuban",
                "name": name,
                "account_number": account_number,
                "bank_code": bank_code,
                "currency": "NGN",
            },
        )
        if response is None:
            raise PaystackResponseError("Paystack transfer recipient response is invalid")
        data = self._data_object(response, "transfer recipient")
        recipient_code = data.get("recipient_code")
        if (
            not isinstance(recipient_code, str)
            or not recipient_code.strip()
            or len(recipient_code) > 100
        ):
            raise PaystackResponseError("Paystack transfer recipient response is invalid")
        return recipient_code

    def initiate_transfer(
        self,
        *,
        amount_minor: int,
        recipient_code: str,
        reference: str,
        reason: str,
    ) -> ProviderTransfer:
        if (
            type(amount_minor) is not int
            or not 0 < amount_minor <= MAX_AMOUNT_MINOR
            or not recipient_code.strip()
            or len(recipient_code) > 100
            or not reference.strip()
            or len(reference) > 100
            or not reason.strip()
            or len(reason) > 100
        ):
            raise ValueError("Invalid Paystack transfer details")
        response = self._request(
            "POST",
            "/transfer",
            json_body={
                "source": "balance",
                "amount": amount_minor,
                "recipient": recipient_code,
                "reference": reference,
                "reason": reason,
                "currency": "NGN",
            },
        )
        if response is None:
            raise PaystackResponseError("Paystack transfer response is invalid")
        return self._parse_transfer_response(response, reference)

    def verify_transfer(self, reference: str) -> ProviderTransfer | None:
        response = self._request(
            "GET",
            f"/transfer/verify/{quote(reference, safe='')}",
            allow_not_found=True,
        )
        if response is None:
            return None
        return self._parse_transfer_response(response, reference)

    def parse_transfer_webhook(
        self,
        raw_body: bytes,
        signature: str | None,
    ) -> ProviderTransferEvent | None:
        self._verify_webhook_signature(raw_body, signature)
        try:
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InvalidPaystackPayload(
                "Paystack transfer webhook body is not valid JSON"
            ) from exc
        if not isinstance(payload, dict):
            raise InvalidPaystackPayload("Paystack transfer webhook body must be an object")

        event_status: ProviderTransferEventStatus | None = {
            "transfer.success": "success",
            "transfer.failed": "failed",
            "transfer.reversed": "reversed",
        }.get(payload.get("event"))
        if event_status is None:
            return None
        data = payload.get("data")
        reference = data.get("reference") if isinstance(data, dict) else None
        if not isinstance(reference, str) or not reference.strip() or len(reference) > 100:
            raise InvalidPaystackPayload("Paystack transfer webhook has an invalid reference")
        return ProviderTransferEvent(reference=reference, status=event_status)

    def _verify_webhook_signature(self, raw_body: bytes, signature: str | None) -> None:
        expected = hmac.new(self._secret(), raw_body, hashlib.sha512).hexdigest()
        try:
            received_signature = signature.encode("ascii") if signature is not None else b""
        except UnicodeEncodeError as exc:
            raise InvalidPaystackSignature("Invalid Paystack signature") from exc
        if not hmac.compare_digest(expected.encode("ascii"), received_signature):
            raise InvalidPaystackSignature("Invalid Paystack signature")

    @classmethod
    def _parse_transfer_response(
        cls,
        payload: dict[str, Any],
        reference: str,
    ) -> ProviderTransfer:
        data = cls._data_object(payload, "transfer")
        returned_reference = data.get("reference")
        status_value = data.get("status")
        transfer_code = data.get("transfer_code")
        allowed_statuses: tuple[ProviderTransferStatus, ...] = (
            "pending",
            "success",
            "failed",
            "reversed",
            "otp",
        )
        if (
            returned_reference != reference
            or status_value not in allowed_statuses
            or (
                transfer_code is not None
                and (
                    not isinstance(transfer_code, str)
                    or not transfer_code.strip()
                    or len(transfer_code) > 100
                )
            )
        ):
            raise PaystackResponseError("Paystack transfer response is invalid")
        return ProviderTransfer(
            reference=reference,
            status=status_value,
            transfer_code=transfer_code,
        )

    def _secret(self) -> bytes:
        if self.settings.paystack_secret_key is None:
            raise PaystackNotConfigured("Paystack secret key is not configured")
        return self.settings.paystack_secret_key.get_secret_value().encode()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_not_found: bool = False,
    ) -> dict[str, Any] | None:
        secret = self._secret().decode()
        try:
            with httpx.Client(
                base_url=PAYSTACK_API_URL,
                headers={"Authorization": f"Bearer {secret}"},
                timeout=httpx.Timeout(15.0, connect=5.0),
                transport=self.transport,
            ) as client:
                response = client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                )
        except httpx.TimeoutException as exc:
            raise PaystackUnavailable("Paystack request timed out") from exc
        except httpx.RequestError as exc:
            raise PaystackUnavailable("Paystack could not be reached") from exc

        if response.status_code == 404 and allow_not_found:
            return None
        if response.status_code == 429 or response.status_code >= 500:
            raise PaystackUnavailable(f"Paystack returned HTTP {response.status_code}")
        if not response.is_success:
            if response.status_code in (400, 422):
                raise PaystackRequestRejected(
                    f"Paystack rejected the {method} request with HTTP {response.status_code}"
                )
            raise PaystackResponseError(f"Paystack returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise PaystackResponseError("Paystack returned invalid JSON") from exc
        if not isinstance(payload, dict) or payload.get("status") is not True:
            raise PaystackResponseError("Paystack returned an unsuccessful response")
        return payload

    @staticmethod
    def _data_object(payload: dict[str, Any] | None, resource: str) -> dict[str, Any]:
        data = payload.get("data") if payload is not None else None
        if not isinstance(data, dict):
            raise PaystackResponseError(f"Paystack {resource} response is invalid")
        return data

    @staticmethod
    def _find_existing_account(
        payload: dict[str, Any] | None,
        customer_code: str,
    ) -> dict[str, Any] | None:
        data = payload.get("data") if payload is not None else None
        if isinstance(data, list):
            for account in data:
                if not isinstance(account, dict):
                    raise PaystackResponseError("Paystack dedicated account list is invalid")
                customer = account.get("customer")
                if not isinstance(customer, dict) or not isinstance(
                    customer.get("customer_code"),
                    str,
                ):
                    raise PaystackResponseError("Paystack dedicated account list is invalid")
                if customer.get("customer_code") == customer_code:
                    return account
            return None
        if isinstance(data, dict):
            customer = data.get("customer")
            if not isinstance(customer, dict) or not isinstance(
                customer.get("customer_code"),
                str,
            ):
                raise PaystackResponseError("Paystack dedicated account response is invalid")
            if customer.get("customer_code") == customer_code:
                return data
        if data in (None, []):
            return None
        raise PaystackResponseError("Paystack dedicated account list is invalid")

    @staticmethod
    def _parse_account(
        data: dict[str, Any],
        customer_code: str,
    ) -> ProviderSalaryAccount:
        bank = data.get("bank")
        bank_name = bank.get("name") if isinstance(bank, dict) else None
        account_number = data.get("account_number")
        account_name = data.get("account_name")
        currency = data.get("currency")
        customer = data.get("customer")
        returned_customer_code = (
            customer.get("customer_code") if isinstance(customer, dict) else customer_code
        )
        if (
            data.get("assigned") is not True
            or data.get("active") is not True
            or returned_customer_code != customer_code
            or not isinstance(account_number, str)
            or len(account_number) != 10
            or not account_number.isdecimal()
            or not isinstance(account_name, str)
            or not account_name.strip()
            or len(account_name) > 128
            or not isinstance(bank_name, str)
            or not bank_name.strip()
            or len(bank_name) > 64
            or currency != "NGN"
        ):
            raise PaystackResponseError("Paystack dedicated account response is invalid")
        return ProviderSalaryAccount(
            customer_code=customer_code,
            account_number=account_number,
            account_name=account_name,
            bank_name=bank_name,
            currency=currency,
        )


def get_salary_account_provider() -> PaystackProvider:
    return PaystackProvider()
