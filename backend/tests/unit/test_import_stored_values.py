"""Values derived from an import that are stored and compared again later (SYNTHETIC inputs).

A change in any of these strings would stop a replayed approval, or a re-imported file, from
matching what is already in the database.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.ingestion.approval import request_digest
from app.ingestion.batch_source import RowDecision
from app.ingestion.broker_staging import broker_fingerprint
from app.ingestion.contracts import BrokerCashEvent, BrokerTradeEvent, CorporateActionEvent
from app.ingestion.fingerprint import row_fingerprint
from app.ledger.service import entry_id_for_key

ID = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
ALIAS = "ibkr-0123456789abcdef"
DECISIONS = [RowDecision(3, "skip"), RowDecision(2, "accept")]
WITH_CATEGORY = [RowDecision(3, "skip"), RowDecision(2, "accept", ID)]


@pytest.mark.parametrize(
    ("decisions", "fx_rate_id", "accept_suggestions", "digest"),
    [
        ([], None, False, "d364e55f1d5e3af6574921a59ce397fb4ad72224663f0c882a3e334e571c084c"),
        (
            DECISIONS,
            None,
            False,
            "9b2430bb81d72f9f45d3a0da0f0b41e71a9a755fede8718c4460dee8f0c21b66",
        ),
        (DECISIONS, ID, False, "5f7b4a4086a91bf9b7b4e773a8a004af74290601bc440616f790b7c0dea62b20"),
        (DECISIONS, None, True, "ae853a3d589464d78155fb28bdefc2d15b67d9b068486ebe5768a0a3983de548"),
        (
            WITH_CATEGORY,
            None,
            False,
            "c10c36e566bffa521f381f405ed67b3c6695e4c1f6c16a5b67290b665c963588",
        ),
        (
            WITH_CATEGORY,
            ID,
            True,
            "98f3d94e70f7bd9b84af0a2fcb706f8afbe02ce8ec386bc7fa37b60b3de0a3d9",
        ),
    ],
)
def test_request_digest(
    decisions: list[RowDecision],
    fx_rate_id: uuid.UUID | None,
    accept_suggestions: bool,
    digest: str,
) -> None:
    actual = request_digest(2, decisions, fx_rate_id, accept_suggestions=accept_suggestions)
    assert actual == digest


def test_statement_fingerprint() -> None:
    fingerprint = row_fingerprint(
        account_id=ID,
        booked_date=date(2026, 4, 2),
        amount=Decimal("-84.170"),
        currency="USD",
        description="  Synthetic   GROCERY #12",
        reference="SYN-1",
    )
    assert fingerprint == "04b0141730bd26b9cb48c01b753ec1cfec91f64e6d160e84486dbe51ee5ec370"


@pytest.mark.parametrize(
    ("event", "fingerprint"),
    [
        (
            BrokerCashEvent(
                row_number=1,
                account_alias=ALIAS,
                kind="deposit",
                booked_date=date(2026, 4, 1),
                amount=Decimal("5000.00"),
                currency="USD",
                description="SYNTHETIC",
                external_id="7000001",
            ),
            "a164090210d4b2d355e6feb81659f39f930a3bf7ecdda888ec6fa09b82964573",
        ),
        (
            BrokerTradeEvent(
                row_number=2,
                account_alias=ALIAS,
                side="buy",
                instrument_key="conid:900001",
                trade_date=date(2026, 4, 6),
                quantity=Decimal("10"),
                price=Decimal("100.25"),
                currency="USD",
                proceeds=Decimal("-1002.50"),
                asset_category="STK",
                external_id="5000001",
            ),
            "83af4287bf2b2ecd45e1c76fb73fbba5a7e09c93d22c548a5848da7d68a950dd",
        ),
        (
            CorporateActionEvent(
                row_number=3,
                account_alias=ALIAS,
                action_type="FS",
                report_date=date(2026, 4, 28),
                description="SYNTHETIC SPLIT",
                external_id="8000001",
            ),
            "f46a9b909f2a293b656b3fb7dc7b53d4b508654da9794173a41480b22f667f2b",
        ),
    ],
)
def test_broker_fingerprint(
    event: BrokerCashEvent | BrokerTradeEvent | CorporateActionEvent, fingerprint: str
) -> None:
    assert broker_fingerprint(event) == fingerprint


def test_entry_id_of_an_idempotency_key() -> None:
    assert str(entry_id_for_key(ID, f"import:{ID}:row:2")) == "12234c18-6922-5f19-95f7-9527702143c7"
    assert str(entry_id_for_key(ID, f"broker:{ID}")) == "3be85013-f854-5986-80a4-2260e97b6471"
