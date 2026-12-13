from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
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
from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.main import app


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


@pytest.mark.anyio
async def test_wallet_crud_archives_without_deleting_history(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers = create_auth_headers(session_factory, "wallet@example.com", "wallet-session")
    created = await client.post(
        "/api/v1/wallets",
        headers=headers,
        json={
            "name": "Emergency Fund",
            "category": "Savings",
            "target_amount_minor": 5_000_000,
        },
    )
    assert created.status_code == 201
    wallet = created.json()
    assert wallet["target_amount_minor"] == 5_000_000
    assert wallet["currency"] == "NGN"

    updated = await client.patch(
        f"/api/v1/wallets/{wallet['id']}",
        headers=headers,
        json={"target_amount_minor": None, "category": "Long-term savings"},
    )
    assert updated.status_code == 200
    assert updated.json()["target_amount_minor"] is None
    assert updated.json()["category"] == "Long-term savings"

    other_owner = create_auth_headers(session_factory, "another@example.com", "other-session")
    hidden_wallet = await client.get(
        f"/api/v1/wallets/{wallet['id']}",
        headers=other_owner,
    )
    assert hidden_wallet.status_code == 404

    archived = await client.delete(f"/api/v1/wallets/{wallet['id']}", headers=headers)
    assert archived.status_code == 204
    assert (await client.get(f"/api/v1/wallets/{wallet['id']}", headers=headers)).status_code == 404
    assert (await client.get("/api/v1/wallets", headers=headers)).json() == []

    with session_factory() as db:
        stored = db.scalar(select(Wallet).where(Wallet.id == UUID(wallet["id"])))
        assert stored is not None
        assert stored.archived_at is not None
        assert stored.name == "Emergency Fund"


@pytest.mark.anyio
async def test_wallet_balance_comes_from_ledger_and_is_owner_scoped(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers = create_auth_headers(session_factory, "wallet-balance@example.com", "wallet-balance")
    created = await client.post(
        "/api/v1/wallets",
        headers=headers,
        json={"name": "Emergency Fund", "category": "Savings"},
    )
    assert created.status_code == 201
    wallet_id = UUID(created.json()["id"])
    url = f"/api/v1/wallets/{wallet_id}/balance"

    empty_balance = await client.get(url, headers=headers)
    assert empty_balance.status_code == 200
    assert empty_balance.json() == {
        "wallet_id": str(wallet_id),
        "currency": "NGN",
        "balance_minor": 0,
    }

    with session_factory() as db:
        wallet = db.get(Wallet, wallet_id)
        assert wallet is not None
        account = LedgerAccount(
            code=f"wallet:{wallet.id}:NGN",
            account_type="liability",
            currency=wallet.currency,
            user_id=wallet.user_id,
            wallet_id=wallet.id,
        )
        transaction = LedgerTransaction(
            salary_payin_id=None,
            currency="NGN",
            posted_at=datetime.now(UTC),
        )
        db.add_all([account, transaction])
        db.flush()
        db.add_all(
            [
                LedgerEntry(
                    ledger_transaction_id=transaction.id,
                    ledger_account_id=account.id,
                    side="credit",
                    amount_minor=5_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=transaction.id,
                    ledger_account_id=account.id,
                    side="debit",
                    amount_minor=1_000,
                ),
            ]
        )
        db.commit()

    balance = await client.get(url, headers=headers)
    assert balance.status_code == 200
    assert balance.json()["balance_minor"] == 4_000

    other_owner = create_auth_headers(
        session_factory,
        "wallet-balance-other@example.com",
        "wallet-balance-other",
    )
    assert (await client.get(url, headers=other_owner)).status_code == 404

    assert (await client.delete(f"/api/v1/wallets/{wallet_id}", headers=headers)).status_code == 204
    assert (await client.get(url, headers=headers)).status_code == 404


@pytest.mark.anyio
async def test_beneficiary_crud_masks_account_number_and_preserves_archived_row(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers = create_auth_headers(session_factory, "beneficiary@example.com", "beneficiary-session")
    created = await client.post(
        "/api/v1/beneficiaries",
        headers=headers,
        json={
            "name": "Rent",
            "category": "Housing",
            "bank_name": "Example Bank",
            "bank_code": "058",
            "account_number": "0012345678",
        },
    )
    assert created.status_code == 201
    beneficiary = created.json()
    assert beneficiary["masked_account_number"] == "******5678"
    assert "0012345678" not in created.text

    listed = await client.get("/api/v1/beneficiaries", headers=headers)
    assert listed.status_code == 200
    assert listed.json()[0]["masked_account_number"] == "******5678"
    assert "0012345678" not in listed.text

    other_owner = create_auth_headers(
        session_factory,
        "other-beneficiary@example.com",
        "other-beneficiary",
    )
    assert (
        await client.get(f"/api/v1/beneficiaries/{beneficiary['id']}", headers=other_owner)
    ).status_code == 404

    mismatch = await client.patch(
        f"/api/v1/beneficiaries/{beneficiary['id']}",
        headers=headers,
        json={"bank_name": "Other Bank"},
    )
    assert mismatch.status_code == 422

    updated = await client.patch(
        f"/api/v1/beneficiaries/{beneficiary['id']}",
        headers=headers,
        json={"account_number": "9876543210", "name": "Monthly rent"},
    )
    assert updated.status_code == 200
    assert updated.json()["masked_account_number"] == "******3210"
    assert "9876543210" not in updated.text

    archived = await client.delete(f"/api/v1/beneficiaries/{beneficiary['id']}", headers=headers)
    assert archived.status_code == 204
    assert (await client.get("/api/v1/beneficiaries", headers=headers)).json() == []

    with session_factory() as db:
        stored = db.scalar(
            select(Beneficiary).where(Beneficiary.id == UUID(beneficiary["id"]))
        )
        assert stored is not None
        assert stored.account_number == "9876543210"
        assert stored.archived_at is not None


@pytest.mark.anyio
async def test_destination_validation_rejects_invalid_target_and_bank_details(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers = create_auth_headers(session_factory, "validation@example.com", "validation-session")
    invalid_wallet = await client.post(
        "/api/v1/wallets",
        headers=headers,
        json={"name": "Bad target", "category": "Savings", "target_amount_minor": 0},
    )
    assert invalid_wallet.status_code == 422

    invalid_beneficiary = await client.post(
        "/api/v1/beneficiaries",
        headers=headers,
        json={
            "name": "Bad account",
            "category": "Bills",
            "bank_name": "Example Bank",
            "bank_code": "58",
            "account_number": "123456789",
        },
    )
    assert invalid_beneficiary.status_code == 422
