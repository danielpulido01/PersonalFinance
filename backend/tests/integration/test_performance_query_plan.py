"""Portfolio performance reads its entries quickly before the first ANALYZE (issue #58).

Right after a first import PostgreSQL has no statistics and expects one row per table. The
query must not depend on that estimate. SYNTHETIC data only.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import make_session_factory, transaction
from app.core.workspaces import create_workspace
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import EntryType
from app.ledger.service import post_entry
from app.portfolio.analytics.service import load_entries
from tests.support.db import create_database, upgrade_head
from tests.support.ledger_db import build_chart

pytestmark = pytest.mark.integration

START = date(2026, 1, 1)
ENTRIES = 80
TABLES = ("private.posting", "private.journal_entry", "private.account")


@pytest.fixture
def unanalyzed(postgres_url: str) -> Iterator[sessionmaker[Session]]:
    """A database of its own, in which nothing collects statistics on the ledger tables."""
    url = create_database(postgres_url, "wi_unanalyzed")
    upgrade_head(url)
    engine = create_engine(url, hide_parameters=True)
    with engine.begin() as conn:
        for table in TABLES:
            conn.execute(text(f"ALTER TABLE {table} SET (autovacuum_enabled = off)"))
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()


def _buffers(session: Session, statement: str, parameters: Any) -> int:
    cursor = session.connection().connection.cursor()
    cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, parameters)
    (plan,) = cursor.fetchone()[0]
    return int(plan["Plan"]["Shared Hit Blocks"]) + int(plan["Plan"]["Shared Read Blocks"])


def test_entries_are_read_once_without_table_statistics(
    unanalyzed: sessionmaker[Session],
) -> None:
    with transaction(unanalyzed) as s:
        ws = create_workspace(s, name="Synthetic workspace").id
    chart = build_chart(unanalyzed, ws)
    with transaction(unanalyzed) as s:
        for n in range(ENTRIES):
            # Every eighth entry is a deposit at the broker, the others are card purchases.
            debit, credit = ("broker_cash", "cash") if n % 8 == 0 else ("expense", "card")
            legs = (
                DraftPosting(chart[debit], Decimal(5), "USD"),
                DraftPosting(chart[credit], Decimal(-5), "USD"),
            )
            post_entry(s, ws, DraftEntry(START + timedelta(days=n), legs, type=EntryType.STANDARD))

    seen: list[tuple[str, Any]] = []

    def record(_c: Any, _cur: Any, statement: str, parameters: Any, *_: Any) -> None:
        seen.append((statement, parameters))

    with unanalyzed() as s:
        engine = s.get_bind()
        event.listen(engine, "before_cursor_execute", record)
        try:
            entries = load_entries(s, ws, START - timedelta(days=1), START + timedelta(ENTRIES))
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert len(entries) == ENTRIES / 8
        # Pages read, not time: the slow plan read about 600,000 for as many entries.
        assert sum(_buffers(s, *call) for call in seen) < 10_000
