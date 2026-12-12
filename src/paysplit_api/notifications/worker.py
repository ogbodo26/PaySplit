import logging
import time
from datetime import timedelta
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from paysplit_api.auth.models import User, utc_now
from paysplit_api.database import SessionLocal
from paysplit_api.email_delivery import EmailDeliveryError, EmailSender, get_email_sender
from paysplit_api.notifications.models import Notification

logger = logging.getLogger(__name__)
IDLE_POLL_SECONDS = 2
EMAIL_LEASE_SECONDS = 120
MAX_RETRY_SECONDS = 3600


def process_next_notification(
    session_factory: sessionmaker[Session],
    sender: EmailSender,
) -> bool:
    notification_id = _claim_next_notification(session_factory)
    if notification_id is None:
        return False

    with session_factory() as db:
        notification = db.get(Notification, notification_id)
        if notification is None:
            raise RuntimeError("Claimed notification no longer exists")
        user = db.get(User, notification.user_id)
        if user is None:
            raise RuntimeError("Notification recipient no longer exists")
        recipient = user.email
        subject = notification.title
        body = notification.message
        db.commit()

    try:
        sender.send(recipient, subject, body)
    except EmailDeliveryError:
        logger.warning("Email delivery failed for notification %s", notification_id)
        _schedule_retry(session_factory, notification_id)
    else:
        _mark_email_sent(session_factory, notification_id)
    return True


def _claim_next_notification(
    session_factory: sessionmaker[Session],
) -> UUID | None:
    now = utc_now()
    with session_factory() as db:
        notification = db.scalar(
            select(Notification)
            .where(
                Notification.deliver_email.is_(True),
                Notification.email_sent_at.is_(None),
                Notification.next_email_attempt_at <= now,
                or_(
                    Notification.email_lease_expires_at.is_(None),
                    Notification.email_lease_expires_at <= now,
                ),
            )
            .order_by(Notification.next_email_attempt_at, Notification.created_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if notification is None:
            return None
        notification.email_lease_expires_at = now + timedelta(
            seconds=EMAIL_LEASE_SECONDS,
        )
        notification.email_attempt_count += 1
        notification.email_last_error = None
        notification_id = notification.id
        db.commit()
        return notification_id


def _schedule_retry(
    session_factory: sessionmaker[Session],
    notification_id: UUID,
) -> None:
    with session_factory() as db:
        notification = db.scalar(
            select(Notification)
            .where(Notification.id == notification_id)
            .with_for_update()
        )
        if notification is None or notification.email_sent_at is not None:
            return
        delay = min(
            30 * 2 ** min(notification.email_attempt_count - 1, 7),
            MAX_RETRY_SECONDS,
        )
        notification.next_email_attempt_at = utc_now() + timedelta(seconds=delay)
        notification.email_lease_expires_at = None
        notification.email_last_error = "email_delivery_failed"
        db.commit()


def _mark_email_sent(
    session_factory: sessionmaker[Session],
    notification_id: UUID,
) -> None:
    with session_factory() as db:
        notification = db.scalar(
            select(Notification)
            .where(Notification.id == notification_id)
            .with_for_update()
        )
        if notification is None:
            raise RuntimeError("Sent notification no longer exists")
        notification.email_sent_at = utc_now()
        notification.email_lease_expires_at = None
        notification.email_last_error = None
        db.commit()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    sender = get_email_sender()
    logger.info("Starting PaySplit notification worker")
    while True:
        if not process_next_notification(SessionLocal, sender):
            time.sleep(IDLE_POLL_SECONDS)


if __name__ == "__main__":
    main()
