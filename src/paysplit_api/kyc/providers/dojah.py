import hashlib
import hmac
import json
from typing import Any
from urllib.parse import quote

import httpx

from paysplit_api.config import Settings, get_settings
from paysplit_api.kyc.providers.base import (
    IdentityDocumentType,
    VerificationResult,
    VerificationSession,
    VerificationStatus,
)


class VerificationProviderError(Exception):
    pass


class ProviderNotConfigured(VerificationProviderError):
    pass


class ProviderUnavailable(VerificationProviderError):
    pass


class ProviderResponseError(VerificationProviderError):
    pass


class InvalidWebhookSignature(VerificationProviderError):
    pass


class InvalidWebhookPayload(VerificationProviderError):
    pass


class DojahProvider:
    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.transport = transport

    def start_verification(
        self,
        *,
        document_type: IdentityDocumentType,
    ) -> VerificationSession:
        app_id, secret_key = self._credentials()
        widget_id = self.settings.dojah_widget_id
        if not widget_id:
            raise ProviderNotConfigured("Dojah widget ID is not configured")

        payload = self._request(
            "POST",
            "/api/v1/kyc/verification/initiate",
            headers={"Authorization": secret_key, "AppId": app_id},
            json_body={
                "widget_id": widget_id,
                "type": f"{document_type.value}_with_selfie",
            },
        )
        entity = payload.get("entity")
        if not isinstance(entity, dict):
            raise ProviderResponseError("Dojah returned an invalid initiation response")

        provider_reference = entity.get("reference_id")
        session_code = entity.get("ucode")
        if (
            not isinstance(provider_reference, str)
            or not provider_reference.strip()
            or len(provider_reference) > 128
        ):
            raise ProviderResponseError("Dojah response is missing its verification reference")
        if not isinstance(session_code, str) or not session_code.strip() or len(session_code) > 128:
            raise ProviderResponseError("Dojah response is missing its session code")

        return VerificationSession(
            provider_reference=provider_reference,
            session_code=session_code,
            verification_url=f"https://identity.dojah.io/verify/{quote(session_code, safe='')}",
        )

    def get_result(
        self,
        provider_reference: str,
        document_type: IdentityDocumentType,
    ) -> VerificationResult:
        app_id, secret_key = self._credentials()
        payload = self._request(
            "GET",
            "/api/v1/kyc/verification",
            headers={"Authorization": secret_key, "AppId": app_id},
            params={"reference_id": provider_reference},
        )
        if isinstance(payload.get("entity"), dict):
            payload = payload["entity"]
        return self._normalize_result(payload, document_type)

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> str:
        secret = self.settings.dojah_webhook_secret
        if secret is None:
            raise ProviderNotConfigured("Dojah webhook secret is not configured")
        expected = hmac.new(
            secret.get_secret_value().encode(),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        try:
            received_signature = signature.encode("ascii") if signature is not None else b""
        except UnicodeEncodeError as exc:
            raise InvalidWebhookSignature("Invalid Dojah webhook signature") from exc
        if not hmac.compare_digest(expected.encode("ascii"), received_signature):
            raise InvalidWebhookSignature("Invalid Dojah webhook signature")

        try:
            payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InvalidWebhookPayload("Dojah webhook body is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise InvalidWebhookPayload("Dojah webhook body must be an object")

        provider_reference = payload.get("reference_id")
        if not isinstance(provider_reference, str) or not provider_reference:
            raise InvalidWebhookPayload("Dojah webhook is missing its verification reference")
        return provider_reference

    def _credentials(self) -> tuple[str, str]:
        if self.settings.dojah_app_id is None or self.settings.dojah_secret_key is None:
            raise ProviderNotConfigured("Dojah sandbox credentials are not configured")
        return (
            self.settings.dojah_app_id,
            self.settings.dojah_secret_key.get_secret_value(),
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            with httpx.Client(
                base_url=self.settings.dojah_base_url,
                headers=headers,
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
            raise ProviderUnavailable("Dojah request timed out") from exc
        except httpx.RequestError as exc:
            raise ProviderUnavailable("Dojah could not be reached") from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderUnavailable(f"Dojah returned HTTP {response.status_code}")
        if not response.is_success:
            raise ProviderResponseError(f"Dojah returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderResponseError("Dojah returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise ProviderResponseError("Dojah response must be a JSON object")
        return payload

    @staticmethod
    def _normalize_result(
        payload: dict[str, Any],
        document_type: IdentityDocumentType,
    ) -> VerificationResult:
        provider_reference = payload.get("reference_id")
        provider_status = payload.get("verification_status")
        if (
            not isinstance(provider_reference, str)
            or not provider_reference.strip()
            or len(provider_reference) > 128
        ):
            raise ProviderResponseError("Dojah result is missing its verification reference")
        if not isinstance(provider_status, str) or len(provider_status) > 32:
            raise ProviderResponseError("Dojah result is missing its verification status")

        normalized_provider_status = provider_status.casefold()
        status_map = {
            "ongoing": VerificationStatus.IN_PROGRESS,
            "pending": VerificationStatus.PENDING_REVIEW,
            "abandoned": VerificationStatus.ACTION_REQUIRED,
            "failed": VerificationStatus.REJECTED,
        }
        if normalized_provider_status in status_map:
            normalized_status = status_map[normalized_provider_status]
        elif normalized_provider_status == "completed":
            normalized_status = (
                VerificationStatus.APPROVED
                if DojahProvider._required_checks_passed(payload, document_type)
                else VerificationStatus.REJECTED
            )
        else:
            raise ProviderResponseError("Dojah returned an unknown verification status")

        return VerificationResult(
            provider_reference=provider_reference,
            provider_status=provider_status,
            status=normalized_status,
        )

    @staticmethod
    def _required_checks_passed(
        payload: dict[str, Any],
        document_type: IdentityDocumentType,
    ) -> bool:
        data = payload.get("data")
        if not isinstance(data, dict):
            return False
        government_data = data.get("government_data")
        selfie_data = data.get("selfie")
        if not isinstance(government_data, dict) or not isinstance(selfie_data, dict):
            return False
        identity_records = government_data.get("data")
        if not isinstance(identity_records, dict):
            return False
        return (
            payload.get("status") is True
            and str(payload.get("verification_mode", "")).upper() == "LIVENESS"
            and government_data.get("status") is True
            and isinstance(identity_records.get(document_type.value), dict)
            and selfie_data.get("status") is True
        )


def get_verification_provider() -> DojahProvider:
    return DojahProvider()
