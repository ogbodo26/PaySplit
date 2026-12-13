from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from paysplit_api.auth.models import AuthSession, User
from paysplit_api.auth.security import hash_token
from paysplit_api.database import Base, get_db
from paysplit_api.destinations.models import Beneficiary, Wallet
from paysplit_api.main import app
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


def create_auth_headers(
    session_factory: sessionmaker[Session],
    email: str,
    raw_token: str,
) -> dict[str, str]:
    with session_factory() as db:
        user = User(
            first_name="Ari",
            last_name="User",
            email=email,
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


def create_wallet(session_factory: sessionmaker[Session]) -> UUID:
    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "rules@example.com"))
        assert user is not None
        wallet = Wallet(user_id=user.id, name="Rent", category="Housing")
        db.add(wallet)
        db.commit()
        return wallet.id


@pytest.mark.anyio
async def test_split_rule_lifecycle_preserves_deleted_rule(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers = create_auth_headers(session_factory, "rules@example.com", "rules-session")
    wallet_id = create_wallet(session_factory)
    created = await client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Monthly rent",
            "destination_type": "wallet",
            "destination_id": str(wallet_id),
            "allocation": {"method": "fixed_amount", "amount_minor": 75_000},
            "priority": 1,
        },
    )
    assert created.status_code == 201
    rule = created.json()
    assert rule["status"] == "draft"
    assert rule["destination_name"] == "Rent"
    assert rule["allocation"] == {"method": "fixed_amount", "amount_minor": 75_000}

    activated = await client.post(
        f"/api/v1/split-rules/{rule['id']}/activate",
        headers=headers,
    )
    assert activated.json()["status"] == "active"
    assert (await client.post(f"/api/v1/split-rules/{rule['id']}/pause", headers=headers)).json()[
        "status"
    ] == "paused"
    assert (await client.post(f"/api/v1/split-rules/{rule['id']}/resume", headers=headers)).json()[
        "status"
    ] == "active"

    updated = await client.patch(
        f"/api/v1/split-rules/{rule['id']}",
        headers=headers,
        json={
            "allocation": {"method": "percentage", "percentage": "20.25"},
            "priority": 3,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["allocation"] == {
        "method": "percentage",
        "percentage": "20.25",
    }

    assert (
        await client.get("/api/v1/split-rules?status=active", headers=headers)
    ).json()[0]["id"] == (
        rule["id"]
    )
    deleted = await client.delete(f"/api/v1/split-rules/{rule['id']}", headers=headers)
    assert deleted.status_code == 204
    assert (await client.get("/api/v1/split-rules", headers=headers)).json() == []
    with session_factory() as db:
        stored = db.scalar(select(SplitRule).where(SplitRule.id == UUID(rule["id"])))
        assert stored is not None
        assert stored.deleted_at is not None
        assert stored.percentage == Decimal("20.25")


@pytest.mark.anyio
async def test_split_rules_enforce_one_live_rule_per_owned_destination(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers = create_auth_headers(session_factory, "rules@example.com", "rules-session")
    wallet_id = create_wallet(session_factory)
    payload = {
        "name": "Rent",
        "destination_type": "wallet",
        "destination_id": str(wallet_id),
        "allocation": {"method": "fixed_amount", "amount_minor": 75_000},
        "priority": 1,
    }
    created = await client.post("/api/v1/split-rules", headers=headers, json=payload)
    assert created.status_code == 201
    duplicate = await client.post("/api/v1/split-rules", headers=headers, json=payload)
    assert duplicate.status_code == 409

    other_headers = create_auth_headers(
        session_factory,
        "other-rules@example.com",
        "other-rules-session",
    )
    unauthorized = await client.post("/api/v1/split-rules", headers=other_headers, json=payload)
    assert unauthorized.status_code == 404


@pytest.mark.anyio
async def test_split_rule_validates_amount_percentage_and_priority(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers = create_auth_headers(session_factory, "rules@example.com", "rules-session")
    wallet_id = create_wallet(session_factory)
    base_payload = {
        "name": "Invalid rule",
        "destination_type": "wallet",
        "destination_id": str(wallet_id),
        "priority": 11,
    }
    invalid_cases = [
        {**base_payload, "allocation": {"method": "fixed_amount", "amount_minor": 0}},
        {**base_payload, "allocation": {"method": "percentage", "percentage": "100.01"}},
        {**base_payload, "allocation": {"method": "percentage", "percentage": "1.001"}},
    ]
    for payload in invalid_cases:
        response = await client.post("/api/v1/split-rules", headers=headers, json=payload)
        assert response.status_code == 422


@pytest.mark.anyio
async def test_beneficiary_rule_is_ordered_and_recreated_after_soft_delete(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers = create_auth_headers(session_factory, "rules@example.com", "rules-session")
    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "rules@example.com"))
        assert user is not None
        beneficiary = Beneficiary(
            user_id=user.id,
            name="Utilities",
            category="Bills",
            bank_name="Example Bank",
            bank_code="058",
            account_number="0012345678",
        )
        db.add(beneficiary)
        db.commit()
        beneficiary_id = beneficiary.id
    payload = {
        "name": "Bills",
        "destination_type": "beneficiary",
        "destination_id": str(beneficiary_id),
        "allocation": {"method": "percentage", "percentage": "10"},
        "priority": 2,
    }
    created = await client.post("/api/v1/split-rules", headers=headers, json=payload)
    assert created.status_code == 201
    wallet_id = create_wallet(session_factory)
    higher_priority = await client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Savings",
            "destination_type": "wallet",
            "destination_id": str(wallet_id),
            "allocation": {"method": "fixed_amount", "amount_minor": 50_000},
            "priority": 1,
        },
    )
    assert higher_priority.status_code == 201
    ordered = await client.get("/api/v1/split-rules", headers=headers)
    assert [rule["id"] for rule in ordered.json()] == [
        higher_priority.json()["id"],
        created.json()["id"],
    ]
    await client.delete(f"/api/v1/split-rules/{created.json()['id']}", headers=headers)
    recreated = await client.post("/api/v1/split-rules", headers=headers, json=payload)
    assert recreated.status_code == 201
    assert recreated.json()["allocation"]["percentage"] == "10"
