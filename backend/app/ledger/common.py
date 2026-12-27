"""Audit events, reason codes and errors shared by the ledger write modules."""

from __future__ import annotations

import re
import uuid

from sqlalchemy.orm import Session

from app.core.models import AuditEvent
from app.ledger.domain import LedgerError

_REASON_CODE = re.compile(r"^[a-z0-9_]{1,64}$")


def _conflict(code: str, message: str) -> LedgerError:
    return LedgerError(code, message, status_code=409)


def _not_found(message: str = "The journal entry was not found.") -> LedgerError:
    return LedgerError("not_found", message, status_code=404)


def check_reason_code(reason_code: str) -> str:
    """Audit reason codes are short slugs (never free text, so never PII)."""
    if not _REASON_CODE.fullmatch(reason_code):
        raise LedgerError(
            "invalid_reason_code",
            "Reason code must be a short lowercase slug.",
            field="reason_code",
        )
    return reason_code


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
    """Append an audit event: ids and codes only, no descriptions, amounts or PII."""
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
