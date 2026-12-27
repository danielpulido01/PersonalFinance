"""Load a :class:`~app.finance.inputs.FinanceSnapshot` from the database (workspace-scoped).

Postings of ``posted`` and ``reversed`` entries are loaded (a reversed original and its
reversal both stay in the ledger and net out; drafts never count). A reversal posting carries
the entry type of the entry it reverses. FX observations (public ``market.fx_rate``) are loaded
for every pair between the currencies involved and the report currency, dated on or before the
report end, so the pure lookup can carry the latest rate forward and label it stale.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from app.finance.inputs import AccountRef, FinanceSnapshot, PostingRow
from app.ledger.models import Account, Category, EntrySource, JournalEntry, Posting
from app.ledger.queries import counted_postings
from app.market_data.fx import DEFAULT_STALE_AFTER_DAYS
from app.market_data.fx_store import FxWindow, load_reference_fx


def load_snapshot(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    book_currency: str,
    end: date,
    report_currency: str,
    start: date | None = None,
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
    extra_currencies: Iterable[str] = (),
) -> FinanceSnapshot:
    """``extra_currencies``: load their rates too, although no posting may use them."""
    accounts = {
        a.id: AccountRef(a.id, a.label, str(a.type), a.subtype, a.currency)
        for a in session.scalars(select(Account).where(Account.workspace_id == workspace_id))
    }
    original = aliased(JournalEntry)
    stmt = (
        counted_postings(workspace_id, through=end)
        .add_columns(JournalEntry, original.type, Category.flow_group)
        .outerjoin(original, original.id == JournalEntry.reversal_of)
        .outerjoin(Category, Category.id == Posting.category_id)
        .order_by(JournalEntry.effective_date, Posting.id)
    )
    if start is not None:
        stmt = stmt.where(JournalEntry.effective_date >= start)
    rows = session.execute(stmt).all()

    entry_ids = {entry.id for _, entry, _, _ in rows}
    sources: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    if entry_ids:
        for entry_id, event_id in session.execute(
            select(EntrySource.entry_id, EntrySource.source_event_id).where(
                EntrySource.workspace_id == workspace_id, EntrySource.entry_id.in_(entry_ids)
            )
        ):
            sources[entry_id].add(event_id)

    postings: list[PostingRow] = []
    currencies = {report_currency, book_currency, *extra_currencies}
    for posting, entry, original_type, flow_group in rows:
        links = set(sources.get(entry.id, set()))
        if entry.source_event_id is not None:
            links.add(entry.source_event_id)
        is_reversal = entry.reversal_of is not None
        currencies.add(posting.currency)
        postings.append(
            PostingRow(
                posting_id=posting.id,
                entry_id=entry.id,
                entry_kind=original_type if is_reversal and original_type else entry.type,
                is_reversal=is_reversal,
                effective_date=entry.effective_date,
                account_id=posting.account_id,
                amount_native=posting.signed_amount_native,
                currency=posting.currency,
                amount_book=posting.signed_amount_book,
                book_currency=posting.book_currency,
                fx_rate_id=posting.fx_rate_id,
                category_id=posting.category_id,
                category_flow_group=flow_group,
                source_event_ids=tuple(sorted(links)),
                reverses_entry_id=entry.reversal_of,
            )
        )

    fx = load_reference_fx(session, currencies, report_currency, end, window=FxWindow.ALL_HISTORY)
    return FinanceSnapshot(
        workspace_id=workspace_id,
        book_currency=book_currency,
        accounts=accounts,
        postings=tuple(postings),
        fx=tuple(fx),
        stale_after_days=stale_after_days,
    )
