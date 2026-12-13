from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from paysplit_api.audit.models import AuditEvent


def record_audit_event(
    db: Session,
    *,
    user_id: UUID,
    actor_type: Literal["user", "system"],
    actor_user_id: UUID | None = None,
    action: str,
    entity_type: str,
    entity_id: UUID | None = None,
    details: dict[str, object] | None = None,
) -> None:
    if (actor_type == "user") != (actor_user_id is not None):
        raise ValueError("User audit events require an actor; system events must not have one")
    db.add(
        AuditEvent(
            user_id=user_id,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details=details or {},
        )
    )
