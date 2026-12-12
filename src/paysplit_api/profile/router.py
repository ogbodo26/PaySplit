from typing import Annotated

import phonenumbers
from fastapi import APIRouter, Depends, HTTPException, status
from phonenumbers import NumberParseException, PhoneNumberFormat
from sqlalchemy.orm import Session

from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User
from paysplit_api.database import get_db
from paysplit_api.profile.schemas import ProfileResponse, ProfileUpdateRequest

router = APIRouter(prefix="/profile", tags=["profile"])


def _profile_response(user: User) -> ProfileResponse:
    return ProfileResponse(
        id=user.id,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        country=user.country,
        phone_number=user.phone_number,
    )


def _normalize_nigerian_phone_number(value: str) -> str:
    try:
        parsed = phonenumbers.parse(value, "NG")
    except NumberParseException as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter a valid Nigerian phone number",
        ) from exc
    if not phonenumbers.is_valid_number(parsed) or parsed.country_code != 234:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Enter a valid Nigerian phone number",
        )
    return phonenumbers.format_number(parsed, PhoneNumberFormat.E164)


@router.get("", response_model=ProfileResponse)
def get_profile(
    user: Annotated[User, Depends(get_current_user)],
) -> ProfileResponse:
    return _profile_response(user)


@router.patch("", response_model=ProfileResponse)
def update_profile(
    payload: ProfileUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> ProfileResponse:
    changes = payload.model_dump(exclude_unset=True)
    if "phone_number" in changes:
        phone_number = changes["phone_number"]
        user.phone_number = (
            _normalize_nigerian_phone_number(phone_number) if phone_number is not None else None
        )
        user.country = "NG"
    if "first_name" in changes:
        user.first_name = changes["first_name"]
    if "last_name" in changes:
        user.last_name = changes["last_name"]
    db.commit()
    return _profile_response(user)
