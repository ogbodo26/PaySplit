import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from paysplit_api.audit.models import AuditEvent
from paysplit_api.auth.models import AuthSession, User
from paysplit_api.auth.security import hash_token
from paysplit_api.config import Settings
from paysplit_api.database import Base, get_db
from paysplit_api.financial_eligibility import require_financial_eligibility
from paysplit_api.kyc.models import KycVerification
from paysplit_api.kyc.providers.base import (
    IdentityDocumentType,
    VerificationResult,
    VerificationSession,
    VerificationStatus,
)
from paysplit_api.kyc.providers.dojah import (
    DojahProvider,
    InvalidWebhookSignature,
    get_verification_provider,
)
from paysplit_api.main import app
from paysplit_api.notifications.models import Notification


class StubProvider:
    def __init__(self) -> None:
        self.started: list[dict[str, object]] = []
        self.result = VerificationResult(
            provider_reference="dojah-reference",
            provider_status="Ongoing",
            status=VerificationStatus.IN_PROGRESS,
        )
        self.result_calls = 0

    def start_verification(
        self,
        *,
        document_type: IdentityDocumentType,
    ) -> VerificationSession:
        self.started.append({"document_type": document_type})
        return VerificationSession(
            provider_reference="dojah-reference",
            session_code="session-code",
            verification_url="https://identity.dojah.io/verify/session-code",
        )

    def get_result(
        self,
        provider_reference: str,
        document_type: IdentityDocumentType,
    ) -> VerificationResult:
        self.result_calls += 1
        return self.result

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> str:
        return "dojah-reference"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def session_factory() -> Generator[sessionmaker[Session], None, None]:
    test_engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(test_engine)
    factory = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)
    yield factory
    Base.metadata.drop_all(test_engine)
    test_engine.dispose()


@pytest.fixture
def provider() -> StubProvider:
    return StubProvider()


@pytest.fixture
async def client(
    anyio_backend: str,
    session_factory: sessionmaker[Session],
    provider: StubProvider,
) -> AsyncIterator[AsyncClient]:
    def override_get_db() -> Generator[Session, None, None]:
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_verification_provider] = lambda: provider
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def auth_headers(session_factory: sessionmaker[Session]) -> dict[str, str]:
    raw_token = "test-session-token"
    with session_factory() as db:
        user = User(
            first_name="Ari",
            last_name="User",
            email="ari@example.com",
            password_hash="unused",
            email_verified_at=datetime.now(UTC),
        )
        db.add(user)
        db.flush()
        db.add(
            AuthSession(
                user_id=user.id,
                token_hash=hash_token(raw_token),
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        db.commit()
    return {"Authorization": f"Bearer {raw_token}"}


@pytest.mark.anyio
async def test_profile_normalizes_nigerian_phone_numbers_and_rejects_invalid(
    client: AsyncClient,
    auth_headers: dict[str, str],
) -> None:
    updated = await client.patch(
        "/api/v1/profile",
        headers=auth_headers,
        json={"phone_number": "0803 123 4567"},
    )
    assert updated.status_code == 200
    assert updated.json()["phone_number"] == "+2348031234567"
    assert updated.json()["country"] == "NG"

    invalid = await client.patch(
        "/api/v1/profile",
        headers=auth_headers,
        json={"phone_number": "+1 415 555 2671"},
    )
    assert invalid.status_code == 422


@pytest.mark.anyio
async def test_financial_actions_require_approved_kyc_and_liveness(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    initial = await client.get("/api/v1/financial-eligibility", headers=auth_headers)
    assert initial.status_code == 200
    assert initial.json() == {"eligible": False, "reason": "kyc_required"}

    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari@example.com"))
        assert user is not None
        verification = KycVerification(
            user_id=user.id,
            document_type="bvn",
            status=VerificationStatus.PENDING_REVIEW.value,
            provider_reference="eligibility-reference",
        )
        db.add(verification)
        db.commit()
        with pytest.raises(HTTPException) as error:
            require_financial_eligibility(user, db)
        assert error.value.status_code == 403
        assert error.value.detail == {
            "code": "financial_eligibility_required",
            "reason": "kyc_pending_review",
        }

    pending = await client.get("/api/v1/financial-eligibility", headers=auth_headers)
    assert pending.json() == {"eligible": False, "reason": "kyc_pending_review"}

    with session_factory() as db:
        verification = db.scalar(select(KycVerification))
        assert verification is not None
        verification.status = VerificationStatus.APPROVED.value
        db.commit()
        user = db.scalar(select(User).where(User.email == "ari@example.com"))
        assert user is not None
        assert require_financial_eligibility(user, db) is user

    approved = await client.get("/api/v1/financial-eligibility", headers=auth_headers)
    assert approved.status_code == 200
    assert approved.json() == {"eligible": True, "reason": None}


@pytest.mark.anyio
async def test_start_verification_rejects_identity_number_and_duplicate_active_flow(
    client: AsyncClient,
    auth_headers: dict[str, str],
    provider: StubProvider,
) -> None:
    with_identity_number = await client.post(
        "/api/v1/kyc/verifications",
        headers=auth_headers,
        json={"document_type": "bvn", "bvn": "12345678901"},
    )
    assert with_identity_number.status_code == 422

    response = await client.post(
        "/api/v1/kyc/verifications",
        headers=auth_headers,
        json={"document_type": "bvn"},
    )
    assert response.status_code == 201
    assert response.json()["verification_url"].endswith("session-code")
    assert response.json()["status"] == "in_progress"
    assert len(provider.started) == 1

    duplicate = await client.post(
        "/api/v1/kyc/verifications",
        headers=auth_headers,
        json={"document_type": "nin"},
    )
    assert duplicate.status_code == 409


@pytest.mark.anyio
async def test_webhook_refresh_uses_provider_result_and_keeps_terminal_status(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session_factory: sessionmaker[Session],
    provider: StubProvider,
) -> None:
    started = await client.post(
        "/api/v1/kyc/verifications",
        headers=auth_headers,
        json={"document_type": "nin"},
    )
    verification_id = started.json()["id"]
    provider.result = VerificationResult(
        provider_reference="dojah-reference",
        provider_status="Completed",
        status=VerificationStatus.APPROVED,
    )

    webhook = await client.post(
        "/api/v1/kyc/webhooks/dojah",
        content=b'{"reference_id":"dojah-reference"}',
        headers={"x-dojah-signature": "test-signature"},
    )
    assert webhook.status_code == 204
    assert provider.result_calls == 1

    provider.result = VerificationResult(
        provider_reference="dojah-reference",
        provider_status="Ongoing",
        status=VerificationStatus.IN_PROGRESS,
    )
    stale_webhook = await client.post(
        "/api/v1/kyc/webhooks/dojah",
        content=b'{"reference_id":"dojah-reference"}',
        headers={"x-dojah-signature": "test-signature"},
    )
    assert stale_webhook.status_code == 204
    assert provider.result_calls == 1

    with session_factory() as db:
        verification = db.get(KycVerification, UUID(verification_id))
        assert verification is not None
        assert verification.status == VerificationStatus.APPROVED.value
        result_notifications = list(
            db.scalars(
                select(Notification).where(
                    Notification.event_type == "verification_result",
                )
            )
        )
        assert len(result_notifications) == 1
        status_events = list(
            db.scalars(
                select(AuditEvent).where(
                    AuditEvent.action == "verification_status_changed",
                )
            )
        )
        assert len(status_events) == 1


def _configured_provider(
    handler: httpx.MockTransport,
) -> DojahProvider:
    settings = Settings(
        dojah_app_id="sandbox-app",
        dojah_secret_key=SecretStr("sandbox-secret"),
        dojah_webhook_secret=SecretStr("webhook-secret"),
        dojah_widget_id="widget-id",
    )
    return DojahProvider(settings=settings, transport=handler)


def test_dojah_starts_hosted_verification_using_server_credentials() -> None:
    observed: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        return httpx.Response(
            200,
            json={"entity": {"reference_id": "provider-ref", "ucode": "hosted-code"}},
        )

    provider = _configured_provider(httpx.MockTransport(respond))
    session = provider.start_verification(
        document_type=IdentityDocumentType.BVN,
    )

    assert observed[0].headers["Authorization"] == "sandbox-secret"
    assert observed[0].headers["AppId"] == "sandbox-app"
    assert json.loads(observed[0].content) == {
        "widget_id": "widget-id",
        "type": "bvn_with_selfie",
    }
    assert session.provider_reference == "provider-ref"
    assert session.verification_url == "https://identity.dojah.io/verify/hosted-code"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "reference_id": "provider-ref",
                "verification_status": "Ongoing",
            },
            VerificationStatus.IN_PROGRESS,
        ),
        (
            {
                "reference_id": "provider-ref",
                "verification_status": "Completed",
                "status": True,
                "verification_mode": "LIVENESS",
                "data": {
                    "government_data": {
                        "status": True,
                        "data": {"bvn": {"verified": True}},
                    },
                    "selfie": {"status": True},
                },
            },
            VerificationStatus.APPROVED,
        ),
        (
            {
                "reference_id": "provider-ref",
                "verification_status": "Completed",
                "status": True,
                "verification_mode": "LIVENESS",
                "data": {
                    "government_data": {
                        "status": True,
                        "data": {"bvn": {"verified": True}},
                    },
                    "selfie": {"status": False},
                },
            },
            VerificationStatus.REJECTED,
        ),
    ],
)
def test_dojah_result_requires_all_identity_and_liveness_checks(
    payload: dict[str, object],
    expected: VerificationStatus,
) -> None:
    result = DojahProvider._normalize_result(payload, IdentityDocumentType.BVN)
    assert result.status == expected


def test_dojah_webhook_signature_is_bound_to_exact_body() -> None:
    raw_body = b'{"reference_id":"provider-ref"}'
    signature = hmac.new(
        b"webhook-secret",
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    provider = _configured_provider(httpx.MockTransport(lambda request: httpx.Response(200)))

    assert provider.verify_webhook(raw_body, signature) == "provider-ref"
    with pytest.raises(InvalidWebhookSignature):
        provider.verify_webhook(raw_body + b" ", signature)
