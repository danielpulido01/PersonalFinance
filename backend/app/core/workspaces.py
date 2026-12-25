"""Workspace creation helper."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.models import DEFAULT_BOOK_CURRENCY, HOME_CURRENCIES, AuditEvent, Workspace


def create_workspace(
    session: Session,
    *,
    name: str,
    home_currency: str = "USD",
    timezone: str = "UTC",
    book_currency: str = DEFAULT_BOOK_CURRENCY,
    actor: str = "system",
) -> Workspace:
    """Insert a workspace plus its ``workspace.created`` audit event (flushes; caller commits).

    ``book_currency`` is fixed for the workspace's lifetime (a DB trigger rejects changes).
    """
    if home_currency not in HOME_CURRENCIES:
        raise ValueError("unsupported_home_currency")
    if not name.strip():
        raise ValueError("blank_workspace_name")
    workspace = Workspace(
        name=name.strip(),
        home_currency=home_currency,
        book_currency=book_currency,
        timezone=timezone,
    )
    session.add(workspace)
    session.flush()
    session.add(
        AuditEvent(
            workspace_id=workspace.id,
            action="workspace.created",
            entity_type="workspace",
            entity_id=workspace.id,
            actor=actor,
        )
    )
    session.flush()
    return workspace
