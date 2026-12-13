import csv
from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
from io import StringIO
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
from paysplit_api.ledger.service import post_salary_payin
from paysplit_api.main import app
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.split_execution.models import SplitExecution, SplitExecutionItem
from paysplit_api.split_rules.models import SplitRule
from paysplit_api.transfers.models import BeneficiaryTransfer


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


def _create_user(db: Session, email: str, token: str) -> tuple[User, dict[str, str]]:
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
            token_hash=hash_token(token),
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    return user, {"Authorization": f"Bearer {token}"}


def _execution(
    *,
    user_id: UUID,
    salary_payin_id: UUID | None,
    trigger_type: str,
    idempotency_key: str | None,
    created_at: datetime,
) -> SplitExecution:
    return SplitExecution(
        user_id=user_id,
        salary_payin_id=salary_payin_id,
        idempotency_key=idempotency_key,
        currency="NGN",
        trigger_type=trigger_type,
        status="completed",
        salary_amount_minor=10_000,
        starting_available_minor=10_000,
        total_wallet_allocated_minor=2_000 if trigger_type == "automatic" else 0,
        total_beneficiary_allocated_minor=0,
        remaining_amount_minor=8_000 if trigger_type == "automatic" else 10_000,
        created_at=created_at,
    )


def _seed_history(
    session_factory: sessionmaker[Session],
) -> tuple[dict[str, str], dict[str, UUID]]:
    with session_factory() as db:
        now = datetime.now(UTC)
        owner, owner_headers = _create_user(db, "history-owner@example.com", "history-owner")
        other, _ = _create_user(db, "history-other@example.com", "history-other")
        owner_account = SalaryAccount(
            user_id=owner.id,
            provider_customer_code="CUS_history_owner",
            account_number="0123456789",
            account_name="Ari User",
            bank_name="Example Bank",
        )
        other_account = SalaryAccount(
            user_id=other.id,
            provider_customer_code="CUS_history_other",
            account_number="0123456780",
            account_name="Ari User",
            bank_name="Example Bank",
        )
        wallet = Wallet(user_id=owner.id, name="Savings", category="Savings")
        beneficiary = Beneficiary(
            user_id=owner.id,
            name="Rent",
            category="Housing",
            bank_name="Example Bank",
            bank_code="058",
            account_number="1234567890",
        )
        db.add_all([owner_account, other_account, wallet, beneficiary])
        db.flush()

        owner_payin = SalaryPayin(
            salary_account_id=owner_account.id,
            provider_reference="history-owner-payin",
            amount_minor=10_000,
            received_at=now - timedelta(days=2),
        )
        other_payin = SalaryPayin(
            salary_account_id=other_account.id,
            provider_reference="history-other-payin",
            amount_minor=5_000,
            received_at=now,
        )
        db.add_all([owner_payin, other_payin])
        db.flush()
        owner_payin_transaction = post_salary_payin(db, owner_payin)
        other_payin_transaction = post_salary_payin(db, other_payin)

        salary_ledger = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.salary_account_id == owner_account.id
            )
        )
        assert salary_ledger is not None
        wallet_ledger = LedgerAccount(
            code=f"wallet:{wallet.id}:NGN",
            account_type="liability",
            currency="NGN",
            user_id=owner.id,
            wallet_id=wallet.id,
        )
        db.add(wallet_ledger)
        db.flush()

        rule = SplitRule(
            user_id=owner.id,
            name="Savings allocation",
            destination_type="wallet",
            wallet_id=wallet.id,
            allocation_method="fixed_amount",
            amount_minor=2_000,
            priority=1,
            status="active",
        )
        beneficiary_rule = SplitRule(
            user_id=owner.id,
            name="Rent transfer",
            destination_type="beneficiary",
            beneficiary_id=beneficiary.id,
            allocation_method="fixed_amount",
            amount_minor=1_000,
            priority=2,
            status="active",
        )
        owner_execution = _execution(
            user_id=owner.id,
            salary_payin_id=owner_payin.id,
            trigger_type="automatic",
            idempotency_key=None,
            created_at=now,
        )
        owner_execution.status = "pending"
        manual_execution = _execution(
            user_id=owner.id,
            salary_payin_id=None,
            trigger_type="manual",
            idempotency_key="history-manual-run",
            created_at=now + timedelta(minutes=1),
        )
        owner_execution.total_beneficiary_allocated_minor = 1_000
        owner_execution.remaining_amount_minor = 7_000
        other_execution = _execution(
            user_id=other.id,
            salary_payin_id=other_payin.id,
            trigger_type="automatic",
            idempotency_key=None,
            created_at=now,
        )
        db.add_all(
            [rule, beneficiary_rule, owner_execution, manual_execution, other_execution]
        )
        db.flush()

        allocation_transaction = LedgerTransaction(
            salary_payin_id=None,
            currency="NGN",
            posted_at=now,
        )
        db.add(allocation_transaction)
        db.flush()
        hold_ledger = LedgerAccount(
            code=f"beneficiary-transfer-hold:{owner.id}:NGN",
            account_type="liability",
            currency="NGN",
            user_id=owner.id,
        )
        reservation_transaction = LedgerTransaction(
            salary_payin_id=None,
            currency="NGN",
            posted_at=now - timedelta(minutes=1),
        )
        db.add_all([hold_ledger, reservation_transaction])
        db.flush()
        reservation_item = SplitExecutionItem(
            execution_id=owner_execution.id,
            rule_id=beneficiary_rule.id,
            rule_name=beneficiary_rule.name,
            destination_type="beneficiary",
            beneficiary_id=beneficiary.id,
            destination_name=beneficiary.name,
            destination_category=beneficiary.category,
            priority=2,
            requested_amount_minor=1_000,
            actual_amount_minor=1_000,
            status="transfer_queued",
            ledger_transaction_id=reservation_transaction.id,
        )
        db.add(reservation_item)
        db.flush()
        transfer = BeneficiaryTransfer(
            execution_item_id=reservation_item.id,
            reference=f"ps-{reservation_item.id.hex}",
            amount_minor=1_000,
            status="queued",
            bank_code_snapshot=beneficiary.bank_code,
            account_number_snapshot=beneficiary.account_number,
            attempt_count=0,
            next_attempt_at=now,
        )
        db.add_all(
            [
                SplitExecutionItem(
                    execution_id=owner_execution.id,
                    rule_id=rule.id,
                    rule_name=rule.name,
                    destination_type="wallet",
                    wallet_id=wallet.id,
                    destination_name=wallet.name,
                    destination_category=wallet.category,
                    priority=1,
                    requested_amount_minor=2_000,
                    actual_amount_minor=2_000,
                    status="allocated",
                    ledger_transaction_id=allocation_transaction.id,
                ),
                LedgerEntry(
                    ledger_transaction_id=allocation_transaction.id,
                    ledger_account_id=salary_ledger.id,
                    side="debit",
                    amount_minor=2_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=allocation_transaction.id,
                    ledger_account_id=wallet_ledger.id,
                    side="credit",
                    amount_minor=2_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=reservation_transaction.id,
                    ledger_account_id=salary_ledger.id,
                    side="debit",
                    amount_minor=1_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=reservation_transaction.id,
                    ledger_account_id=hold_ledger.id,
                    side="credit",
                    amount_minor=1_000,
                ),
                transfer,
            ]
        )
        db.commit()
        identifiers = {
            "owner_payin_transaction": owner_payin_transaction.id,
            "allocation_transaction": allocation_transaction.id,
            "reservation_transaction": reservation_transaction.id,
            "other_transaction": other_payin_transaction.id,
            "owner_manual_execution": manual_execution.id,
            "other_execution": other_execution.id,
        }
    return owner_headers, identifiers


@pytest.mark.anyio
async def test_transaction_history_is_paginated_filtered_and_owner_scoped(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    owner_headers, identifiers = _seed_history(session_factory)

    first_page = await client.get(
        "/api/v1/transactions",
        params={"limit": 1, "offset": 0},
        headers=owner_headers,
    )
    assert first_page.status_code == 200
    assert first_page.json()["total"] == 3
    assert first_page.json()["items"][0]["id"] == str(
        identifiers["allocation_transaction"]
    )
    allocation = first_page.json()["items"][0]
    assert allocation["transaction_type"] == "wallet_allocation"
    assert allocation["amount_minor"] == 2_000
    assert allocation["direction"] == "internal"
    assert len(allocation["entries"]) == 2

    second_page = await client.get(
        "/api/v1/transactions",
        params={"limit": 1, "offset": 1},
        headers=owner_headers,
    )
    assert second_page.status_code == 200
    assert second_page.json()["items"][0]["id"] == str(
        identifiers["reservation_transaction"]
    )
    assert second_page.json()["items"][0]["transaction_type"] == "beneficiary_reservation"
    assert second_page.json()["items"][0]["transfer_reference"] is not None
    assert second_page.json()["items"][0]["transfer_status"] == "queued"

    third_page = await client.get(
        "/api/v1/transactions",
        params={"limit": 1, "offset": 2},
        headers=owner_headers,
    )
    assert third_page.status_code == 200
    assert third_page.json()["items"][0]["transaction_type"] == "salary_payin"

    start_date = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    filtered = await client.get(
        "/api/v1/transactions",
        params={"start_date": start_date},
        headers=owner_headers,
    )
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 2
    assert filtered.json()["items"][0]["transaction_type"] == "wallet_allocation"

    details = await client.get(
        f"/api/v1/transactions/{identifiers['owner_payin_transaction']}",
        headers=owner_headers,
    )
    assert details.status_code == 200
    assert details.json()["transaction_type"] == "salary_payin"
    assert details.json()["salary_payin_id"] is not None

    other_user_transaction = await client.get(
        f"/api/v1/transactions/{identifiers['other_transaction']}",
        headers=owner_headers,
    )
    assert other_user_transaction.status_code == 404

    invalid_range = await client.get(
        "/api/v1/transactions",
        params={"start_date": "2026-12-13", "end_date": "2026-12-12"},
        headers=owner_headers,
    )
    assert invalid_range.status_code == 422


@pytest.mark.anyio
async def test_split_execution_history_filters_by_owner_and_trigger(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    owner_headers, identifiers = _seed_history(session_factory)

    first_page = await client.get(
        "/api/v1/split-executions",
        params={"limit": 1},
        headers=owner_headers,
    )
    assert first_page.status_code == 200
    assert first_page.json()["total"] == 2
    assert first_page.json()["items"][0]["trigger_type"] == "manual"

    manual = await client.get(
        "/api/v1/split-executions",
        params={"status": "completed", "trigger_type": "manual"},
        headers=owner_headers,
    )
    assert manual.status_code == 200
    assert manual.json()["total"] == 1
    assert manual.json()["items"][0]["id"] == str(
        identifiers["owner_manual_execution"]
    )

    other_user_execution = await client.get(
        f"/api/v1/split-executions/{identifiers['other_execution']}",
        headers=owner_headers,
    )
    assert other_user_execution.status_code == 404


@pytest.mark.anyio
async def test_statement_downloads_include_owner_scoped_rows_and_reconciled_totals(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    owner_headers, identifiers = _seed_history(session_factory)
    today = datetime.now(UTC).date()
    params = {
        "start_date": (today - timedelta(days=3)).isoformat(),
        "end_date": today.isoformat(),
    }

    csv_response = await client.get(
        "/api/v1/statements.csv",
        params=params,
        headers=owner_headers,
    )
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert 'attachment; filename="paysplit-statement-' in csv_response.headers[
        "content-disposition"
    ]
    assert csv_response.headers["cache-control"] == "private, no-store"

    rows = list(csv.DictReader(StringIO(csv_response.text)))
    transactions = [row for row in rows if row["record_type"] == "transaction"]
    totals = {
        row["direction"]: int(row["amount_minor"])
        for row in rows
        if row["record_type"] == "summary"
    }
    assert len(transactions) == 3
    assert identifiers["other_transaction"] not in {
        row["transaction_id"] for row in transactions
    }
    assert totals == {"debit": 0, "credit": 10_000, "internal": 3_000}

    pdf_response = await client.get(
        "/api/v1/statements.pdf",
        params=params,
        headers=owner_headers,
    )
    assert pdf_response.status_code == 200
    assert pdf_response.headers["content-type"] == "application/pdf"
    assert pdf_response.content.startswith(b"%PDF-")
    assert pdf_response.headers["cache-control"] == "private, no-store"

    receipt = await client.get(
        f"/api/v1/transactions/{identifiers['owner_payin_transaction']}/receipt.pdf",
        headers=owner_headers,
    )
    assert receipt.status_code == 200
    assert receipt.content.startswith(b"%PDF-")
    assert receipt.headers["cache-control"] == "private, no-store"

    other_user_receipt = await client.get(
        f"/api/v1/transactions/{identifiers['other_transaction']}/receipt.pdf",
        headers=owner_headers,
    )
    assert other_user_receipt.status_code == 404

    invalid_range = await client.get(
        "/api/v1/statements.csv",
        params={
            "start_date": (today + timedelta(days=1)).isoformat(),
            "end_date": today.isoformat(),
        },
        headers=owner_headers,
    )
    assert invalid_range.status_code == 422
