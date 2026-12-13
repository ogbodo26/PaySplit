from collections.abc import AsyncIterator, Generator, Mapping
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from paysplit_api.audit.models import AuditEvent
from paysplit_api.audit.service import record_audit_event
from paysplit_api.auth.models import AuthSession, User, utc_now
from paysplit_api.auth.security import hash_token
from paysplit_api.database import Base, get_db
from paysplit_api.email_delivery import EmailDeliveryError
from paysplit_api.main import app
from paysplit_api.notifications.models import Notification, NotificationPreference
from paysplit_api.notifications.service import enqueue_notification
from paysplit_api.notifications.worker import process_next_notification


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
async def client(
    anyio_backend: str,
    session_factory: sessionmaker[Session],
) -> AsyncIterator[AsyncClient]:
    def override_get_db() -> Generator[Session, None, None]:
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def _create_user(db: Session, email: str) -> User:
    user = User(
        first_name="Test",
        last_name="User",
        email=email,
        password_hash="not-used",
        email_verified_at=utc_now(),
    )
    db.add(user)
    db.flush()
    return user


class RecordingSender:
    def __init__(self) -> None:
        self.fail_next = True
        self.messages: list[tuple[str, str, str]] = []

    def send(
        self,
        recipient: str,
        subject: str,
        body: str,
        headers: Mapping[str, str] | None = None,
        html_body: str | None = None,
    ) -> None:
        if self.fail_next:
            self.fail_next = False
            raise EmailDeliveryError("temporary failure")
        self.messages.append((recipient, subject, body))


def test_notification_deduplication_preferences_and_audit(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as db:
        user = _create_user(db, "optional@example.com")
        db.add(
            NotificationPreference(
                user_id=user.id,
                optional_email_enabled=False,
                optional_in_app_enabled=False,
            )
        )
        db.flush()
        optional = enqueue_notification(
            db,
            user_id=user.id,
            event_type="split_execution_result",
            event_key="split-execution:example:result",
            title="Split execution update",
            message="Your split execution completed successfully.",
            mandatory=False,
        )
        duplicate = enqueue_notification(
            db,
            user_id=user.id,
            event_type="split_execution_result",
            event_key="split-execution:example:result",
            title="Duplicate",
            message="This should not be stored.",
            mandatory=False,
        )
        mandatory = enqueue_notification(
            db,
            user_id=user.id,
            event_type="login_alert",
            event_key="login:example",
            title="New sign-in",
            message="A new sign-in was recorded.",
            mandatory=True,
        )
        record_audit_event(
            db,
            user_id=user.id,
            actor_type="user",
            actor_user_id=user.id,
            action="login_succeeded",
            entity_type="auth_session",
        )
        db.commit()

        assert duplicate.id == optional.id
        assert optional.deliver_email is False
        assert optional.deliver_in_app is False
        assert mandatory.deliver_email is True
        assert mandatory.deliver_in_app is True
        assert db.scalar(select(func.count()).select_from(Notification)) == 2
        audit_event = db.scalar(select(AuditEvent))
        assert audit_event is not None
        assert audit_event.action == "login_succeeded"


def test_notification_worker_retries_email_delivery(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as db:
        user = _create_user(db, "worker@example.com")
        notification = enqueue_notification(
            db,
            user_id=user.id,
            event_type="salary_received",
            event_key="salary-payin:example:received",
            title="Salary payment received",
            message="A salary payment was received.",
            mandatory=True,
        )
        notification_id = notification.id
        db.commit()

    sender = RecordingSender()
    assert process_next_notification(session_factory, sender) is True
    with session_factory() as db:
        notification = db.get(Notification, notification_id)
        assert notification is not None
        assert notification.email_attempt_count == 1
        assert notification.email_sent_at is None
        notification.next_email_attempt_at = utc_now() - timedelta(seconds=1)
        db.commit()

    assert process_next_notification(session_factory, sender) is True
    with session_factory() as db:
        notification = db.get(Notification, notification_id)
        assert notification is not None
        assert notification.email_attempt_count == 2
        assert notification.email_sent_at is not None
        assert notification.email_last_error is None
    assert sender.messages == [
        ("worker@example.com", "Salary payment received", "A salary payment was received.")
    ]


@pytest.mark.anyio
async def test_notification_api_is_owner_scoped_and_preferences_are_optional(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    user_token = "test-session-token"
    other_token = "other-session-token"
    with session_factory() as db:
        user = _create_user(db, "owner@example.com")
        other_user = _create_user(db, "other@example.com")
        db.add_all(
            [
                AuthSession(
                    user_id=user.id,
                    token_hash=hash_token(user_token),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                ),
                AuthSession(
                    user_id=other_user.id,
                    token_hash=hash_token(other_token),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                ),
            ]
        )
        owned_notification = enqueue_notification(
            db,
            user_id=user.id,
            event_type="login_alert",
            event_key="login:owner",
            title="New sign-in",
            message="A new sign-in was recorded.",
            mandatory=True,
        )
        other_notification = enqueue_notification(
            db,
            user_id=other_user.id,
            event_type="login_alert",
            event_key="login:other",
            title="New sign-in",
            message="A new sign-in was recorded.",
            mandatory=True,
        )
        db.commit()

    headers = {"Authorization": f"Bearer {user_token}"}
    listed = await client.get("/api/v1/notifications", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == str(owned_notification.id)

    marked_read = await client.post(
        f"/api/v1/notifications/{owned_notification.id}/read",
        headers=headers,
    )
    assert marked_read.status_code == 200
    assert marked_read.json()["read_at"] is not None
    foreign_read = await client.post(
        f"/api/v1/notifications/{other_notification.id}/read",
        headers=headers,
    )
    assert foreign_read.status_code == 404

    defaults = await client.get("/api/v1/notification-preferences", headers=headers)
    assert defaults.json() == {
        "optional_email_enabled": True,
        "optional_in_app_enabled": True,
    }
    updated = await client.put(
        "/api/v1/notification-preferences",
        headers=headers,
        json={
            "optional_email_enabled": False,
            "optional_in_app_enabled": False,
        },
    )
    assert updated.status_code == 200
    assert updated.json() == {
        "optional_email_enabled": False,
        "optional_in_app_enabled": False,
    }
    other_list = await client.get(
        "/api/v1/notifications",
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert other_list.json()["total"] == 1
