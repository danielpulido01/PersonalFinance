"""FastAPI dependencies: origin check, session authentication + CSRF, workspace scoping.

* :func:`verify_origin` - unsafe methods (POST/PUT/PATCH/DELETE) must come from the API's own
  origin or ``settings.allowed_origins`` (``Origin``, falling back to ``Referer``).
* :func:`require_auth` - a live server-side session (``wi_session`` HTTP-only cookie). Unsafe
  methods additionally need ``X-CSRF-Token`` equal to the ``wi_csrf`` cookie *and* to the hash
  stored with the session (synchronizer token delivered as a double-submit cookie).
* :data:`CurrentWorkspace` - the authenticated owner's workspace, resolved server-side. Private
  queries must be scoped with :meth:`WorkspaceContext.scope`, never with a client-sent id.
"""

from __future__ import annotations

import hmac
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, TypeVar
from urllib.parse import urlsplit

from fastapi import Depends, Request
from sqlalchemy import Select

from app.auth.service import hash_token, resolve_session
from app.core.base import WorkspaceScopedMixin
from app.core.config import Settings
from app.core.db import DbSession
from app.core.errors import AppError
from app.core.models import Workspace

SESSION_COOKIE = "wi_session"
CSRF_COOKIE = "wi_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

S = TypeVar("S", bound=Select[Any])


def get_settings_from_app(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


AppSettings = Annotated[Settings, Depends(get_settings_from_app)]


def _unauthorized() -> AppError:
    return AppError("unauthorized", "Authentication is required.", status_code=401)


def _request_origin(request: Request) -> str | None:
    origin = request.headers.get("origin")
    if origin is not None:
        return None if origin == "null" else origin.rstrip("/")
    referer = request.headers.get("referer")
    if referer:
        parts = urlsplit(referer)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
    return None


def verify_origin(request: Request, settings: AppSettings) -> None:
    if request.method in SAFE_METHODS:
        return
    origin = _request_origin(request)
    own = f"{request.url.scheme}://{request.url.netloc}"
    if origin is None or (origin != own and origin not in settings.allowed_origins):
        raise AppError("origin_rejected", "The request origin is not allowed.", status_code=403)


@dataclass(frozen=True)
class AuthContext:
    owner_id: uuid.UUID
    username: str
    workspace_id: uuid.UUID
    session_id: uuid.UUID
    idle_expires_at: datetime
    absolute_expires_at: datetime


def require_auth(request: Request, db: DbSession, settings: AppSettings) -> AuthContext:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise _unauthorized()
    with db.begin():
        resolved = resolve_session(db, token, settings)
    if resolved is None:
        raise _unauthorized()
    row, owner = resolved
    if request.method not in SAFE_METHODS:
        header = request.headers.get(CSRF_HEADER, "")
        cookie = request.cookies.get(CSRF_COOKIE, "")
        if not (
            header
            and hmac.compare_digest(header, cookie)
            and hmac.compare_digest(hash_token(header), row.csrf_token_hash)
        ):
            raise AppError("csrf_failed", "The CSRF token is missing or invalid.", status_code=403)
    return AuthContext(
        owner_id=owner.id,
        username=owner.username,
        workspace_id=owner.workspace_id,
        session_id=row.id,
        idle_expires_at=row.idle_expires_at,
        absolute_expires_at=row.absolute_expires_at,
    )


CurrentAuth = Annotated[AuthContext, Depends(require_auth)]


@dataclass(frozen=True)
class WorkspaceContext:
    """The request's workspace. Use :meth:`scope` on every private query."""

    id: uuid.UUID
    name: str
    home_currency: str
    book_currency: str
    timezone: str

    def scope(self, stmt: S, model: type[WorkspaceScopedMixin]) -> S:
        """Restrict ``stmt`` to rows of ``model`` in this workspace."""
        return stmt.where(model.workspace_id == self.id)


def get_current_workspace(auth: CurrentAuth, db: DbSession) -> WorkspaceContext:
    with db.begin():
        workspace = db.get(Workspace, auth.workspace_id)
        if workspace is None:  # pragma: no cover - FK makes this impossible
            raise _unauthorized()
        return WorkspaceContext(
            id=workspace.id,
            name=workspace.name,
            home_currency=workspace.home_currency,
            book_currency=workspace.book_currency,
            timezone=workspace.timezone,
        )


CurrentWorkspace = Annotated[WorkspaceContext, Depends(get_current_workspace)]
