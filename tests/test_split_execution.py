from collections.abc import AsyncIterator, Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from paysplit_api.auth.models import AuthSession, User
from paysplit_api.auth.security import hash_token
from paysplit_api.database import Base, get_db
from paysplit_api.destinations.models import Wallet
from paysplit_api.kyc.models import KycVerification
from paysplit_api.kyc.providers.base import VerificationStatus
from paysplit_api.ledger.models import LedgerAccount
from paysplit_api.ledger.service import ledger_account_balance, post_salary_payin
from paysplit_api.main import app
from paysplit_api.salary.models import SalaryAccount, SalaryPayin
from paysplit_api.split_execution.calculator import (
    AllocationRuleInput,
    ExecutionBlockReason,
    calculate_split_preview,
)
from paysplit_api.split_execution.models import SplitExecution
from paysplit_api.split_rules.models import AllocationMethod, SplitRule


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
) -> tuple[dict[str, str], UUID]:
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
        user_id = user.id
    return {"Authorization": f"Bearer {raw_token}"}, user_id


def rule_input(
    *,
    priority: int,
    method: AllocationMethod,
    amount_minor: int | None = None,
    percentage: Decimal | None = None,
    available: bool = True,
    created_at: datetime | None = None,
    execution_block_reason: ExecutionBlockReason | None = None,
) -> AllocationRuleInput:
    return AllocationRuleInput(
        id=uuid4(),
        name=f"Rule {priority}",
        destination_type="wallet",
        destination_id=uuid4(),
        destination_name=f"Wallet {priority}",
        destination_category="Savings",
        allocation_method=method,
        amount_minor=amount_minor,
        percentage=percentage,
        priority=priority,
        created_at=created_at or datetime.now(UTC),
        destination_available=available,
        execution_block_reason=execution_block_reason,
    )


def test_preview_uses_original_payin_and_continues_after_insufficient_funds() -> None:
    first = rule_input(priority=1, method="fixed_amount", amount_minor=80_000)
    percentage_rule = rule_input(
        priority=2,
        method="percentage",
        percentage=Decimal("50"),
    )
    final = rule_input(priority=3, method="fixed_amount", amount_minor=20_000)

    preview = calculate_split_preview(100_000, [final, percentage_rule, first])

    assert [item.rule_id for item in preview.allocations] == [
        first.id,
        percentage_rule.id,
        final.id,
    ]
    assert [item.requested_amount_minor for item in preview.allocations] == [
        80_000,
        50_000,
        20_000,
    ]
    assert [item.available_before_minor for item in preview.allocations] == [
        100_000,
        20_000,
        20_000,
    ]
    assert [item.status for item in preview.allocations] == [
        "planned",
        "skipped_insufficient_funds",
        "planned",
    ]
    assert preview.total_planned_amount_minor == 100_000
    assert preview.remaining_amount_minor == 0


def test_preview_uses_original_salary_base_with_existing_available_balance() -> None:
    fixed = rule_input(priority=1, method="fixed_amount", amount_minor=6_000)
    percentage = rule_input(
        priority=2,
        method="percentage",
        percentage=Decimal("30"),
    )

    preview = calculate_split_preview(
        10_000,
        [fixed, percentage],
        available_amount_minor=5_000,
    )

    assert [item.requested_amount_minor for item in preview.allocations] == [6_000, 3_000]
    assert [item.status for item in preview.allocations] == [
        "skipped_insufficient_funds",
        "planned",
    ]
    assert preview.total_planned_amount_minor == 3_000
    assert preview.remaining_amount_minor == 2_000


def test_preview_rounds_percentage_down_and_skips_unavailable_destinations() -> None:
    rounded = rule_input(
        priority=1,
        method="percentage",
        percentage=Decimal("33.33"),
    )
    unavailable = rule_input(
        priority=2,
        method="fixed_amount",
        amount_minor=40,
        available=False,
    )
    zero = rule_input(
        priority=3,
        method="percentage",
        percentage=Decimal("0.01"),
    )

    preview = calculate_split_preview(123, [rounded, unavailable, zero])

    assert preview.allocations[0].requested_amount_minor == 40
    assert preview.allocations[0].planned_amount_minor == 40
    assert preview.allocations[1].status == "skipped_destination_unavailable"
    assert preview.allocations[1].planned_amount_minor == 0
    assert preview.allocations[2].status == "skipped_rounded_to_zero"
    assert preview.remaining_amount_minor == 83


def test_preview_prioritizes_financial_eligibility_over_available_funds() -> None:
    rule = rule_input(
        priority=1,
        method="fixed_amount",
        amount_minor=80,
        execution_block_reason="financial_eligibility_required",
    )

    preview = calculate_split_preview(100, [rule], available_amount_minor=1_000)

    assert preview.allocations[0].status == "skipped_financial_eligibility"
    assert preview.allocations[0].planned_amount_minor == 0
    assert preview.remaining_amount_minor == 1_000


@pytest.mark.anyio
async def test_preview_is_owner_scoped_read_only_and_uses_active_rules(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers, user_id = create_auth_headers(
        session_factory,
        "preview@example.com",
        "preview-session",
    )
    with session_factory() as db:
        account = SalaryAccount(
            user_id=user_id,
            provider_customer_code="CUS_preview",
            account_number="0123456789",
            account_name="Ari User",
            bank_name="Example Bank",
        )
        wallet = Wallet(user_id=user_id, name="Rent", category="Housing")
        draft_wallet = Wallet(user_id=user_id, name="Draft savings", category="Savings")
        db.add_all(
            [
                account,
                wallet,
                draft_wallet,
                KycVerification(
                    user_id=user_id,
                    document_type="bvn",
                    status=VerificationStatus.APPROVED.value,
                    provider_reference="kyc-preview-approved",
                ),
            ]
        )
        db.flush()
        previous_payin = SalaryPayin(
            salary_account_id=account.id,
            provider_reference="payin-preview-previous",
            amount_minor=50_000,
            received_at=datetime.now(UTC) - timedelta(days=1),
        )
        payin = SalaryPayin(
            salary_account_id=account.id,
            provider_reference="payin-preview",
            amount_minor=100_000,
            received_at=datetime.now(UTC),
        )
        active_rule = SplitRule(
            user_id=user_id,
            name="Monthly rent",
            destination_type="wallet",
            wallet_id=wallet.id,
            allocation_method="fixed_amount",
            amount_minor=125_000,
            priority=1,
            status="active",
        )
        draft_rule = SplitRule(
            user_id=user_id,
            name="Draft savings",
            destination_type="wallet",
            wallet_id=draft_wallet.id,
            allocation_method="fixed_amount",
            amount_minor=10_000,
            priority=2,
            status="draft",
        )
        db.add_all([previous_payin, payin, active_rule, draft_rule])
        db.flush()
        post_salary_payin(db, previous_payin)
        post_salary_payin(db, payin)
        db.commit()
        payin_id = payin.id
        active_rule_id = active_rule.id

    response = await client.get(
        f"/api/v1/salary-account/payins/{payin_id}/split-preview",
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["salary_payin_id"] == str(payin_id)
    assert response.json()["currency"] == "NGN"
    assert response.json()["total_planned_amount_minor"] == 125_000
    assert response.json()["remaining_amount_minor"] == 25_000
    assert response.json()["allocations"][0]["available_before_minor"] == 150_000
    assert [item["rule_id"] for item in response.json()["allocations"]] == [
        str(active_rule_id)
    ]

    other_headers, _ = create_auth_headers(
        session_factory,
        "other-preview@example.com",
        "other-preview-session",
    )
    unauthorized = await client.get(
        f"/api/v1/salary-account/payins/{payin_id}/split-preview",
        headers=other_headers,
    )
    assert unauthorized.status_code == 404

    with session_factory() as db:
        assert db.scalar(select(SalaryPayin).where(SalaryPayin.id == payin_id)) is not None
        stored_rule = db.scalar(select(SplitRule).where(SplitRule.id == active_rule_id))
        assert stored_rule is not None
        assert stored_rule.status == "active"


@pytest.mark.anyio
async def test_manual_split_run_uses_available_balance_and_is_idempotent(
    client: AsyncClient,
    session_factory: sessionmaker[Session],
) -> None:
    headers, user_id = create_auth_headers(
        session_factory,
        "manual-run@example.com",
        "manual-run-session",
    )
    with session_factory() as db:
        account = SalaryAccount(
            user_id=user_id,
            provider_customer_code="CUS_manual_run",
            account_number="0123456789",
            account_name="Ari User",
            bank_name="Example Bank",
        )
        wallet = Wallet(user_id=user_id, name="Rent", category="Housing")
        db.add_all(
            [
                account,
                wallet,
                KycVerification(
                    user_id=user_id,
                    document_type="bvn",
                    status=VerificationStatus.APPROVED.value,
                    provider_reference="kyc-manual-run-approved",
                ),
            ]
        )
        db.flush()
        payin = SalaryPayin(
            salary_account_id=account.id,
            provider_reference="manual-run-payin",
            amount_minor=10_000,
            received_at=datetime.now(UTC),
        )
        db.add_all(
            [
                payin,
                SplitRule(
                    user_id=user_id,
                    name="Rent",
                    destination_type="wallet",
                    wallet_id=wallet.id,
                    allocation_method="fixed_amount",
                    amount_minor=4_000,
                    priority=1,
                    status="active",
                ),
            ]
        )
        db.flush()
        post_salary_payin(db, payin)
        db.commit()
        salary_account_id = account.id

    missing_key = await client.post(
        "/api/v1/salary-account/split-executions/run-now",
        headers=headers,
    )
    assert missing_key.status_code == 422

    first = await client.post(
        "/api/v1/salary-account/split-executions/run-now",
        headers={**headers, "Idempotency-Key": "manual-run-1"},
    )
    duplicate = await client.post(
        "/api/v1/salary-account/split-executions/run-now",
        headers={**headers, "Idempotency-Key": "manual-run-1"},
    )

    assert first.status_code == 200
    assert duplicate.status_code == 200
    assert duplicate.json()["id"] == first.json()["id"]
    assert first.json()["salary_payin_id"] is None
    assert first.json()["trigger_type"] == "manual"
    assert first.json()["salary_amount_minor"] == 10_000
    assert first.json()["total_wallet_allocated_minor"] == 4_000

    details = await client.get(
        f"/api/v1/split-executions/{first.json()['id']}",
        headers=headers,
    )
    assert details.status_code == 200
    assert details.json()["id"] == first.json()["id"]

    second_run = await client.post(
        "/api/v1/salary-account/split-executions/run-now",
        headers={**headers, "Idempotency-Key": "manual-run-2"},
    )
    assert second_run.status_code == 200
    assert second_run.json()["id"] != first.json()["id"]
    assert second_run.json()["salary_amount_minor"] == 6_000
    assert second_run.json()["total_wallet_allocated_minor"] == 4_000

    with session_factory() as db:
        rule = db.scalar(select(SplitRule).where(SplitRule.user_id == user_id))
        assert rule is not None
        rule.status = "paused"
        db.commit()

    no_active_rules = await client.post(
        "/api/v1/salary-account/split-executions/run-now",
        headers={**headers, "Idempotency-Key": "manual-run-no-rules"},
    )
    assert no_active_rules.status_code == 409

    with session_factory() as db:
        rule = db.scalar(select(SplitRule).where(SplitRule.user_id == user_id))
        assert rule is not None
        rule.status = "active"
        rule.amount_minor = 2_000
        db.commit()

    final_balance_run = await client.post(
        "/api/v1/salary-account/split-executions/run-now",
        headers={**headers, "Idempotency-Key": "manual-run-3"},
    )
    no_balance = await client.post(
        "/api/v1/salary-account/split-executions/run-now",
        headers={**headers, "Idempotency-Key": "manual-run-4"},
    )
    assert final_balance_run.status_code == 200
    assert no_balance.status_code == 409

    with session_factory() as db:
        account = db.get(SalaryAccount, salary_account_id)
        assert account is not None
        salary_ledger = db.scalar(
            select(LedgerAccount).where(
                LedgerAccount.salary_account_id == salary_account_id
            )
        )
        assert salary_ledger is not None
        assert ledger_account_balance(db, salary_ledger) == 0
        assert len(list(db.scalars(select(SplitExecution)))) == 3
