"""Append events to the audit trail (``private.audit_event``)."""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.core.models import AuditEvent


def audit(
    session: Session,
    workspace_id: uuid.UUID,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None,
    *,
    actor: str,
    reason_code: str | None = None,
) -> None:
    """Append an audit event: ids and codes only, no descriptions, amounts or PII.

    Adds to the session only; the caller flushes or commits.
    """
    session.add(
        AuditEvent(
            workspace_id=workspace_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            actor=actor,
            reason_code=reason_code,
        )
    )
