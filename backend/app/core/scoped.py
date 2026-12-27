"""Load one private row by id, always filtered by its workspace.

A row of another workspace is treated exactly like one that does not exist, so an answer never
reveals it. Use these for every lookup by an id that came from a request.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.base import WorkspaceScopedMixin
from app.core.errors import AppError


def find_scoped[M: WorkspaceScopedMixin](
    session: Session,
    model: type[M],
    row_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> M | None:
    """The row, or ``None`` when this workspace has no such row."""
    stmt = select(model).filter_by(id=row_id, workspace_id=workspace_id)
    if for_update:
        stmt = stmt.with_for_update()
    return session.scalars(stmt).one_or_none()


def get_scoped[M: WorkspaceScopedMixin](
    session: Session,
    model: type[M],
    row_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    code: str = "not_found",
    message: str,
    for_update: bool = False,
) -> M:
    """The row, or a 404 with the caller's ``code`` and ``message`` (they differ per route)."""
    row = find_scoped(session, model, row_id, workspace_id, for_update=for_update)
    if row is None:
        raise AppError(code, message, status_code=404)
    return row
