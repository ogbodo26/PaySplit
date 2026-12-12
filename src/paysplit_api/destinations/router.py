from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User, utc_now
from paysplit_api.database import get_db
from paysplit_api.destinations.models import Beneficiary, Wallet
from paysplit_api.destinations.schemas import (
    BeneficiaryCreateRequest,
    BeneficiaryResponse,
    BeneficiaryUpdateRequest,
    WalletBalanceResponse,
    WalletCreateRequest,
    WalletResponse,
    WalletUpdateRequest,
)
from paysplit_api.ledger.models import LedgerAccount
from paysplit_api.ledger.service import ledger_account_balance

router = APIRouter()
wallet_router = APIRouter(prefix="/wallets", tags=["Wallets"])
beneficiary_router = APIRouter(prefix="/beneficiaries", tags=["Beneficiaries"])


def _wallet_response(wallet: Wallet) -> WalletResponse:
    return WalletResponse(
        id=wallet.id,
        name=wallet.name,
        category=wallet.category,
        target_amount_minor=wallet.target_amount_minor,
        currency=wallet.currency,
        created_at=wallet.created_at,
        updated_at=wallet.updated_at,
    )


def _beneficiary_response(beneficiary: Beneficiary) -> BeneficiaryResponse:
    return BeneficiaryResponse(
        id=beneficiary.id,
        name=beneficiary.name,
        category=beneficiary.category,
        bank_name=beneficiary.bank_name,
        bank_code=beneficiary.bank_code,
        masked_account_number=f"******{beneficiary.account_number[-4:]}",
        created_at=beneficiary.created_at,
        updated_at=beneficiary.updated_at,
    )


def _get_wallet(db: Session, user_id: UUID, wallet_id: UUID) -> Wallet:
    wallet = db.scalar(
        select(Wallet).where(
            Wallet.id == wallet_id,
            Wallet.user_id == user_id,
            Wallet.archived_at.is_(None),
        )
    )
    if wallet is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wallet not found")
    return wallet


def _get_beneficiary(db: Session, user_id: UUID, beneficiary_id: UUID) -> Beneficiary:
    beneficiary = db.scalar(
        select(Beneficiary).where(
            Beneficiary.id == beneficiary_id,
            Beneficiary.user_id == user_id,
            Beneficiary.archived_at.is_(None),
        )
    )
    if beneficiary is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Beneficiary not found",
        )
    return beneficiary


@wallet_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=WalletResponse,
)
def create_wallet(
    payload: WalletCreateRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> WalletResponse:
    wallet = Wallet(
        user_id=user.id,
        name=payload.name,
        category=payload.category,
        target_amount_minor=payload.target_amount_minor,
    )
    db.add(wallet)
    db.commit()
    return _wallet_response(wallet)


@wallet_router.get("", response_model=list[WalletResponse])
def list_wallets(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[WalletResponse]:
    wallets = db.scalars(
        select(Wallet)
        .where(Wallet.user_id == user.id, Wallet.archived_at.is_(None))
        .order_by(Wallet.created_at.desc(), Wallet.id.desc())
    )
    return [_wallet_response(wallet) for wallet in wallets]


@wallet_router.get("/{wallet_id}", response_model=WalletResponse)
def get_wallet(
    wallet_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> WalletResponse:
    return _wallet_response(_get_wallet(db, user.id, wallet_id))


@wallet_router.get("/{wallet_id}/balance", response_model=WalletBalanceResponse)
def get_wallet_balance(
    wallet_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> WalletBalanceResponse:
    wallet = _get_wallet(db, user.id, wallet_id)
    ledger_account = db.scalar(
        select(LedgerAccount).where(LedgerAccount.wallet_id == wallet.id)
    )
    if ledger_account is None:
        balance_minor = 0
    else:
        if (
            ledger_account.account_type != "liability"
            or ledger_account.user_id != wallet.user_id
            or ledger_account.currency != wallet.currency
        ):
            raise RuntimeError("Wallet ledger account has an invalid configuration")
        balance_minor = ledger_account_balance(db, ledger_account)
    return WalletBalanceResponse(
        wallet_id=wallet.id,
        currency=wallet.currency,
        balance_minor=balance_minor,
    )


@wallet_router.patch("/{wallet_id}", response_model=WalletResponse)
def update_wallet(
    wallet_id: UUID,
    payload: WalletUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> WalletResponse:
    wallet = _get_wallet(db, user.id, wallet_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(wallet, field, value)
    db.commit()
    return _wallet_response(wallet)


@wallet_router.delete("/{wallet_id}", status_code=status.HTTP_204_NO_CONTENT)
def archive_wallet(
    wallet_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    wallet = _get_wallet(db, user.id, wallet_id)
    wallet.archived_at = utc_now()
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@beneficiary_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=BeneficiaryResponse,
)
def create_beneficiary(
    payload: BeneficiaryCreateRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> BeneficiaryResponse:
    beneficiary = Beneficiary(
        user_id=user.id,
        name=payload.name,
        category=payload.category,
        bank_name=payload.bank_name,
        bank_code=payload.bank_code,
        account_number=payload.account_number,
    )
    db.add(beneficiary)
    db.commit()
    return _beneficiary_response(beneficiary)


@beneficiary_router.get("", response_model=list[BeneficiaryResponse])
def list_beneficiaries(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[BeneficiaryResponse]:
    beneficiaries = db.scalars(
        select(Beneficiary)
        .where(Beneficiary.user_id == user.id, Beneficiary.archived_at.is_(None))
        .order_by(Beneficiary.created_at.desc(), Beneficiary.id.desc())
    )
    return [_beneficiary_response(beneficiary) for beneficiary in beneficiaries]


@beneficiary_router.get("/{beneficiary_id}", response_model=BeneficiaryResponse)
def get_beneficiary(
    beneficiary_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> BeneficiaryResponse:
    return _beneficiary_response(_get_beneficiary(db, user.id, beneficiary_id))


@beneficiary_router.patch("/{beneficiary_id}", response_model=BeneficiaryResponse)
def update_beneficiary(
    beneficiary_id: UUID,
    payload: BeneficiaryUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> BeneficiaryResponse:
    beneficiary = _get_beneficiary(db, user.id, beneficiary_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(beneficiary, field, value)
    db.commit()
    return _beneficiary_response(beneficiary)


@beneficiary_router.delete(
    "/{beneficiary_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def archive_beneficiary(
    beneficiary_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    beneficiary = _get_beneficiary(db, user.id, beneficiary_id)
    beneficiary.archived_at = utc_now()
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


router.include_router(wallet_router)
router.include_router(beneficiary_router)
