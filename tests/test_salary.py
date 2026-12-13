import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from paysplit_api.audit.models import AuditEvent
from paysplit_api.auth.models import AuthSession, User
from paysplit_api.auth.security import hash_token
from paysplit_api.config import Settings
from paysplit_api.database import Base, get_db
from paysplit_api.destinations.models import Beneficiary, Wallet
from paysplit_api.kyc.models import KycVerification
from paysplit_api.kyc.providers.base import VerificationStatus
from paysplit_api.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from paysplit_api.main import app
from paysplit_api.notifications.models import Notification
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.salary.providers.base import ProviderPayin, ProviderSalaryAccount
from paysplit_api.salary.providers.paystack import (
    InvalidPaystackSignature,
    PaystackProvider,
    get_salary_account_provider,
)
from paysplit_api.split_execution.models import SplitExecution, SplitExecutionItem
from paysplit_api.split_rules.models import SplitRule
from paysplit_api.transfers.models import BeneficiaryTransfer
from paysplit_api.transfers.providers.base import ProviderTransfer, ProviderTransferEvent


class StubSalaryProvider:
    def __init__(self) -> None:
        self.provision_calls = 0
        self.payin: ProviderPayin | None = None
        self.parse_calls = 0
        self.transfer_event: ProviderTransferEvent | None = None

    def provision_salary_account(
        self,
        *,
        email: str,
        first_name: str,
        last_name: str,
        phone_number: str,
    ) -> ProviderSalaryAccount:
        self.provision_calls += 1
        return ProviderSalaryAccount(
            customer_code="CUS_paystack_customer",
            account_number="9930000737",
            account_name="Ari User",
            bank_name="Paystack-Titan",
            currency="NGN",
        )

    def parse_payin_webhook(
        self,
        raw_body: bytes,
        signature: str | None,
    ) -> ProviderPayin | None:
        self.parse_calls += 1
        return self.payin

    def create_transfer_recipient(
        self,
        *,
        name: str,
        bank_code: str,
        account_number: str,
    ) -> str:
        return "RCP_stub"

    def initiate_transfer(
        self,
        *,
        amount_minor: int,
        recipient_code: str,
        reference: str,
        reason: str,
    ) -> ProviderTransfer:
        raise NotImplementedError

    def verify_transfer(self, reference: str) -> ProviderTransfer | None:
        return None

    def parse_transfer_webhook(
        self,
        raw_body: bytes,
        signature: str | None,
    ) -> ProviderTransferEvent | None:
        return self.transfer_event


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
def provider() -> StubSalaryProvider:
    return StubSalaryProvider()


@pytest.fixture
async def client(
    anyio_backend: str,
    session_factory: sessionmaker[Session],
    provider: StubSalaryProvider,
) -> AsyncIterator[AsyncClient]:
    def override_get_db() -> Generator[Session, None, None]:
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_salary_account_provider] = lambda: provider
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
    raw_token = "salary-test-session-token"
    with session_factory() as db:
        user = User(
            first_name="Ari",
            last_name="User",
            email="ari.salary@example.com",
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
async def test_salary_account_requires_approved_kyc_and_is_idempotent(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session_factory: sessionmaker[Session],
    provider: StubSalaryProvider,
) -> None:
    denied = await client.post("/api/v1/salary-account", headers=auth_headers)
    assert denied.status_code == 403
    assert denied.json()["detail"]["reason"] == "kyc_required"
    assert provider.provision_calls == 0

    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari.salary@example.com"))
        assert user is not None
        db.add(
            KycVerification(
                user_id=user.id,
                document_type="bvn",
                status=VerificationStatus.APPROVED.value,
                provider_reference="kyc-approved-reference",
            )
        )
        db.commit()

    incomplete_profile = await client.post("/api/v1/salary-account", headers=auth_headers)
    assert incomplete_profile.status_code == 422
    assert provider.provision_calls == 0

    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari.salary@example.com"))
        assert user is not None
        user.country = "NG"
        user.phone_number = "+2348031234567"
        db.commit()

    provisioned = await client.post("/api/v1/salary-account", headers=auth_headers)
    assert provisioned.status_code == 201
    assert provisioned.json()["account_number"] == "9930000737"
    assert provisioned.json()["currency"] == "NGN"

    repeated = await client.post("/api/v1/salary-account", headers=auth_headers)
    assert repeated.status_code == 200
    assert repeated.json()["id"] == provisioned.json()["id"]
    assert provider.provision_calls == 1


@pytest.mark.anyio
async def test_salary_account_balance_uses_available_ledger_liability(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari.salary@example.com"))
        assert user is not None
        account = SalaryAccount(
            user_id=user.id,
            provider_customer_code="CUS_salary-balance",
            account_number="9876543210",
            account_name="Ari User",
            bank_name="Example Bank",
        )
        db.add(account)
        db.commit()
        account_id = account.id

    empty_balance = await client.get("/api/v1/salary-account/balance", headers=auth_headers)
    assert empty_balance.status_code == 200
    assert empty_balance.json() == {
        "salary_account_id": str(account_id),
        "currency": "NGN",
        "available_balance_minor": 0,
    }

    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari.salary@example.com"))
        account = db.get(SalaryAccount, account_id)
        assert user is not None and account is not None
        now = datetime.now(UTC)
        payin = SalaryPayin(
            salary_account_id=account.id,
            provider_reference="salary-balance-payin",
            amount_minor=10_000,
            received_at=now,
        )
        salary_ledger = LedgerAccount(
            code=f"salary:{account.id}:NGN",
            account_type="liability",
            currency="NGN",
            user_id=user.id,
            salary_account_id=account.id,
        )
        clearing_ledger = LedgerAccount(
            code="provider:paystack:clearing:NGN",
            account_type="asset",
            currency="NGN",
        )
        wallet = Wallet(user_id=user.id, name="Rent", category="Housing")
        db.add_all([payin, salary_ledger, clearing_ledger, wallet])
        db.flush()
        wallet_ledger = LedgerAccount(
            code=f"wallet:{wallet.id}:NGN",
            account_type="liability",
            currency="NGN",
            user_id=user.id,
            wallet_id=wallet.id,
        )
        hold_ledger = LedgerAccount(
            code=f"beneficiary-transfer-hold:{user.id}:NGN",
            account_type="liability",
            currency="NGN",
            user_id=user.id,
        )
        db.add_all([wallet_ledger, hold_ledger])
        db.flush()

        payin_transaction = LedgerTransaction(
            salary_payin_id=payin.id,
            currency="NGN",
            posted_at=now,
        )
        wallet_transaction = LedgerTransaction(
            salary_payin_id=None,
            currency="NGN",
            posted_at=now,
        )
        hold_transaction = LedgerTransaction(
            salary_payin_id=None,
            currency="NGN",
            posted_at=now,
        )
        db.add_all([payin_transaction, wallet_transaction, hold_transaction])
        db.flush()
        db.add_all(
            [
                LedgerEntry(
                    ledger_transaction_id=payin_transaction.id,
                    ledger_account_id=clearing_ledger.id,
                    side="debit",
                    amount_minor=10_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=payin_transaction.id,
                    ledger_account_id=salary_ledger.id,
                    side="credit",
                    amount_minor=10_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=wallet_transaction.id,
                    ledger_account_id=salary_ledger.id,
                    side="debit",
                    amount_minor=3_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=wallet_transaction.id,
                    ledger_account_id=wallet_ledger.id,
                    side="credit",
                    amount_minor=3_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=hold_transaction.id,
                    ledger_account_id=salary_ledger.id,
                    side="debit",
                    amount_minor=1_000,
                ),
                LedgerEntry(
                    ledger_transaction_id=hold_transaction.id,
                    ledger_account_id=hold_ledger.id,
                    side="credit",
                    amount_minor=1_000,
                ),
            ]
        )
        db.commit()

    balance = await client.get("/api/v1/salary-account/balance", headers=auth_headers)
    assert balance.status_code == 200
    assert balance.json()["available_balance_minor"] == 6_000

    other_user_headers = {"Authorization": "Bearer other-salary-session"}
    with session_factory() as db:
        other_user = User(
            first_name="Other",
            last_name="User",
            email="other-salary-balance@example.com",
            password_hash="unused",
            email_verified_at=datetime.now(UTC),
        )
        db.add(other_user)
        db.flush()
        db.add(
            AuthSession(
                user_id=other_user.id,
                token_hash=hash_token("other-salary-session"),
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        db.commit()
    no_account = await client.get("/api/v1/salary-account/balance", headers=other_user_headers)
    assert no_account.status_code == 404


@pytest.mark.anyio
async def test_paystack_webhook_records_each_provider_reference_once(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session_factory: sessionmaker[Session],
    provider: StubSalaryProvider,
) -> None:
    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari.salary@example.com"))
        assert user is not None
        wallet = Wallet(user_id=user.id, name="Emergency", category="Savings")
        db.add(
            SalaryAccount(
                user_id=user.id,
                provider_customer_code="CUS_paystack_customer",
                account_number="9930000737",
                account_name="Ari User",
                bank_name="Paystack-Titan",
            )
        )
        db.add(wallet)
        db.flush()
        db.add(
            SplitRule(
                user_id=user.id,
                name="Emergency savings",
                destination_type="wallet",
                wallet_id=wallet.id,
                allocation_method="fixed_amount",
                amount_minor=50_000,
                priority=1,
                status="active",
            )
        )
        db.commit()

    provider.payin = ProviderPayin(
        customer_code="CUS_paystack_customer",
        reference="salary-reference-1",
        amount_minor=12_505_000,
        currency="NGN",
    )
    body = b'{"event":"charge.success"}'
    oversized = await client.post(
        "/api/v1/webhooks/paystack",
        content=b"x" * 1_048_577,
        headers={"x-paystack-signature": "verified-by-stub"},
    )
    assert oversized.status_code == 413
    assert provider.parse_calls == 0

    first = await client.post(
        "/api/v1/webhooks/paystack",
        content=body,
        headers={"x-paystack-signature": "verified-by-stub"},
    )
    duplicate = await client.post(
        "/api/v1/webhooks/paystack",
        content=body,
        headers={"x-paystack-signature": "verified-by-stub"},
    )
    assert first.status_code == 204
    assert duplicate.status_code == 204
    assert provider.parse_calls == 2

    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(SalaryPayin)) == 1
        assert db.scalar(select(func.count()).select_from(LedgerTransaction)) == 1
        assert db.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.event_type == "salary_received")
        ) == 1
        assert db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.action == "salary_payin_received")
        ) == 1
        execution = db.scalar(select(SplitExecution))
        assert execution is not None
        assert execution.status == "failed"
        assert execution.total_wallet_allocated_minor == 0
        execution_item = db.scalar(select(SplitExecutionItem))
        assert execution_item is not None
        assert execution_item.status == "skipped_financial_eligibility"
        ledger_transaction = db.scalar(select(LedgerTransaction))
        assert ledger_transaction is not None
        entries = list(
            db.scalars(
                select(LedgerEntry).where(
                    LedgerEntry.ledger_transaction_id == ledger_transaction.id,
                )
            )
        )
        assert len(entries) == 2
        assert sum(entry.amount_minor for entry in entries if entry.side == "debit") == (
            12_505_000
        )
        assert sum(entry.amount_minor for entry in entries if entry.side == "credit") == (
            12_505_000
        )
        clearing_account = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.code == "provider:paystack:clearing:NGN",
            )
        )
        assert clearing_account is not None
        assert clearing_account.account_type == "asset"
        accounts_by_id = {
            account.id: account for account in db.scalars(select(LedgerAccount))
        }
        assert any(
            entry.side == "debit"
            and accounts_by_id[entry.ledger_account_id].account_type == "asset"
            for entry in entries
        )
        assert any(
            entry.side == "credit"
            and accounts_by_id[entry.ledger_account_id].account_type == "liability"
            for entry in entries
        )

    history = await client.get("/api/v1/salary-account/payins", headers=auth_headers)
    assert history.status_code == 200
    assert history.json()[0]["amount_minor"] == 12_505_000


@pytest.mark.anyio
async def test_confirmed_payin_allocates_wallets_and_queues_beneficiary_transfer(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session_factory: sessionmaker[Session],
    provider: StubSalaryProvider,
) -> None:
    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari.salary@example.com"))
        assert user is not None
        salary_account = SalaryAccount(
            user_id=user.id,
            provider_customer_code="CUS_paystack_customer",
            account_number="9930000737",
            account_name="Ari User",
            bank_name="Paystack-Titan",
        )
        rent_wallet = Wallet(user_id=user.id, name="Rent", category="Housing")
        savings_wallet = Wallet(user_id=user.id, name="Savings", category="Savings")
        beneficiary = Beneficiary(
            user_id=user.id,
            name="Utilities",
            category="Bills",
            bank_name="Example Bank",
            bank_code="058",
            account_number="0012345678",
        )
        db.add_all(
            [
                KycVerification(
                    user_id=user.id,
                    document_type="bvn",
                    status=VerificationStatus.APPROVED.value,
                    provider_reference="kyc-ledger-approved",
                ),
                salary_account,
                rent_wallet,
                savings_wallet,
                beneficiary,
            ]
        )
        db.flush()
        db.add_all(
            [
                SplitRule(
                    user_id=user.id,
                    name="Utilities payment",
                    destination_type="beneficiary",
                    beneficiary_id=beneficiary.id,
                    allocation_method="fixed_amount",
                    amount_minor=1_000,
                    priority=1,
                    status="active",
                ),
                SplitRule(
                    user_id=user.id,
                    name="Monthly rent",
                    destination_type="wallet",
                    wallet_id=rent_wallet.id,
                    allocation_method="fixed_amount",
                    amount_minor=5_000,
                    priority=2,
                    status="active",
                ),
                SplitRule(
                    user_id=user.id,
                    name="Savings",
                    destination_type="wallet",
                    wallet_id=savings_wallet.id,
                    allocation_method="percentage",
                    percentage=20,
                    priority=3,
                    status="active",
                ),
            ]
        )
        db.commit()
        salary_account_id = salary_account.id

    provider.payin = ProviderPayin(
        customer_code="CUS_paystack_customer",
        reference="salary-reference-wallet-split",
        amount_minor=20_000,
        currency="NGN",
    )
    first = await client.post(
        "/api/v1/webhooks/paystack",
        content=b"{}",
        headers={"x-paystack-signature": "stub"},
    )
    duplicate = await client.post(
        "/api/v1/webhooks/paystack",
        content=b"{}",
        headers={"x-paystack-signature": "stub"},
    )
    assert first.status_code == 204
    assert duplicate.status_code == 204

    with session_factory() as db:
        payin = db.scalar(
            select(SalaryPayin).where(
                SalaryPayin.provider_reference == "salary-reference-wallet-split"
            )
        )
        assert payin is not None
        execution = db.scalar(
            select(SplitExecution).where(SplitExecution.salary_payin_id == payin.id)
        )
        assert execution is not None
        assert execution.status == "pending"
        assert execution.total_wallet_allocated_minor == 9_000
        assert execution.total_beneficiary_allocated_minor == 1_000
        assert execution.remaining_amount_minor == 10_000
        items = list(
            db.scalars(
                select(SplitExecutionItem)
                .where(SplitExecutionItem.execution_id == execution.id)
                .order_by(SplitExecutionItem.priority)
            )
        )
        assert [item.status for item in items] == [
            "transfer_queued",
            "allocated",
            "allocated",
        ]
        assert [item.actual_amount_minor for item in items] == [1_000, 5_000, 4_000]
        transfer = db.scalar(select(BeneficiaryTransfer))
        assert transfer is not None
        assert transfer.status == "queued"
        assert transfer.reference.startswith("ps-")
        assert db.scalar(select(func.count()).select_from(SplitExecution)) == 1
        assert db.scalar(select(func.count()).select_from(LedgerTransaction)) == 4

        salary_ledger_account = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.salary_account_id == salary_account_id,
            )
        )
        assert salary_ledger_account is not None
        salary_credits = db.scalar(
            select(func.coalesce(func.sum(LedgerEntry.amount_minor), 0)).where(
                LedgerEntry.ledger_account_id == salary_ledger_account.id,
                LedgerEntry.side == "credit",
            )
        )
        salary_debits = db.scalar(
            select(func.coalesce(func.sum(LedgerEntry.amount_minor), 0)).where(
                LedgerEntry.ledger_account_id == salary_ledger_account.id,
                LedgerEntry.side == "debit",
            )
        )
        assert salary_credits - salary_debits == 10_000
        for ledger_transaction in db.scalars(select(LedgerTransaction)):
            entries = list(
                db.scalars(
                    select(LedgerEntry).where(
                        LedgerEntry.ledger_transaction_id == ledger_transaction.id,
                    )
                )
            )
            assert sum(entry.amount_minor for entry in entries if entry.side == "debit") == (
                sum(entry.amount_minor for entry in entries if entry.side == "credit")
            )

    payin = await client.get("/api/v1/salary-account/payins", headers=auth_headers)
    payin_id = payin.json()[0]["id"]
    execution_view = await client.get(
        f"/api/v1/salary-account/payins/{payin_id}/split-execution",
        headers=auth_headers,
    )
    assert execution_view.status_code == 200
    assert execution_view.json()["total_wallet_allocated_minor"] == 9_000
    assert execution_view.json()["allocations"][0]["transfer_status"] == "queued"
    assert (
        await client.get(
            f"/api/v1/salary-account/payins/{payin_id}/split-preview",
            headers=auth_headers,
        )
    ).status_code == 409


@pytest.mark.anyio
async def test_paystack_transfer_webhook_settles_a_queued_beneficiary(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session_factory: sessionmaker[Session],
    provider: StubSalaryProvider,
) -> None:
    with session_factory() as db:
        user = db.scalar(select(User).where(User.email == "ari.salary@example.com"))
        assert user is not None
        account = SalaryAccount(
            user_id=user.id,
            provider_customer_code="CUS_paystack_customer",
            account_number="9930000737",
            account_name="Ari User",
            bank_name="Paystack-Titan",
        )
        beneficiary = Beneficiary(
            user_id=user.id,
            name="Rent",
            category="Housing",
            bank_name="Example Bank",
            bank_code="058",
            account_number="1234567890",
        )
        db.add_all(
            [
                account,
                beneficiary,
                KycVerification(
                    user_id=user.id,
                    document_type="bvn",
                    status=VerificationStatus.APPROVED.value,
                    provider_reference="kyc-transfer-webhook",
                ),
            ]
        )
        db.flush()
        db.add(
            SplitRule(
                user_id=user.id,
                name="Rent",
                destination_type="beneficiary",
                beneficiary_id=beneficiary.id,
                allocation_method="fixed_amount",
                amount_minor=3_000,
                priority=1,
                status="active",
            )
        )
        db.commit()

    provider.payin = ProviderPayin(
        customer_code="CUS_paystack_customer",
        reference="salary-reference-transfer-webhook",
        amount_minor=10_000,
        currency="NGN",
    )
    payin_response = await client.post(
        "/api/v1/webhooks/paystack",
        content=b"{}",
        headers={"x-paystack-signature": "stub"},
    )
    assert payin_response.status_code == 204
    with session_factory() as db:
        transfer = db.scalar(select(BeneficiaryTransfer))
        assert transfer is not None and transfer.status == "queued"
        reference = transfer.reference

    provider.transfer_event = ProviderTransferEvent(reference=reference, status="success")
    transfer_response = await client.post(
        "/api/v1/webhooks/paystack",
        content=b"{}",
        headers={"x-paystack-signature": "stub"},
    )
    assert transfer_response.status_code == 204
    duplicate_transfer_response = await client.post(
        "/api/v1/webhooks/paystack",
        content=b"{}",
        headers={"x-paystack-signature": "stub"},
    )
    assert duplicate_transfer_response.status_code == 204
    with session_factory() as db:
        transfer = db.scalar(select(BeneficiaryTransfer))
        item = db.scalar(select(SplitExecutionItem))
        execution = db.scalar(select(SplitExecution))
        assert transfer is not None and transfer.status == "succeeded"
        assert item is not None and item.status == "transferred"
        assert execution is not None and execution.status == "completed"
        receipt = db.scalar(
            select(Notification).where(
                Notification.event_type == "disbursement_receipt",
            )
        )
        assert receipt is not None
        assert receipt.email_sent_at is None
        assert "NGN 30.00" in receipt.message
        assert transfer.settlement_ledger_transaction_id is not None
        assert str(transfer.settlement_ledger_transaction_id) in receipt.message
        assert db.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.event_type == "disbursement_receipt")
        ) == 1

    payins = await client.get("/api/v1/salary-account/payins", headers=auth_headers)
    execution_view = await client.get(
        f"/api/v1/salary-account/payins/{payins.json()[0]['id']}/split-execution",
        headers=auth_headers,
    )
    assert execution_view.status_code == 200
    assert execution_view.json()["allocations"][0]["transfer_status"] == "succeeded"


def test_paystack_creates_a_customer_and_dedicated_account() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET" and request.url.path.startswith("/customer/"):
            return httpx.Response(404, json={"status": False})
        if request.method == "POST" and request.url.path == "/customer":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": {"id": 1173, "customer_code": "CUS_test_customer"},
                },
            )
        if request.method == "GET" and request.url.path == "/dedicated_account":
            return httpx.Response(200, json={"status": True, "data": []})
        if request.method == "POST" and request.url.path == "/dedicated_account":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": {
                        "customer": {"customer_code": "CUS_test_customer"},
                        "bank": {"name": "Paystack-Titan"},
                        "account_name": "Ari User",
                        "account_number": "9930000737",
                        "assigned": True,
                        "active": True,
                        "currency": "NGN",
                    },
                },
            )
        return httpx.Response(404, json={"status": False})

    provider = PaystackProvider(
        settings=Settings(paystack_secret_key=SecretStr("sk_test_paystack")),
        transport=httpx.MockTransport(respond),
    )
    account = provider.provision_salary_account(
        email="ari.salary@example.com",
        first_name="Ari",
        last_name="User",
        phone_number="+2348031234567",
    )

    assert account.account_number == "9930000737"
    assert [request.method for request in requests] == ["GET", "POST", "GET", "POST"]
    assert all(
        request.headers["Authorization"] == "Bearer sk_test_paystack" for request in requests
    )
    assert json.loads(requests[1].content) == {
        "email": "ari.salary@example.com",
        "first_name": "Ari",
        "last_name": "User",
        "phone": "+2348031234567",
    }
    assert json.loads(requests[3].content) == {"customer": "CUS_test_customer"}


def test_paystack_reuses_an_existing_customer_account() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET" and request.url.path.startswith("/customer/"):
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": {"id": 1173, "customer_code": "CUS_test_customer"},
                },
            )
        if request.method == "GET" and request.url.path == "/dedicated_account":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": [
                        {
                            "customer": {"customer_code": "CUS_test_customer"},
                            "bank": {"name": "Wema Bank"},
                            "account_name": "Ari User",
                            "account_number": "1234567890",
                            "assigned": True,
                            "active": True,
                            "currency": "NGN",
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"status": False})

    provider = PaystackProvider(
        settings=Settings(paystack_secret_key=SecretStr("sk_test_paystack")),
        transport=httpx.MockTransport(respond),
    )
    account = provider.provision_salary_account(
        email="ari.salary@example.com",
        first_name="Ari",
        last_name="User",
        phone_number="+2348031234567",
    )

    assert account.account_number == "1234567890"
    assert [request.method for request in requests] == ["GET", "GET"]
    assert requests[1].url.params["customer"] == "1173"


def test_paystack_signature_uses_exact_raw_body_and_sha512() -> None:
    raw_body = json.dumps(
        {
            "event": "charge.success",
            "data": {
                "status": "success",
                "customer": {"customer_code": "CUS_test_customer"},
                "reference": "payin-ref",
                "amount": 500_000,
                "currency": "NGN",
            },
        },
        separators=(",", ":"),
    ).encode()
    signature = hmac.new(b"sk_test_paystack", raw_body, hashlib.sha512).hexdigest()
    provider = PaystackProvider(
        settings=Settings(paystack_secret_key=SecretStr("sk_test_paystack")),
    )

    payin = provider.parse_payin_webhook(raw_body, signature)
    assert payin is not None
    assert payin.amount_minor == 500_000
    assert payin.reference == "payin-ref"
    with pytest.raises(InvalidPaystackSignature):
        provider.parse_payin_webhook(raw_body + b" ", signature)
