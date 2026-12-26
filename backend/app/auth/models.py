"""Auth tables: the single local owner account and its server-side sessions.

Only hashes are stored: the Argon2id password hash, and SHA-256 digests of the session and
CSRF tokens (a database dump never yields a usable cookie).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, String, Text, true
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import PRIVATE, TIMESTAMPTZ, Base, CreatedAtMixin, UUIDPrimaryKeyMixin


class OwnerAccount(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """The one local owner. ``singleton`` (always true, unique) makes a second row impossible."""

    __tablename__ = "owner_account"
    __table_args__ = (
        CheckConstraint("singleton", name="singleton_true"),
        CheckConstraint("username ~ '^[A-Za-z0-9._-]{1,64}$'", name="username_format"),
        {"schema": PRIVATE},
    )

    singleton: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=true(), unique=True
    )
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    # The owner's workspace; every private query is scoped to it server-side.
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{PRIVATE}.workspace.id", ondelete="RESTRICT"), nullable=False
    )
    password_changed_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class AuthSession(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A short-lived login session (idle + absolute expiry). Deleted on logout."""

    __tablename__ = "auth_session"
    __table_args__ = (
        CheckConstraint("token_hash ~ '^[0-9a-f]{64}$'", name="token_hash_hex"),
        CheckConstraint("csrf_token_hash ~ '^[0-9a-f]{64}$'", name="csrf_token_hash_hex"),
        CheckConstraint("idle_expires_at <= absolute_expires_at", name="idle_before_absolute"),
        Index("ix_auth_session_absolute_expires_at", "absolute_expires_at"),
        {"schema": PRIVATE},
    )

    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    csrf_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{PRIVATE}.owner_account.id", ondelete="RESTRICT"), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    idle_expires_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    absolute_expires_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
