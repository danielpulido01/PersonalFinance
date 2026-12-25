"""Public market data: FX rates and security prices (revisioned, never overwritten).

``market.currency`` (the ISO reference) lives in ``app.core.models.Currency``.
USD/CRC convention: ``base_currency='USD', quote_currency='CRC'`` and ``rate`` = CRC per USD.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import (
    CURRENCY,
    MARKET,
    PRICE,
    PRIVATE,
    RATE,
    TIMESTAMPTZ,
    Base,
    UUIDPrimaryKeyMixin,
    str_enum,
)

_CURRENCY_FK = f"{MARKET}.currency.code"


class PriceKind(StrEnum):
    BUY = "buy"
    SELL = "sell"
    MID = "mid"
    ACTUAL = "actual"
    REFERENCE = "reference"


class FxRate(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "fx_rate"
    __table_args__ = (
        UniqueConstraint(
            "base_currency",
            "quote_currency",
            "rate_date",
            "price_kind",
            "source",
            "revision",
            name="uq_fx_rate_pair_date_kind_source_revision",
        ),
        CheckConstraint("rate > 0", name="rate_positive"),
        CheckConstraint("base_currency <> quote_currency", name="distinct_pair"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        Index(
            "ix_fx_rate_pair_date_desc",
            "base_currency",
            "quote_currency",
            text("rate_date DESC"),
        ),
        {"schema": MARKET},
    )

    base_currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    quote_currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    rate_date: Mapped[date] = mapped_column(Date, nullable=False)
    price_kind: Mapped[PriceKind] = mapped_column(str_enum(PriceKind, "price_kind"), nullable=False)
    rate: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    retrieved_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    source_uri: Mapped[str | None] = mapped_column(Text)


class SecurityPrice(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "security_price"
    __table_args__ = (
        UniqueConstraint("instrument_id", "price_date", "source", "revision"),
        CheckConstraint("close > 0", name="close_positive"),
        CheckConstraint(
            "adjusted_close IS NULL OR adjusted_close > 0", name="adjusted_close_positive"
        ),
        CheckConstraint("revision >= 1", name="revision_positive"),
        Index("ix_security_price_instrument_date_desc", "instrument_id", text("price_date DESC")),
        {"schema": MARKET},
    )

    instrument_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{PRIVATE}.instrument.id", ondelete="RESTRICT"), nullable=False
    )
    price_date: Mapped[date] = mapped_column(Date, nullable=False)
    currency: Mapped[str] = mapped_column(
        CURRENCY, ForeignKey(_CURRENCY_FK, ondelete="RESTRICT"), nullable=False
    )
    close: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    adjusted_close: Mapped[Decimal | None] = mapped_column(PRICE)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    retrieved_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
