import logging
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit_api.audit.service import record_audit_event
from paysplit_api.auth.dependencies import (
    get_current_session,
    get_current_user,
)
from paysplit_api.auth.models import ActionToken, AuthSession, User
from paysplit_api.auth.rate_limit import enforce_rate_limit
from paysplit_api.auth.schemas import (
    LoginRequest,
    MessageResponse,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
    RegisterRequest,
    ResendVerificationRequest,
    SessionResponse,
    UserResponse,
    VerifyEmailRequest,
)
from paysplit_api.auth.security import (
    DUMMY_PASSWORD_HASH,
    create_token,
    hash_password,
    hash_token,
    verify_password,
)
from paysplit_api.config import get_settings
from paysplit_api.database import get_db
from paysplit_api.email_delivery import (
    EmailDeliveryError,
    EmailSender,
    get_email_sender,
)
from paysplit_api.notifications.service import enqueue_notification

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["authentication"])

EMAIL_VERIFICATION = "email_verification"
PASSWORD_RESET = "password_reset"
EMAIL_VERIFICATION_TTL = timedelta(hours=24)
PASSWORD_RESET_TTL = timedelta(hours=1)
SESSION_TTL = timedelta(days=7)
REGISTRATION_LIMIT = 5
LOGIN_LIMIT = 10
RESEND_LIMIT = 3
PASSWORD_RESET_LIMIT = 5
RATE_LIMIT_WINDOW = timedelta(minutes=15)
EMAIL_RATE_LIMIT_WINDOW = timedelta(hours=1)
GENERIC_RESET_MESSAGE = "If an account exists for that email, reset instructions will be sent."
GENERIC_VERIFICATION_MESSAGE = (
    "If the account exists and needs verification, a verification email will be sent."
)


def _normalized_email(email: str) -> str:
    return email.strip().casefold()


def _user_response(user: User) -> UserResponse:
    return UserResponse(
        id=user.id,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        email_verified=user.email_verified_at is not None,
    )


def _create_action_token(
    db: Session,
    user: User,
    purpose: str,
    lifetime: timedelta,
) -> str:
    now = datetime.now(UTC)
    db.execute(
        update(ActionToken)
        .where(
            ActionToken.user_id == user.id,
            ActionToken.purpose == purpose,
            ActionToken.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    token = create_token()
    db.add(
        ActionToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=hash_token(token),
            expires_at=now + lifetime,
        )
    )
    return token


def _consume_action_token(
    db: Session,
    token: str,
    purpose: str,
    now: datetime,
) -> UUID | None:
    return db.execute(
        update(ActionToken)
        .where(
            ActionToken.token_hash == hash_token(token),
            ActionToken.purpose == purpose,
            ActionToken.consumed_at.is_(None),
            ActionToken.expires_at > now,
        )
        .values(consumed_at=now)
        .returning(ActionToken.user_id)
    ).scalar_one_or_none()


def _verification_url(token: str) -> str:
    api_base_url = get_settings().public_api_base_url
    return (
        f"{api_base_url}/api/v1/auth/verify-email"
        f"?token={quote(token, safe='')}"
    )


def _send_action_email(
    sender: EmailSender,
    recipient: str,
    token: str,
    purpose: str,
    action_url: str | None = None,
) -> None:
    settings = get_settings()
    if purpose == EMAIL_VERIFICATION:
        subject = "Verify your PaySplit email"
        path = "/verify-email"
        instruction = "Use this link to verify your email address."
        expiry = "This link expires in 24 hours."
    else:
        subject = "Reset your PaySplit password"
        path = "/reset-password"
        instruction = "Use this link to reset your password."
        expiry = "This link expires in 1 hour."

    link = action_url or f"{settings.frontend_base_url.rstrip('/')}{path}?token={token}"
    if purpose == EMAIL_VERIFICATION:
        body = (
            f"Use this token to verify your email address:\n\n{token}\n\n"
            f"Or click this link:\n{link}\n\n{expiry} If you did not request it, "
            "you can ignore this email."
        )
        html_body = (
            "<p>Use this token to verify your email address:</p>"
            f"<p><code>{escape(token)}</code></p>"
            f'<p><a href="{escape(link, quote=True)}" '
            'style="display:inline-block;padding:12px 20px;background:#14532d;'
            'color:#ffffff;text-decoration:none;border-radius:4px;">Verify email</a></p>'
            f"<p>{escape(expiry)} If you did not request it, you can ignore this email.</p>"
        )
    else:
        body = (
            f"{instruction}\n\n{link}\n\n{expiry} If you did not request it, "
            "you can ignore this email."
        )
        html_body = (
            f'<p>{escape(instruction)}</p><p><a href="{escape(link, quote=True)}">'
            f"{escape(link)}</a></p><p>{escape(expiry)} If you did not request it, "
            "you can ignore this email.</p>"
        )
    sender.send(
        recipient,
        subject,
        body,
        headers=(
            {"X-PM-Message-Stream": "paysplit_verification_email"}
            if purpose == EMAIL_VERIFICATION
            else None
        ),
        html_body=html_body,
    )


def _send_or_raise(
    sender: EmailSender,
    recipient: str,
    token: str,
    purpose: str,
    action_url: str | None = None,
) -> None:
    try:
        _send_action_email(sender, recipient, token, purpose, action_url)
    except EmailDeliveryError as exc:
        logger.error("Authentication email could not be delivered")
        detail = (
            "Verification email could not be sent; request another after service recovers"
            if purpose == EMAIL_VERIFICATION
            else "Password reset email could not be sent; try again later"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        ) from exc


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=MessageResponse,
)
def register(
    payload: RegisterRequest,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    sender: Annotated[EmailSender, Depends(get_email_sender)],
) -> MessageResponse:
    enforce_rate_limit(db, request, "register", REGISTRATION_LIMIT, EMAIL_RATE_LIMIT_WINDOW)
    user = User(
        first_name=payload.first_name,
        last_name=payload.last_name,
        email=_normalized_email(str(payload.email)),
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists",
        ) from exc

    token = _create_action_token(db, user, EMAIL_VERIFICATION, EMAIL_VERIFICATION_TTL)
    db.commit()
    _send_or_raise(sender, user.email, token, EMAIL_VERIFICATION, _verification_url(token))
    return MessageResponse(message="Account created. Check your email to verify it.")


@router.post("/verify-email", response_model=MessageResponse)
def verify_email(
    payload: VerifyEmailRequest,
    db: Annotated[Session, Depends(get_db)],
) -> MessageResponse:
    return _verify_email_token(db, payload.token)


@router.get("/verify-email", response_model=MessageResponse)
def verify_email_from_link(
    token: Annotated[str, Query(min_length=20, max_length=256)],
    db: Annotated[Session, Depends(get_db)],
) -> MessageResponse:
    return _verify_email_token(db, token)


def _verify_email_token(db: Session, token: str) -> MessageResponse:
    now = datetime.now(UTC)
    user_id = _consume_action_token(db, token, EMAIL_VERIFICATION, now)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification link is invalid or expired",
        )

    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid token")
    user.email_verified_at = user.email_verified_at or now
    db.commit()
    return MessageResponse(message="Email verified.")


@router.post("/resend-verification", response_model=MessageResponse)
def resend_verification(
    payload: ResendVerificationRequest,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    sender: Annotated[EmailSender, Depends(get_email_sender)],
) -> MessageResponse:
    enforce_rate_limit(db, request, "resend_verification", RESEND_LIMIT, EMAIL_RATE_LIMIT_WINDOW)
    user = db.scalar(select(User).where(User.email == _normalized_email(str(payload.email))))
    if user is None or user.email_verified_at is not None:
        return MessageResponse(message=GENERIC_VERIFICATION_MESSAGE)

    token = _create_action_token(db, user, EMAIL_VERIFICATION, EMAIL_VERIFICATION_TTL)
    db.commit()
    _send_or_raise(sender, user.email, token, EMAIL_VERIFICATION, _verification_url(token))
    return MessageResponse(message=GENERIC_VERIFICATION_MESSAGE)


@router.post("/login", response_model=SessionResponse)
def login(
    payload: LoginRequest,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> SessionResponse:
    enforce_rate_limit(db, request, "login", LOGIN_LIMIT, RATE_LIMIT_WINDOW)
    user = db.scalar(select(User).where(User.email == _normalized_email(str(payload.email))))
    if user is None or not verify_password(
        payload.password,
        user.password_hash if user is not None else DUMMY_PASSWORD_HASH,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if user.email_verified_at is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verify your email before signing in",
        )

    access_token = create_token()
    expires_at = datetime.now(UTC) + SESSION_TTL
    auth_session = AuthSession(
        user_id=user.id,
        token_hash=hash_token(access_token),
        expires_at=expires_at,
    )
    db.add(auth_session)
    db.flush()
    record_audit_event(
        db,
        user_id=user.id,
        actor_type="user",
        actor_user_id=user.id,
        action="login_succeeded",
        entity_type="auth_session",
        entity_id=auth_session.id,
    )
    enqueue_notification(
        db,
        user_id=user.id,
        event_type="login_alert",
        event_key=f"login:{auth_session.id}",
        title="New PaySplit sign-in",
        message=(
            "A new sign-in to your PaySplit account was recorded. "
            "If this was not you, reset your password."
        ),
        mandatory=True,
    )
    db.commit()
    return SessionResponse(
        access_token=access_token,
        expires_at=expires_at,
        user=_user_response(user),
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    auth_session: Annotated[AuthSession, Depends(get_current_session)],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    auth_session.revoked_at = datetime.now(UTC)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=UserResponse)
def current_user(
    user: Annotated[User, Depends(get_current_user)],
) -> UserResponse:
    return _user_response(user)


@router.post("/password-reset/request", response_model=MessageResponse)
def request_password_reset(
    payload: PasswordResetRequest,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    sender: Annotated[EmailSender, Depends(get_email_sender)],
) -> MessageResponse:
    enforce_rate_limit(
        db,
        request,
        "password_reset",
        PASSWORD_RESET_LIMIT,
        EMAIL_RATE_LIMIT_WINDOW,
    )
    user = db.scalar(select(User).where(User.email == _normalized_email(str(payload.email))))
    if user is not None:
        token = _create_action_token(db, user, PASSWORD_RESET, PASSWORD_RESET_TTL)
        db.commit()
        _send_or_raise(sender, user.email, token, PASSWORD_RESET)
    return MessageResponse(message=GENERIC_RESET_MESSAGE)


@router.post("/password-reset/confirm", response_model=MessageResponse)
def confirm_password_reset(
    payload: PasswordResetConfirmRequest,
    db: Annotated[Session, Depends(get_db)],
) -> MessageResponse:
    now = datetime.now(UTC)
    user_id = _consume_action_token(db, payload.token, PASSWORD_RESET, now)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password reset link is invalid or expired",
        )

    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid token")
    user.password_hash = hash_password(payload.password)
    db.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    db.commit()
    return MessageResponse(message="Password reset. Sign in with your new password.")
