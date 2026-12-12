import hashlib
import hmac
import importlib
import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from paysplit_api.auth.models import User
from paysplit_api.config import Settings
from paysplit_api.database import Base
from paysplit_api.destinations.models import Beneficiary
from paysplit_api.ledger.models import (
    LedgerAccount,
    LedgerEntry,
    LedgerTransaction,
)
from paysplit_api.ledger.service import PAYSTACK_CLEARING_ACCOUNT_CODE, ledger_account_balance
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.salary.providers.paystack import (
    InvalidPaystackSignature,
    PaystackProvider,
    PaystackUnavailable,
)
from paysplit_api.split_execution.models import SplitExecution, SplitExecutionItem
from paysplit_api.split_rules.models import SplitRule
from paysplit_api.transfers.models import BeneficiaryTransfer
from paysplit_api.transfers.providers.base import ProviderTransfer
from paysplit_api.transfers.service import (
    apply_transfer_webhook,
    process_next_transfer,
    queue_beneficiary_transfer,
)

importlib.import_module("paysplit_api.main")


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


class StubTransferProvider:
    def __init__(
        self,
        *,
        verified: ProviderTransfer | None = None,
        initiated: ProviderTransfer | None = None,
        initiation_error: Exception | None = None,
    ) -> None:
        self.verified = verified
        self.initiated = initiated or ProviderTransfer(
            reference="",
            status="pending",
            transfer_code="TRF_test",
        )
        self.initiation_error = initiation_error
        self.recipient_requests: list[dict[str, str]] = []
        self.initiation_requests: list[dict[str, object]] = []
        self.verify_calls = 0

    def create_transfer_recipient(
        self,
        *,
        name: str,
        bank_code: str,
        account_number: str,
    ) -> str:
        self.recipient_requests.append(
            {
                "name": name,
                "bank_code": bank_code,
                "account_number": account_number,
            }
        )
        return "RCP_test"

    def initiate_transfer(
        self,
        *,
        amount_minor: int,
        recipient_code: str,
        reference: str,
        reason: str,
    ) -> ProviderTransfer:
        self.initiation_requests.append(
            {
                "amount_minor": amount_minor,
                "recipient_code": recipient_code,
                "reference": reference,
                "reason": reason,
            }
        )
        if self.initiation_error is not None:
            raise self.initiation_error
        return ProviderTransfer(
            reference=reference,
            status=self.initiated.status,
            transfer_code=self.initiated.transfer_code,
        )

    def verify_transfer(self, reference: str) -> ProviderTransfer | None:
        self.verify_calls += 1
        if self.verified is None:
            return None
        return ProviderTransfer(
            reference=reference,
            status=self.verified.status,
            transfer_code=self.verified.transfer_code,
        )

    def parse_transfer_webhook(self, raw_body: bytes, signature: str | None):
        return None


def create_queued_transfer(
    session_factory: sessionmaker[Session],
    *,
    manual: bool = False,
) -> tuple[UUID, UUID]:
    with session_factory() as db:
        now = datetime.now(UTC)
        user = User(
            first_name="Ari",
            last_name="User",
            email="transfer@example.com",
            password_hash="unused",
        )
        db.add(user)
        db.flush()
        salary_account = SalaryAccount(
            user_id=user.id,
            provider_customer_code="CUS_transfer",
            account_number="0123456789",
            account_name="Ari User",
            bank_name="Example Bank",
        )
        beneficiary = Beneficiary(
            user_id=user.id,
            name="Rent",
            category="Housing",
            bank_name="Example Bank",
            bank_code="058",
            account_number="1234567890",
        )
        db.add_all([salary_account, beneficiary])
        db.flush()
        payin = SalaryPayin(
            salary_account_id=salary_account.id,
            provider_reference="transfer-payin",
            amount_minor=10_000,
            received_at=now,
        )
        salary_ledger = LedgerAccount(
            code=f"salary:{salary_account.id}:NGN",
            account_type="liability",
            currency="NGN",
            user_id=user.id,
            salary_account_id=salary_account.id,
        )
        clearing_ledger = LedgerAccount(
            code=PAYSTACK_CLEARING_ACCOUNT_CODE,
            account_type="asset",
            currency="NGN",
        )
        db.add_all([payin, salary_ledger, clearing_ledger])
        db.flush()
        payin_transaction = LedgerTransaction(
            salary_payin_id=payin.id,
            currency="NGN",
            posted_at=now,
        )
        db.add(payin_transaction)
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
            ]
        )
        rule = SplitRule(
            user_id=user.id,
            name="Rent",
            destination_type="beneficiary",
            beneficiary_id=beneficiary.id,
            allocation_method="fixed_amount",
            amount_minor=5_000,
            priority=1,
            status="active",
        )
        execution = SplitExecution(
            user_id=user.id,
            salary_payin_id=None if manual else payin.id,
            idempotency_key="manual-transfer-run" if manual else None,
            currency="NGN",
            trigger_type="manual" if manual else "automatic",
            status="pending",
            salary_amount_minor=10_000,
            starting_available_minor=10_000,
            total_wallet_allocated_minor=0,
            total_beneficiary_allocated_minor=5_000,
            remaining_amount_minor=5_000,
        )
        db.add_all([rule, execution])
        db.flush()
        item = SplitExecutionItem(
            execution_id=execution.id,
            rule_id=rule.id,
            rule_name=rule.name,
            destination_type="beneficiary",
            beneficiary_id=beneficiary.id,
            destination_name=beneficiary.name,
            destination_category=beneficiary.category,
            priority=1,
            requested_amount_minor=5_000,
            actual_amount_minor=0,
            status="skipped_provider_unavailable",
        )
        db.add(item)
        db.flush()
        transfer = queue_beneficiary_transfer(
            db,
            user_id=user.id,
            item=item,
            beneficiary=beneficiary,
            salary_ledger_account=salary_ledger,
            amount_minor=5_000,
        )
        db.commit()
        return transfer.id, item.id


def test_worker_submits_and_settles_a_transfer_and_reconciles_reversal(
    session_factory: sessionmaker[Session],
) -> None:
    transfer_id, item_id = create_queued_transfer(session_factory)
    with session_factory() as db:
        beneficiary = db.scalar(select(Beneficiary))
        assert beneficiary is not None
        beneficiary.account_number = "9876543210"
        db.commit()
    provider = StubTransferProvider(
        initiated=ProviderTransfer(reference="", status="success", transfer_code="TRF_test")
    )

    assert process_next_transfer(session_factory, provider)
    with session_factory() as db:
        transfer = db.get(BeneficiaryTransfer, transfer_id)
        item = db.get(SplitExecutionItem, item_id)
        execution = db.scalar(select(SplitExecution))
        salary_account = db.scalar(
            select(LedgerAccount).where(LedgerAccount.salary_account_id.is_not(None))
        )
        clearing_account = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.code == PAYSTACK_CLEARING_ACCOUNT_CODE
            )
        )
        assert transfer is not None and transfer.status == "succeeded"
        assert transfer.provider_transfer_code == "TRF_test"
        assert transfer.bank_code_snapshot is None
        assert transfer.account_number_snapshot is None
        assert item is not None and item.status == "transferred"
        assert execution is not None and execution.status == "completed"
        assert salary_account is not None
        assert ledger_account_balance(db, salary_account) == 5_000
        assert clearing_account is not None
        assert ledger_account_balance(db, clearing_account) == 5_000
        reference = transfer.reference
        assert provider.recipient_requests == [
            {
                "name": "Rent",
                "bank_code": "058",
                "account_number": "1234567890",
            }
        ]

    with session_factory() as db:
        assert apply_transfer_webhook(db, reference=reference, status="reversed")
        transfer = db.get(BeneficiaryTransfer, transfer_id)
        item = db.get(SplitExecutionItem, item_id)
        execution = db.scalar(select(SplitExecution))
        salary_account = db.scalar(
            select(LedgerAccount).where(LedgerAccount.salary_account_id.is_not(None))
        )
        clearing_account = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.code == PAYSTACK_CLEARING_ACCOUNT_CODE
            )
        )
        assert transfer is not None and transfer.status == "reversed"
        assert item is not None and item.status == "transfer_reversed"
        assert execution is not None and execution.status == "failed"
        assert execution.total_beneficiary_allocated_minor == 0
        assert execution.remaining_amount_minor == 10_000
        assert salary_account is not None
        assert ledger_account_balance(db, salary_account) == 10_000
        assert clearing_account is not None
        assert ledger_account_balance(db, clearing_account) == 10_000


def test_worker_reconciles_manual_execution_transfers(
    session_factory: sessionmaker[Session],
) -> None:
    transfer_id, _ = create_queued_transfer(session_factory, manual=True)
    provider = StubTransferProvider(
        initiated=ProviderTransfer(reference="", status="success", transfer_code="TRF_manual")
    )

    assert process_next_transfer(session_factory, provider)
    with session_factory() as db:
        transfer = db.get(BeneficiaryTransfer, transfer_id)
        execution = db.scalar(select(SplitExecution))
        salary_account = db.scalar(
            select(LedgerAccount).where(LedgerAccount.salary_account_id.is_not(None))
        )
        assert transfer is not None and transfer.status == "succeeded"
        assert execution is not None and execution.status == "completed"
        assert execution.salary_payin_id is None
        assert salary_account is not None
        assert ledger_account_balance(db, salary_account) == 5_000


def test_failed_transfer_releases_reserved_salary_balance(
    session_factory: sessionmaker[Session],
) -> None:
    transfer_id, item_id = create_queued_transfer(session_factory)
    provider = StubTransferProvider(
        initiated=ProviderTransfer(reference="", status="failed", transfer_code="TRF_test")
    )

    assert process_next_transfer(session_factory, provider)
    with session_factory() as db:
        transfer = db.get(BeneficiaryTransfer, transfer_id)
        item = db.get(SplitExecutionItem, item_id)
        execution = db.scalar(select(SplitExecution))
        salary_account = db.scalar(
            select(LedgerAccount).where(LedgerAccount.salary_account_id.is_not(None))
        )
        assert transfer is not None and transfer.status == "failed"
        assert item is not None and item.status == "transfer_failed"
        assert item.actual_amount_minor == 0
        assert execution is not None and execution.status == "failed"
        assert execution.total_beneficiary_allocated_minor == 0
        assert execution.remaining_amount_minor == 10_000
        assert salary_account is not None
        assert ledger_account_balance(db, salary_account) == 10_000


def test_worker_retries_unknown_transfer_outcomes_with_stable_reference(
    session_factory: sessionmaker[Session],
) -> None:
    transfer_id, _ = create_queued_transfer(session_factory)
    provider = StubTransferProvider(initiation_error=PaystackUnavailable("timeout"))

    assert process_next_transfer(session_factory, provider)
    with session_factory() as db:
        transfer = db.get(BeneficiaryTransfer, transfer_id)
        assert transfer is not None
        reference = transfer.reference
        assert transfer.status == "queued"
        assert transfer.attempt_count == 1
        assert transfer.lease_expires_at is None
        next_attempt_at = transfer.next_attempt_at
        assert next_attempt_at.tzinfo is None
        assert next_attempt_at > datetime.now(UTC).replace(tzinfo=None)
        assert provider.initiation_requests[0]["reference"] == reference
        transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()

    provider.verified = ProviderTransfer(
        reference="",
        status="success",
        transfer_code="TRF_test",
    )
    assert process_next_transfer(session_factory, provider)
    assert len(provider.initiation_requests) == 1
    with session_factory() as db:
        transfer = db.get(BeneficiaryTransfer, transfer_id)
        assert transfer is not None and transfer.status == "succeeded"
        assert transfer.reference == reference


def test_worker_polls_submitted_transfers_without_reissuing_them(
    session_factory: sessionmaker[Session],
) -> None:
    transfer_id, item_id = create_queued_transfer(session_factory)
    provider = StubTransferProvider()
    assert process_next_transfer(session_factory, provider)
    assert len(provider.initiation_requests) == 1

    with session_factory() as db:
        transfer = db.get(BeneficiaryTransfer, transfer_id)
        assert transfer is not None and transfer.status == "submitted"
        transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()

    provider.verified = ProviderTransfer(
        reference="",
        status="success",
        transfer_code="TRF_test",
    )
    assert process_next_transfer(session_factory, provider)
    assert len(provider.initiation_requests) == 1
    with session_factory() as db:
        item = db.get(SplitExecutionItem, item_id)
        assert item is not None and item.status == "transferred"
        assert db.scalar(select(func.count()).select_from(LedgerTransaction)) == 3


def test_paystack_transfer_requests_and_signed_webhook() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST" and request.url.path == "/transferrecipient":
            return httpx.Response(
                200,
                json={"status": True, "data": {"recipient_code": "RCP_test"}},
            )
        if request.method == "POST" and request.url.path == "/transfer":
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": {
                        "reference": body["reference"],
                        "status": "pending",
                        "transfer_code": "TRF_test",
                    },
                },
            )
        if request.method == "GET" and request.url.path == "/transfer/verify/ps-reference":
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "data": {
                        "reference": "ps-reference",
                        "status": "success",
                        "transfer_code": "TRF_test",
                    },
                },
            )
        return httpx.Response(404, json={"status": False})

    provider = PaystackProvider(
        settings=Settings(paystack_secret_key=SecretStr("sk_test_paystack")),
        transport=httpx.MockTransport(respond),
    )
    recipient_code = provider.create_transfer_recipient(
        name="Rent",
        bank_code="058",
        account_number="1234567890",
    )
    initiated = provider.initiate_transfer(
        amount_minor=5_000,
        recipient_code=recipient_code,
        reference="ps-reference",
        reason="PaySplit beneficiary allocation",
    )
    verified = provider.verify_transfer("ps-reference")

    assert recipient_code == "RCP_test"
    assert initiated.status == "pending"
    assert verified is not None and verified.status == "success"
    assert [request.url.path for request in requests] == [
        "/transferrecipient",
        "/transfer",
        "/transfer/verify/ps-reference",
    ]
    assert all(
        request.headers["Authorization"] == "Bearer sk_test_paystack"
        for request in requests
    )
    transfer_body = json.loads(requests[1].content)
    assert transfer_body == {
        "source": "balance",
        "amount": 5_000,
        "recipient": "RCP_test",
        "reference": "ps-reference",
        "reason": "PaySplit beneficiary allocation",
        "currency": "NGN",
    }

    event_body = json.dumps(
        {"event": "transfer.success", "data": {"reference": "ps-reference"}},
        separators=(",", ":"),
    ).encode()
    signature = hmac.new(
        b"sk_test_paystack",
        event_body,
        hashlib.sha512,
    ).hexdigest()
    event = provider.parse_transfer_webhook(event_body, signature)
    assert event is not None
    assert event.reference == "ps-reference"
    assert event.status == "success"
    with pytest.raises(InvalidPaystackSignature):
        provider.parse_transfer_webhook(event_body, "bad-signature")
