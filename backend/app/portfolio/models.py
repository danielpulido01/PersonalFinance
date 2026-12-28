"""Portfolio tables: broker events, positions, lots and valuation runs, all workspace-scoped.

Unknown cost basis or value stays NULL with a quality reason - it is never fabricated or
replaced by zero. ``instrument`` / ``instrument_identifier`` are shared reference data in
:mod:`app.core.models`, because the ledger and market data need them too.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import (
    CURRENCY,
    MARKET,
    MONEY,
    PRICE,
    PRIVATE,
    QUANTITY,
    TIMESTAMPTZ,
    Base,
    UUIDPrimaryKeyMixin,
    WorkspaceScopedMixin,
    ws_fk,
)

_CURRENCY_FK = f"{MARKET}.currency.code"
_INSTRUMENT_FK = f"{PRIVATE}.instrument.id"


class BrokerEvent(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """Typed brokerage event (trade, dividend, fee, deposit...). Quantities signed by event."""

    __tablename__ = "broker_event"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        ws_fk("source_event_id", "source_event"),
        ws_fk("account_id", "account"),
        UniqueConstraint("workspace_id", "account_id", "kind", "external_trade_id"),
        CheckConstraint("execution_price IS NULL OR execution_price > 0", name="price_positive"),
        CheckConstraint("settle_date IS NULL OR settle_date >= trade_date", name="settle_order"),
        CheckConstraint("fee IS NULL OR fee_currency IS NOT NULL", name="fee_has_currency"),
        {"schema": PRIVATE},
    )

    source_event_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    instrument_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(_INSTRUMENT_FK, ondelete="RESTRICT")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    settle_date: Mapped[date | None] = mapped_column(Date)
    quantity: Mapped[Decimal | None] = mapped_column(QUANTITY)
    execution_price: Mapped[Decimal | None] = mapped_column(PRICE)
    trade_currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    proceeds: Mapped[Decimal | None] = mapped_column(MONEY)
    fee: Mapped[Decimal | None] = mapped_column(MONEY)
    fee_currency: Mapped[str | None] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT")
    )
    external_trade_id: Mapped[str | None] = mapped_column(Text)


class PositionSnapshot(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    __tablename__ = "position_snapshot"
    __table_args__ = (
        ws_fk("account_id", "account"),
        ws_fk("source_file_id", "source_file"),
        UniqueConstraint(
            "account_id",
            "instrument_id",
            "as_of_date",
            "source_file_id",
            name="uq_position_snapshot_account_instrument_date_file",
        ),
        CheckConstraint("reported_price IS NULL OR reported_price > 0", name="price_positive"),
        {"schema": PRIVATE},
    )

    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(_INSTRUMENT_FK, ondelete="RESTRICT"), nullable=False
    )
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QUANTITY, nullable=False)
    reported_price: Mapped[Decimal | None] = mapped_column(PRICE)
    currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    reported_market_value: Mapped[Decimal | None] = mapped_column(MONEY)
    source_file_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    quality: Mapped[str] = mapped_column(String(32), nullable=False, server_default="reported")


class CostLot(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """Open/closed tax lot. ``cost_*`` NULL plus ``basis_quality`` when basis is unknown."""

    __tablename__ = "cost_lot"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        ws_fk("account_id", "account"),
        ws_fk("opening_trade_id", "broker_event"),
        CheckConstraint("original_quantity > 0", name="original_quantity_positive"),
        CheckConstraint(
            "remaining_quantity >= 0 AND remaining_quantity <= original_quantity",
            name="remaining_quantity_range",
        ),
        CheckConstraint("cost_native IS NULL OR cost_native >= 0", name="cost_nonnegative"),
        {"schema": PRIVATE},
    )

    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(_INSTRUMENT_FK, ondelete="RESTRICT"), nullable=False
    )
    opening_trade_id: Mapped[uuid.UUID | None] = mapped_column()
    acquired_date: Mapped[date | None] = mapped_column(Date)
    original_quantity: Mapped[Decimal] = mapped_column(QUANTITY, nullable=False)
    remaining_quantity: Mapped[Decimal] = mapped_column(QUANTITY, nullable=False)
    cost_native: Mapped[Decimal | None] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    cost_book: Mapped[Decimal | None] = mapped_column(MONEY)
    basis_quality: Mapped[str] = mapped_column(String(32), nullable=False)


class LotDisposal(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    __tablename__ = "lot_disposal"
    __table_args__ = (
        ws_fk("lot_id", "cost_lot"),
        ws_fk("closing_trade_id", "broker_event"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        {"schema": PRIVATE},
    )

    lot_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    closing_trade_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QUANTITY, nullable=False)
    proceeds_native: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    allocated_cost_native: Mapped[Decimal | None] = mapped_column(MONEY)
    fee_native: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    proceeds_book: Mapped[Decimal | None] = mapped_column(MONEY)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)


class ValuationRun(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    __tablename__ = "valuation_run"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        Index("ix_valuation_run_ws_as_of", "workspace_id", "as_of_date"),
        {"schema": PRIVATE},
    )

    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    reporting_currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    input_manifest_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    computed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    coverage: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


class ValuationItem(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """A valued line. Missing reporting value keeps NULL + ``quality_reason`` (never zero)."""

    __tablename__ = "valuation_item"
    __table_args__ = (
        ws_fk("run_id", "valuation_run", ondelete="CASCADE"),
        ws_fk("account_id", "account"),
        CheckConstraint(
            "reporting_value IS NOT NULL OR quality_reason IS NOT NULL",
            name="missing_value_has_reason",
        ),
        Index("ix_valuation_item_run_id", "run_id"),
        {"schema": PRIVATE},
    )

    run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    instrument_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(_INSTRUMENT_FK, ondelete="RESTRICT")
    )
    native_value: Mapped[Decimal | None] = mapped_column(MONEY)
    native_currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    rate_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{MARKET}.fx_rate.id", ondelete="RESTRICT")
    )
    price_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{MARKET}.security_price.id", ondelete="RESTRICT")
    )
    reporting_value: Mapped[Decimal | None] = mapped_column(MONEY)
    quality_reason: Mapped[str | None] = mapped_column(String(64))
