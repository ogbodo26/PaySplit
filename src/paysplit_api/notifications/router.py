from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User, utc_now
from paysplit_api.database import get_db
from paysplit_api.notifications.models import Notification, NotificationPreference

router = APIRouter(tags=["Notifications"])


class NotificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    event_type: str
    title: str
    message: str
    is_mandatory: bool
    created_at: datetime
    read_at: datetime | None


class NotificationListResponse(BaseModel):
    items: list[NotificationResponse]
    total: int


class NotificationPreferencesResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    optional_email_enabled: bool
    optional_in_app_enabled: bool


class NotificationPreferencesUpdateRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "optional_email_enabled": True,
                    "optional_in_app_enabled": True,
                }
            ]
        }
    )

    optional_email_enabled: bool
    optional_in_app_enabled: bool


@router.get("/notifications", response_model=NotificationListResponse)
def list_notifications(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    unread_only: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> NotificationListResponse:
    statement = select(Notification).where(
        Notification.user_id == user.id,
        Notification.deliver_in_app.is_(True),
    )
    count_statement = select(func.count()).select_from(Notification).where(
        Notification.user_id == user.id,
        Notification.deliver_in_app.is_(True),
    )
    if unread_only:
        statement = statement.where(Notification.read_at.is_(None))
        count_statement = count_statement.where(Notification.read_at.is_(None))
    notifications = db.scalars(
        statement.order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return NotificationListResponse(
        items=[NotificationResponse.model_validate(item) for item in notifications],
        total=db.scalar(count_statement) or 0,
    )


@router.post(
    "/notifications/{notification_id}/read",
    response_model=NotificationResponse,
)
def mark_notification_read(
    notification_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> NotificationResponse:
    notification = db.scalar(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == user.id,
            Notification.deliver_in_app.is_(True),
        )
    )
    if notification is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Notification not found",
        )
    if notification.read_at is None:
        notification.read_at = utc_now()
        db.commit()
        db.refresh(notification)
    return NotificationResponse.model_validate(notification)


@router.get(
    "/notification-preferences",
    response_model=NotificationPreferencesResponse,
)
def get_notification_preferences(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> NotificationPreferencesResponse:
    preferences = db.get(NotificationPreference, user.id)
    if preferences is None:
        return NotificationPreferencesResponse(
            optional_email_enabled=True,
            optional_in_app_enabled=True,
        )
    return NotificationPreferencesResponse.model_validate(preferences)


@router.put(
    "/notification-preferences",
    response_model=NotificationPreferencesResponse,
)
def update_notification_preferences(
    payload: NotificationPreferencesUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> NotificationPreferencesResponse:
    preferences = db.get(NotificationPreference, user.id)
    if preferences is None:
        preferences = NotificationPreference(
            user_id=user.id,
            optional_email_enabled=payload.optional_email_enabled,
            optional_in_app_enabled=payload.optional_in_app_enabled,
        )
        db.add(preferences)
    else:
        preferences.optional_email_enabled = payload.optional_email_enabled
        preferences.optional_in_app_enabled = payload.optional_in_app_enabled

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        preferences = db.get(NotificationPreference, user.id)
        if preferences is None:
            raise
        preferences.optional_email_enabled = payload.optional_email_enabled
        preferences.optional_in_app_enabled = payload.optional_in_app_enabled
        db.commit()
    db.refresh(preferences)
    return NotificationPreferencesResponse.model_validate(preferences)
