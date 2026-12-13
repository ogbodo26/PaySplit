from collections.abc import AsyncIterator, Generator, Mapping
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from paysplit_api.auth.models import ActionToken, AuthRateLimit, AuthSession, User
from paysplit_api.auth.security import hash_token
from paysplit_api.config import Settings, get_settings
from paysplit_api.database import Base, get_db
from paysplit_api.email_delivery import get_email_sender
from paysplit_api.main import app


class RecordingEmailSender:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str, str, Mapping[str, str] | None, str | None]] = []

    def send(
        self,
        recipient: str,
        subject: str,
        body: str,
        headers: Mapping[str, str] | None = None,
        html_body: str | None = None,
    ) -> None:
        self.messages.append((recipient, subject, body, headers, html_body))

    def latest_token(self) -> str:
        body = self.messages[-1][2]
        if self.messages[-1][1] == "Verify your PaySplit email":
            return body.splitlines()[2]
        return parse_qs(urlparse(body.splitlines()[2]).query)["token"][0]

    def latest_link(self) -> str:
        return self.messages[-1][2].splitlines()[5]


def test_production_settings_require_tls_and_a_private_rate_limit_key() -> None:
    with pytest.raises(ValidationError):
        Settings(app_env="production")

    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            smtp_starttls=True,
            frontend_base_url="https://app.example.com",
            rate_limit_secret=SecretStr("a-unique-secret-with-at-least-32-chars"),
        )

    settings = Settings(
        app_env="production",
        smtp_starttls=True,
        render_external_url="https://api.example.com",
        frontend_base_url="https://app.example.com",
        rate_limit_secret=SecretStr("a-unique-secret-with-at-least-32-chars"),
    )
    assert settings.smtp_starttls is True


def test_public_api_base_url_uses_render_url_or_local_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    assert Settings(_env_file=None).public_api_base_url == "http://localhost:8000"

    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://api.example.com/")
    assert Settings(_env_file=None).public_api_base_url == "https://api.example.com"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def session_factory() -> Generator[sessionmaker[Session], None, None]:
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield factory
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def mailer() -> RecordingEmailSender:
    return RecordingEmailSender()


@pytest.fixture
async def client(
    anyio_backend: str,
    session_factory: sessionmaker[Session],
    mailer: RecordingEmailSender,
) -> AsyncIterator[AsyncClient]:
    def override_get_db() -> Generator[Session, None, None]:
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_email_sender] = lambda: mailer
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


async def register_and_verify(client: AsyncClient, mailer: RecordingEmailSender) -> str:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ari",
            "last_name": "User",
            "email": "Ari.User@example.com",
            "password": "a-strong-password",
            "confirm_password": "a-strong-password",
        },
    )
    assert response.status_code == 201
    assert mailer.messages[-1][0] == "ari.user@example.com"
    assert mailer.messages[-1][3] == {
        "X-PM-Message-Stream": "paysplit_verification_email"
    }
    token = mailer.latest_token()
    verification = await client.post("/api/v1/auth/verify-email", json={"token": token})
    assert verification.status_code == 200
    return token


@pytest.mark.anyio
async def test_registration_verification_login_and_logout(
    client: AsyncClient,
    mailer: RecordingEmailSender,
    session_factory: sessionmaker[Session],
) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ari",
            "last_name": "User",
            "email": "Ari.User@example.com",
            "password": "a-strong-password",
            "confirm_password": "a-strong-password",
        },
    )
    assert response.status_code == 201
    assert response.json()["message"].startswith("Account created")
    raw_token = mailer.latest_token()

    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari.user@example.com"))
        stored_token = db.scalar(select(ActionToken))
        assert user is not None
        assert user.email_verified_at is None
        assert stored_token is not None
        assert stored_token.token_hash != raw_token

    verified = await client.post("/api/v1/auth/verify-email", json={"token": raw_token})
    assert verified.status_code == 200
    invalidated = await client.post(
        "/api/v1/auth/verify-email",
        json={"token": raw_token},
    )
    assert invalidated.status_code == 400
    assert (await client.get("/api/v1/auth/me")).status_code == 401

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "ARI.USER@example.com", "password": "a-strong-password"},
    )
    assert login.status_code == 200
    access_token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {access_token}"}

    current_user = await client.get("/api/v1/auth/me", headers=headers)
    assert current_user.status_code == 200
    assert current_user.json()["email"] == "ari.user@example.com"
    assert current_user.json()["email_verified"] is True

    logout = await client.post("/api/v1/auth/logout", headers=headers)
    assert logout.status_code == 204
    assert (await client.get("/api/v1/auth/me", headers=headers)).status_code == 401


@pytest.mark.anyio
async def test_verification_email_link_targets_api_and_verifies(
    client: AsyncClient,
    mailer: RecordingEmailSender,
) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ari",
            "last_name": "User",
            "email": "ari@example.com",
            "password": "a-strong-password",
            "confirm_password": "a-strong-password",
        },
    )
    assert response.status_code == 201
    assert mailer.latest_token() in mailer.messages[-1][2]
    assert "Verify email" in (mailer.messages[-1][4] or "")

    link = urlparse(mailer.latest_link())
    assert link.netloc == urlparse(get_settings().public_api_base_url).netloc
    assert link.path == "/api/v1/auth/verify-email"
    assert parse_qs(link.query)["token"] == [mailer.latest_token()]
    verified = await client.get(f"{link.path}?{link.query}")
    assert verified.status_code == 200
    assert verified.json() == {"message": "Email verified."}


@pytest.mark.anyio
async def test_unverified_user_cannot_sign_in(
    client: AsyncClient,
    mailer: RecordingEmailSender,
) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ari",
            "last_name": "User",
            "email": "ari@example.com",
            "password": "a-strong-password",
            "confirm_password": "a-strong-password",
        },
    )
    assert response.status_code == 201

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "ari@example.com", "password": "a-strong-password"},
    )
    assert login.status_code == 403
    assert "verify" in login.json()["detail"].lower()


@pytest.mark.anyio
async def test_expired_verification_token_is_rejected(
    client: AsyncClient,
    mailer: RecordingEmailSender,
    session_factory: sessionmaker[Session],
) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ari",
            "last_name": "User",
            "email": "ari@example.com",
            "password": "a-strong-password",
            "confirm_password": "a-strong-password",
        },
    )
    assert response.status_code == 201
    with session_factory() as db:
        db.execute(update(ActionToken).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        db.commit()

    expired = await client.post(
        "/api/v1/auth/verify-email",
        json={"token": mailer.latest_token()},
    )
    assert expired.status_code == 400


@pytest.mark.anyio
async def test_resending_verification_invalidates_previous_token(
    client: AsyncClient,
    mailer: RecordingEmailSender,
) -> None:
    registration = await client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ari",
            "last_name": "User",
            "email": "ari@example.com",
            "password": "a-strong-password",
            "confirm_password": "a-strong-password",
        },
    )
    assert registration.status_code == 201
    old_token = mailer.latest_token()

    resend = await client.post(
        "/api/v1/auth/resend-verification",
        json={"email": "ari@example.com"},
    )
    assert resend.status_code == 200
    new_token = mailer.latest_token()
    assert new_token != old_token
    invalidated = await client.post(
        "/api/v1/auth/verify-email",
        json={"token": old_token},
    )
    verified = await client.post(
        "/api/v1/auth/verify-email",
        json={"token": new_token},
    )
    assert invalidated.status_code == 400
    assert verified.status_code == 200


@pytest.mark.anyio
async def test_duplicate_registration_and_password_mismatch_are_rejected(
    client: AsyncClient,
) -> None:
    payload = {
        "first_name": "Ari",
        "last_name": "User",
        "email": "ari@example.com",
        "password": "a-strong-password",
        "confirm_password": "a-strong-password",
    }
    assert (await client.post("/api/v1/auth/register", json=payload)).status_code == 201
    assert (await client.post("/api/v1/auth/register", json=payload)).status_code == 409

    payload["confirm_password"] = "a-different-password"
    assert (await client.post("/api/v1/auth/register", json=payload)).status_code == 422


@pytest.mark.anyio
async def test_registration_is_rate_limited_by_client(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    for attempt in range(5):
        response = await client.post(
            "/api/v1/auth/register",
            json={
                "first_name": "Ari",
                "last_name": "User",
                "email": f"ari{attempt}@example.com",
                "password": "a-strong-password",
                "confirm_password": "a-strong-password",
            },
        )
        assert response.status_code == 201

    limited = await client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Ari",
            "last_name": "User",
            "email": "ari5@example.com",
            "password": "a-strong-password",
            "confirm_password": "a-strong-password",
        },
    )
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0
    with session_factory() as db:
        key = db.scalar(select(AuthRateLimit.key_hash))
        assert key is not None
        assert len(key) == 64
        assert "127.0.0.1" not in key


@pytest.mark.anyio
async def test_password_reset_revokes_existing_sessions(
    client: AsyncClient,
    mailer: RecordingEmailSender,
    session_factory: sessionmaker[Session],
) -> None:
    await register_and_verify(client, mailer)
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "ari.user@example.com", "password": "a-strong-password"},
    )
    old_session = login.json()["access_token"]

    request = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "ari.user@example.com"},
    )
    assert request.status_code == 200
    assert mailer.messages[-1][3] is None
    reset_token = mailer.latest_token()
    with session_factory() as db:
        stored_token = db.scalar(select(ActionToken).where(ActionToken.purpose == "password_reset"))
        assert stored_token is not None
        assert stored_token.token_hash != reset_token

    confirm = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={
            "token": reset_token,
            "password": "another-strong-password",
            "confirm_password": "another-strong-password",
        },
    )
    assert confirm.status_code == 200
    assert (
        await client.post(
            "/api/v1/auth/password-reset/confirm",
            json={
                "token": reset_token,
                "password": "another-strong-password",
                "confirm_password": "another-strong-password",
            },
        )
    ).status_code == 400

    assert (
        await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {old_session}"},
        )
    ).status_code == 401
    assert (
        await client.post(
            "/api/v1/auth/login",
            json={"email": "ari.user@example.com", "password": "a-strong-password"},
        )
    ).status_code == 401
    new_login = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "ari.user@example.com",
            "password": "another-strong-password",
        },
    )
    assert new_login.status_code == 200

    with session_factory() as db:
        sessions = db.scalars(select(AuthSession)).all()
        assert len(sessions) == 2
        old_session_row = next(
            session for session in sessions if session.token_hash == hash_token(old_session)
        )
        new_session_row = next(
            session
            for session in sessions
            if session.token_hash == hash_token(new_login.json()["access_token"])
        )
        assert old_session_row.revoked_at is not None
        assert new_session_row.revoked_at is None


@pytest.mark.anyio
async def test_password_reset_request_does_not_disclose_unknown_email(
    client: AsyncClient,
    mailer: RecordingEmailSender,
) -> None:
    unknown = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "missing@example.com"},
    )
    await register_and_verify(client, mailer)
    known = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": "ari.user@example.com"},
    )

    assert unknown.status_code == known.status_code == 200
    assert unknown.json() == known.json()
