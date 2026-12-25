"""Core tables: ISO currency reference, workspace and audit trail."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, SmallInteger, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import (
    CURRENCY,
    MARKET,
    PRIVATE,
    TIMESTAMPTZ,
    Base,
    CreatedAtMixin,
    UUIDPrimaryKeyMixin,
)

DEFAULT_BOOK_CURRENCY = "USD"
HOME_CURRENCIES: tuple[str, ...] = ("USD", "CRC")


class Currency(Base):
    """ISO 4217 currency reference (seeded with USD and CRC by the initial migration)."""

    __tablename__ = "currency"
    __table_args__ = (
        CheckConstraint("code ~ '^[A-Z]{3}$'", name="code_iso"),
        CheckConstraint("minor_units BETWEEN 0 AND 4", name="minor_units_range"),
        {"schema": MARKET},
    )

    code: Mapped[str] = mapped_column(CURRENCY, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    minor_units: Mapped[int] = mapped_column(SmallInteger, nullable=False)


class Workspace(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Owner scope for every private record.

    ``book_currency`` is the fixed bookkeeping currency of the ledger (immutable once created;
    enforced by trigger). ``home_currency`` is the default reporting currency (USD or CRC).
    """

    __tablename__ = "workspace"
    __table_args__ = (
        CheckConstraint("home_currency IN ('USD', 'CRC')", name="home_currency_supported"),
        CheckConstraint("length(btrim(name)) > 0", name="name_not_blank"),
        {"schema": PRIVATE},
    )

    name: Mapped[str] = mapped_column(Text, nullable=False)
    home_currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(f"{MARKET}.currency.code", ondelete="RESTRICT"), nullable=False
    )
    book_currency: Mapped[str] = mapped_column(
        CURRENCY,
        ForeignKey(f"{MARKET}.currency.code", ondelete="RESTRICT"),
        nullable=False,
        server_default=DEFAULT_BOOK_CURRENCY,
    )
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default="UTC")


class AuditEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only audit trail. Never store raw descriptions, amounts or PII here."""

    __tablename__ = "audit_event"
    __table_args__ = ({"schema": PRIVATE},)

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{PRIVATE}.workspace.id", ondelete="RESTRICT"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now()
    )
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
