"""Synthetic chart of accounts, instrument and FX rate for ledger integration tests."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session, sessionmaker

from app.core.db import transaction
from app.ledger.accounts import create_account
from app.market_data.models import FxRate, PriceKind
from app.portfolio.models import Instrument
from tests.support.ledger import CHART

DAY = date(2026, 3, 15)
#: Synthetic USD/CRC rate (CRC per USD).
SYNTHETIC_USD_CRC = Decimal("510.25")


@dataclass(frozen=True)
class Chart:
    workspace_id: uuid.UUID
    accounts: dict[str, uuid.UUID]
    instrument_id: uuid.UUID
    fx_rate_id: uuid.UUID

    def __getitem__(self, key: str) -> uuid.UUID:
        return self.accounts[key]


def build_chart(factory: sessionmaker[Session], workspace_id: uuid.UUID) -> Chart:
    with transaction(factory) as s:
        accounts = {
            key: create_account(
                s, workspace_id, label=label, type=t, subtype=st, currency=c, actor="test"
            ).id
            for key, (label, t, st, c) in CHART.items()
        }
        tag = uuid.uuid4().hex[:8].upper()
        instrument = Instrument(
            symbol=f"SYN{tag}",
            exchange="SYNTH",
            name="Synthetic ETF",
            type="ETF",
            quote_currency="USD",
        )
        rate = FxRate(
            base_currency="USD",
            quote_currency="CRC",
            rate_date=date(2026, 3, 14),
            price_kind=PriceKind.REFERENCE,
            rate=SYNTHETIC_USD_CRC,
            source=f"synthetic-{tag}",
        )
        s.add_all([instrument, rate])
        s.flush()
        return Chart(workspace_id, accounts, instrument.id, rate.id)
