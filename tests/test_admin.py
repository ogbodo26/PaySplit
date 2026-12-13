from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from paysplit_api.audit.models import AuditEvent
from paysplit_api.auth.models import AuthSession, User
from paysplit_api.auth.security import hash_token
from paysplit_api.config import Settings
from paysplit_api.database import Base, get_db
from paysplit_api.destinations.models import Wallet
from paysplit_api.kyc.models import KycVerification
from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.main import app
from paysplit_api.notifications.models import Notification
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.split_execution.models import SplitExecution
from paysplit_api.split_rules.models import SplitRule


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


def _create_user(db: Session, email: str, *, is_admin: bool = False) -> User:
    user = User(
        first_name="Test",
        last_name="User",
        email=email,
        password_hash="not-used",
        email_verified_at=datetime.now(UTC),
        is_admin=is_admin,
    )
    db.add(user)
    db.flush()
    return user


def _add_session(db: Session, user: User, token: str) -> dict[str, str]:
    db.add(
        AuthSession(
            user_id=user.id,
            token_hash=hash_token(token),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    return {"Authorization": f"Bearer {token}"}


def _seed_admin_and_customer(
    session_factory: sessionmaker[Session],
) -> tuple[dict[str, str], UUID]:
    with session_factory() as db:
        admin = _create_user(db, "admin@example.com", is_admin=True)
        customer = _create_user(db, "customer@example.com")
        admin_headers = _add_session(db, admin, "admin-session-token")
        db.add(
            AuthSession(
                user_id=customer.id,
                token_hash=hash_token("customer-session-token"),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        db.add_all(
            [
                SalaryAccount(
                    user_id=customer.id,
                    provider_customer_code="CUS_admin_customer",
                    account_number="1234567890",
                    account_name="Test User",
                    bank_name="Test Bank",
                ),
                KycVerification(
                    user_id=customer.id,
                    document_type="bvn",
                    status="approved",
                    provider_reference="kyc-admin-customer",
                ),
            ]
        )
        db.commit()
        return admin_headers, customer.id


@pytest.mark.anyio
async def test_admin_routes_require_admin_role_and_limit_user_data(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    admin_headers, _ = _seed_admin_and_customer(session_factory)
    with session_factory() as db:
        customer = db.scalar(select(User).where(User.email == "customer@example.com"))
        assert customer is not None
        customer_headers = {"Authorization": "Bearer customer-session-token"}

    forbidden = await client.get("/api/v1/admin/users", headers=customer_headers)
    assert forbidden.status_code == 403
    unauthenticated = await client.get("/api/v1/admin/users")
    assert unauthenticated.status_code == 401

    users = await client.get(
        "/api/v1/admin/users?email=CUSTOMER@example.com",
        headers=admin_headers,
    )
    assert users.status_code == 200
    assert len(users.json()) == 1
    assert users.json()[0]["email"] == "customer@example.com"
    assert "password_hash" not in users.json()[0]
    assert "phone_number" not in users.json()[0]
    with session_factory() as db:
        audit_event = db.scalar(
            select(AuditEvent).where(AuditEvent.action == "admin_users_listed")
        )
        assert audit_event is not None
        assert audit_event.actor_type == "user"


@pytest.mark.anyio
async def test_admin_sandbox_payin_posts_ledger_and_is_idempotent(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_headers, customer_id = _seed_admin_and_customer(session_factory)
    monkeypatch.setattr(
        "paysplit_api.admin.router.get_settings",
        lambda: Settings(app_env="development"),
    )
    with session_factory() as db:
        customer = db.get(User, customer_id)
        assert customer is not None
        wallet = Wallet(user_id=customer.id, name="Savings", category="Reserve")
        db.add(wallet)
        db.flush()
        db.add(
            SplitRule(
                user_id=customer.id,
                name="Savings allocation",
                destination_type="wallet",
                wallet_id=wallet.id,
                allocation_method="fixed_amount",
                amount_minor=2_000,
                priority=1,
                status="active",
            )
        )
        db.commit()

    response = await client.post(
        f"/api/v1/admin/users/{customer_id}/sandbox-payins",
        headers={**admin_headers, "Idempotency-Key": "sandbox-key-0001"},
        json={"amount_minor": 10_000},
    )
    assert response.status_code == 201
    result = response.json()
    assert result["amount_minor"] == 10_000
    assert result["split_execution_status"] == "completed"

    with session_factory() as db:
        kyc = db.scalar(
            select(KycVerification).where(KycVerification.user_id == customer_id)
        )
        assert kyc is not None
        kyc.status = "rejected"
        db.commit()

    replay = await client.post(
        f"/api/v1/admin/users/{customer_id}/sandbox-payins",
        headers={**admin_headers, "Idempotency-Key": "sandbox-key-0001"},
        json={"amount_minor": 10_000},
    )
    assert replay.status_code == 200
    assert replay.json()["id"] == result["id"]

    changed_amount = await client.post(
        f"/api/v1/admin/users/{customer_id}/sandbox-payins",
        headers={**admin_headers, "Idempotency-Key": "sandbox-key-0001"},
        json={"amount_minor": 12_000},
    )
    assert changed_amount.status_code == 409

    with session_factory() as db:
        payins = list(db.scalars(select(SalaryPayin)))
        assert len(payins) == 1
        assert payins[0].provider == "admin_sandbox"
        transaction = db.scalar(
            select(LedgerTransaction).where(
                LedgerTransaction.salary_payin_id == payins[0].id,
            )
        )
        assert transaction is not None
        entries = list(
            db.scalars(
                select(LedgerEntry).where(
                    LedgerEntry.ledger_transaction_id == transaction.id,
                )
            )
        )
        assert sum(entry.amount_minor for entry in entries if entry.side == "debit") == 10_000
        assert sum(entry.amount_minor for entry in entries if entry.side == "credit") == 10_000
        clearing_account = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.code == "provider:admin-sandbox:clearing:NGN",
            )
        )
        assert clearing_account is not None
        execution = db.scalar(select(SplitExecution))
        assert execution is not None and execution.salary_payin_id == payins[0].id
        audit_event = db.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "admin_sandbox_payin_created",
            )
        )
        assert audit_event is not None
        assert audit_event.actor_type == "user"
        assert audit_event.actor_user_id is not None
        assert (
            db.scalar(
                select(Notification).where(Notification.user_id == customer_id)
            )
            is not None
        )

    transactions = await client.get(
        f"/api/v1/admin/transactions?user_id={customer_id}",
        headers=admin_headers,
    )
    assert transactions.status_code == 200
    assert transactions.json()["total"] == 2
    assert all(item["user_id"] == str(customer_id) for item in transactions.json()["items"])


@pytest.mark.anyio
async def test_admin_sandbox_payin_disabled_outside_dev_and_test(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_headers, customer_id = _seed_admin_and_customer(session_factory)
    monkeypatch.setattr(
        "paysplit_api.admin.router.get_settings",
        lambda: Settings(
            app_env="production",
            smtp_starttls=True,
            render_external_url="https://api.example.com",
            frontend_base_url="https://app.example.com",
            rate_limit_secret="a-unique-secret-with-at-least-32-chars",
        ),
    )
    response = await client.post(
        f"/api/v1/admin/users/{customer_id}/sandbox-payins",
        headers={**admin_headers, "Idempotency-Key": "sandbox-key-0002"},
        json={"amount_minor": 10_000},
    )
    assert response.status_code == 403
    with session_factory() as db:
        assert db.scalar(select(SalaryPayin)) is None


@pytest.mark.anyio
async def test_admin_cannot_create_sandbox_payin_for_ineligible_user(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_headers, customer_id = _seed_admin_and_customer(session_factory)
    monkeypatch.setattr(
        "paysplit_api.admin.router.get_settings",
        lambda: Settings(app_env="development"),
    )
    with session_factory() as db:
        kyc = db.scalar(
            select(KycVerification).where(KycVerification.user_id == customer_id)
        )
        assert kyc is not None
        kyc.status = "rejected"
        db.commit()

    response = await client.post(
        f"/api/v1/admin/users/{customer_id}/sandbox-payins",
        headers={**admin_headers, "Idempotency-Key": "sandbox-key-0003"},
        json={"amount_minor": 10_000},
    )
    assert response.status_code == 403
    with session_factory() as db:
        assert db.scalar(select(SalaryPayin)) is None
