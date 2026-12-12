import hashlib
import hmac
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, Request, status
from sqlalchemy import case
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from paysplit_api.auth.models import AuthRateLimit
from paysplit_api.config import get_settings


def enforce_rate_limit(
    db: Session,
    request: Request,
    action: str,
    max_attempts: int,
    window: timedelta,
) -> None:
    client_ip = request.client.host if request.client is not None else "unknown"
    secret = get_settings().rate_limit_secret.get_secret_value().encode()
    key_hash = hmac.new(secret, f"{action}:{client_ip}".encode(), hashlib.sha256).hexdigest()
    now = datetime.now(UTC)
    cutoff = now - window
    values = {
        "key_hash": key_hash,
        "window_started_at": now,
        "attempt_count": 1,
    }

    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        insert = postgresql_insert
    elif dialect == "sqlite":
        insert = sqlite_insert
    else:
        raise RuntimeError(f"Unsupported database for rate limiting: {dialect}")

    statement = insert(AuthRateLimit).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=[AuthRateLimit.key_hash],
        set_={
            "window_started_at": case(
                (AuthRateLimit.window_started_at <= cutoff, now),
                else_=AuthRateLimit.window_started_at,
            ),
            "attempt_count": case(
                (AuthRateLimit.window_started_at <= cutoff, 1),
                else_=AuthRateLimit.attempt_count + 1,
            ),
        },
    ).returning(AuthRateLimit.window_started_at, AuthRateLimit.attempt_count)

    window_started_at, attempt_count = db.execute(statement).one()
    db.commit()
    if attempt_count > max_attempts:
        if window_started_at.tzinfo is None:
            window_started_at = window_started_at.replace(tzinfo=UTC)
        retry_after = max(
            1,
            int((window_started_at + window - now).total_seconds()),
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many authentication attempts; try again later",
            headers={"Retry-After": str(retry_after)},
        )
