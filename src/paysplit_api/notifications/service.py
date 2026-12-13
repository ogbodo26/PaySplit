from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from paysplit_api.auth.models import utc_now
from paysplit_api.notifications.models import (
    Notification,
    NotificationEventType,
    NotificationPreference,
)


def enqueue_notification(
    db: Session,
    *,
    user_id: UUID,
    event_type: NotificationEventType,
    event_key: str,
    title: str,
    message: str,
    mandatory: bool,
) -> Notification:
    if len(event_key) > 160 or len(title) > 160 or len(message) > 500:
        raise ValueError("Notification content exceeds its storage limits")

    existing = db.scalar(
        select(Notification).where(
            Notification.user_id == user_id,
            Notification.event_key == event_key,
        )
    )
    if existing is not None:
        return existing

    in_app_enabled = True
    email_enabled = True
    if not mandatory:
        preferences = db.get(NotificationPreference, user_id)
        if preferences is not None:
            in_app_enabled = preferences.optional_in_app_enabled
            email_enabled = preferences.optional_email_enabled

    values = {
        "id": uuid4(),
        "user_id": user_id,
        "event_type": event_type,
        "event_key": event_key,
        "title": title,
        "message": message,
        "is_mandatory": mandatory,
        "deliver_in_app": in_app_enabled,
        "deliver_email": email_enabled,
        "next_email_attempt_at": utc_now(),
    }
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        statement = postgresql_insert(Notification).values(**values)
        db.execute(
            statement.on_conflict_do_nothing(
                index_elements=[Notification.user_id, Notification.event_key],
            )
        )
    elif dialect == "sqlite":
        statement = sqlite_insert(Notification).values(**values)
        db.execute(
            statement.on_conflict_do_nothing(
                index_elements=[Notification.user_id, Notification.event_key],
            )
        )
    else:
        db.add(Notification(**values))
    db.flush()
    notification = db.scalar(
        select(Notification).where(
            Notification.user_id == user_id,
            Notification.event_key == event_key,
        )
    )
    if notification is None:
        raise RuntimeError("Notification enqueue did not persist its event")
    return notification


def enqueue_split_execution_result(
    db: Session,
    *,
    user_id: UUID,
    execution_id: UUID,
    execution_status: str,
) -> Notification:
    messages = {
        "completed": "Your split execution completed successfully.",
        "partially_completed": "Your split execution completed partially.",
        "failed": "Your split execution could not be completed.",
    }
    message = messages.get(execution_status)
    if message is None:
        raise ValueError(f"Unsupported final split execution status: {execution_status}")
    return enqueue_notification(
        db,
        user_id=user_id,
        event_type="split_execution_result",
        event_key=f"split-execution:{execution_id}:result",
        title="Split execution update",
        message=message,
        mandatory=False,
    )


def enqueue_insufficient_funds_alert(
    db: Session,
    *,
    user_id: UUID,
    execution_id: UUID,
) -> Notification:
    return enqueue_notification(
        db,
        user_id=user_id,
        event_type="insufficient_funds",
        event_key=f"split-execution:{execution_id}:insufficient-funds",
        title="Split rule could not be funded",
        message="One or more split rules could not be funded; review the execution.",
        mandatory=True,
    )


def enqueue_transfer_retry_alert(
    db: Session,
    *,
    user_id: UUID,
    transfer_id: UUID,
) -> Notification:
    return enqueue_notification(
        db,
        user_id=user_id,
        event_type="beneficiary_transfer_retrying",
        event_key=f"beneficiary-transfer:{transfer_id}:retrying",
        title="Beneficiary transfer processing",
        message="A beneficiary transfer is still processing and will be retried.",
        mandatory=True,
    )


def enqueue_transfer_result(
    db: Session,
    *,
    user_id: UUID,
    transfer_id: UUID,
    status: str,
    reference: str,
    amount_minor: int,
    currency: str,
    receipt_transaction_id: UUID | None = None,
) -> Notification:
    if status == "succeeded":
        amount = Decimal(amount_minor) / Decimal(100)
        transaction_reference = (
            f" Receipt transaction: {receipt_transaction_id}."
            if receipt_transaction_id is not None
            else ""
        )
        return enqueue_notification(
            db,
            user_id=user_id,
            event_type="disbursement_receipt",
            event_key=f"beneficiary-transfer:{transfer_id}:succeeded",
            title="Beneficiary disbursement receipt",
            message=(
                f"Your beneficiary disbursement of {currency} {amount:.2f} succeeded. "
                f"Transfer reference: {reference}.{transaction_reference} "
                "Download the PDF receipt from Transaction History."
            ),
            mandatory=True,
        )
    if status in ("failed", "reversed"):
        message = (
            "A beneficiary transfer was reversed."
            if status == "reversed"
            else "A beneficiary transfer could not be completed."
        )
        return enqueue_notification(
            db,
            user_id=user_id,
            event_type="beneficiary_transfer_failed",
            event_key=f"beneficiary-transfer:{transfer_id}:{status}",
            title="Beneficiary transfer update",
            message=message,
            mandatory=True,
        )
    raise ValueError(f"Unsupported terminal beneficiary transfer status: {status}")
