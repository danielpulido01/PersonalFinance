"""A corrected broker deposit on PostgreSQL: performance flows are unchanged (issue #34).

SYNTHETIC data only.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import transaction
from app.core.models import Workspace
from app.ledger.accounts import create_account, suspense_account
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, AccountType, EntryType
from app.ledger.service import correct_entry, post_entry
from app.portfolio.analytics.performance import PerformanceResult
from app.portfolio.analytics.service import compute_portfolio_performance

pytestmark = pytest.mark.integration
START, DAY, END = date(2097, 1, 31), date(2097, 2, 10), date(2097, 2, 28)


def _performance(factory: sessionmaker[Session], ws: uuid.UUID) -> PerformanceResult:
    with factory() as s:
        return compute_portfolio_performance(s, ws, START, END, "USD")


def test_corrected_deposit_keeps_flows_and_returns(
    session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    ws = new_workspace.id

    def move(cash: uuid.UUID, counter: uuid.UUID, amount: str, day: date) -> DraftEntry:
        value = Decimal(amount)
        return DraftEntry(
            effective_date=day,
            type=EntryType.TRANSFER,
            postings=(DraftPosting(cash, value, "USD"), DraftPosting(counter, -value, "USD")),
        )

    with transaction(session_factory) as s:
        cash = create_account(
            s,
            ws,
            label="Synthetic broker cash",
            type=AccountType.ASSET,
            subtype=AccountSubtype.BROKER_CASH,
            currency="USD",
            actor="test",
        ).id
        bank = create_account(
            s,
            ws,
            label="Synthetic checking",
            type=AccountType.ASSET,
            subtype=AccountSubtype.CHECKING,
            currency="USD",
            actor="test",
        ).id
        suspense = suspense_account(s, ws, "USD").id
        post_entry(s, ws, move(cash, bank, "1000", date(2097, 1, 5)))
        deposit = post_entry(s, ws, move(cash, suspense, "5000", DAY)).entry.id
        post_entry(s, ws, move(cash, bank, "-200", date(2097, 2, 20)))
    before = _performance(session_factory, ws)
    with transaction(session_factory) as s:
        correct_entry(
            s,
            ws,
            deposit,
            idempotency_key="synthetic-correction",
            reason_code="wrong_account",
            replacement=move(cash, bank, "5000", DAY),
        )
    after = _performance(session_factory, ws)

    summary = before.flow_summary
    assert (summary.contributions, summary.withdrawals, summary.count) == (5000, -200, 2)
    assert after.flow_summary == before.flow_summary
    assert after.coverage() == before.coverage()
    assert (after.gain, after.twr, after.modified_dietz) == (
        before.gain,
        before.twr,
        before.modified_dietz,
    )
    assert after.input_manifest_hash != before.input_manifest_hash
