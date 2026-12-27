"""Owner setup, login and session lifecycle (callers own the transaction)."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, exists, select
from sqlalchemy.orm import Session

from app.auth.models import AuthSession, OwnerAccount
from app.auth.passwords import hash_password, needs_rehash, verify_password
from app.core.config import Settings
from app.core.errors import AppError
from app.core.models import AuditEvent
from app.core.workspaces import create_workspace

# Avoid a write per request: the sliding idle expiry is refreshed at most this often.
TOUCH_INTERVAL = timedelta(seconds=60)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class IssuedSession:
    """Plaintext tokens exist only here, to be set as cookies; the DB keeps their hashes."""

    session: AuthSession
    token: str
    csrf_token: str


class OwnerExistsError(AppError):
    def __init__(self) -> None:
        super().__init__("owner_exists", "The owner account is already set up.", status_code=409)


def owner_exists(session: Session) -> bool:
    return bool(session.scalar(select(exists().where(OwnerAccount.singleton.is_(True)))))


def setup_owner(
    session: Session,
    *,
    username: str,
    password: str,
    workspace_name: str,
    home_currency: str,
    timezone: str = "UTC",
) -> OwnerAccount:
    """Create the owner and their workspace (first run only; flushes, caller commits).

    Raises :class:`OwnerExistsError` if an owner already exists. A concurrent second setup
    fails at the ``uq_owner_account_singleton`` constraint instead.
    """
    if owner_exists(session):
        raise OwnerExistsError
    workspace = create_workspace(
        session,
        name=workspace_name,
        home_currency=home_currency,
        timezone=timezone,
        actor="owner",
    )
    owner = OwnerAccount(
        username=username,
        password_hash=hash_password(password),
        workspace_id=workspace.id,
        password_changed_at=utcnow(),
    )
    session.add(owner)
    session.flush()
    _audit(session, owner, "auth.owner_created")
    return owner


def authenticate(session: Session, *, username: str, password: str) -> OwnerAccount | None:
    """Return the owner if the credentials match; transparently upgrades stale hashes."""
    owner = session.scalar(select(OwnerAccount).where(OwnerAccount.username == username))
    if not verify_password(owner.password_hash if owner else None, password) or owner is None:
        return None
    if needs_rehash(owner.password_hash):
        owner.password_hash = hash_password(password)
    return owner


def issue_session(session: Session, owner: OwnerAccount, settings: Settings) -> IssuedSession:
    now = utcnow()
    absolute = now + timedelta(hours=settings.session_absolute_hours)
    token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    row = AuthSession(
        token_hash=hash_token(token),
        csrf_token_hash=hash_token(csrf_token),
        owner_id=owner.id,
        last_seen_at=now,
        idle_expires_at=min(now + timedelta(minutes=settings.session_idle_minutes), absolute),
        absolute_expires_at=absolute,
    )
    session.add(row)
    # Housekeeping: drop expired sessions whenever a new one is issued.
    session.execute(delete(AuthSession).where(AuthSession.idle_expires_at <= now))
    session.flush()
    _audit(session, owner, "auth.login")
    return IssuedSession(session=row, token=token, csrf_token=csrf_token)


def resolve_session(
    session: Session, token: str, settings: Settings
) -> tuple[AuthSession, OwnerAccount] | None:
    """Look up a live session by its token, sliding the idle expiry. Expired ones are deleted."""
    row = session.scalar(select(AuthSession).where(AuthSession.token_hash == hash_token(token)))
    if row is None:
        return None
    now = utcnow()
    if now >= row.idle_expires_at or now >= row.absolute_expires_at:
        session.delete(row)
        return None
    if now - row.last_seen_at >= TOUCH_INTERVAL:
        row.last_seen_at = now
        row.idle_expires_at = min(
            now + timedelta(minutes=settings.session_idle_minutes), row.absolute_expires_at
        )
    owner = session.get(OwnerAccount, row.owner_id)
    if owner is None:  # pragma: no cover - FK makes this impossible
        return None
    return row, owner


def revoke_session(session: Session, session_id: uuid.UUID, owner: OwnerAccount) -> None:
    session.execute(delete(AuthSession).where(AuthSession.id == session_id))
    _audit(session, owner, "auth.logout")


def _audit(session: Session, owner: OwnerAccount, action: str) -> None:
    session.add(
        AuditEvent(
            workspace_id=owner.workspace_id,
            action=action,
            entity_type="owner_account",
            entity_id=owner.id,
            actor="owner",
        )
    )
    session.flush()
