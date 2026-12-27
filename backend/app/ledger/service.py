"""Controlled ledger writes: posting, reversal and corrections.

Accounts are in :mod:`app.ledger.accounts`, opening balances in :mod:`app.ledger.opening_balances`.

Every function here runs **inside the caller's transaction** and never commits: the caller owns
the unit of work (``with session.begin(): ...``). That lets import approval (WI-05) post many
entries atomically - one failure rolls back the whole approval.

Defense in depth: drafts are fully validated in Python (:mod:`app.ledger.domain`) before any row
is written; after writing, :func:`post_entry` calls ``private.assert_entry_balanced`` so a
violation fails inside the caller's transaction, and the deferred constraint trigger re-checks
every touched entry at COMMIT. Posted rows are never UPDATEd except the DB-allowed status-only
``posted -> reversed`` transition performed by :func:`reverse_entry`.

Idempotency: an entry posted with ``idempotency_key`` gets a deterministic id
(``uuid5(workspace_id, key)``); a retry with the same content returns the existing entry, a retry
with different content raises ``idempotency_conflict`` (409).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.core.models import Currency, Workspace
from app.core.scoped import find_scoped
from app.ingestion.models import SourceEvent
from app.ledger.accounts import rounding_account
from app.ledger.common import _conflict, _not_found, audit, check_reason_code
from app.ledger.domain import (
    AccountInfo,
    BookContext,
    DraftEntry,
    FxRateInfo,
    LedgerError,
    ResolvedPosting,
    SourceLink,
    check_draft_shape,
    convert_to_book,
    postings_signature,
    resolve_postings,
    reversed_postings,
    rounding_line,
)
from app.ledger.enums import EntrySourceRole, EntryStatus, EntryType
from app.ledger.models import Account, Category, EntrySource, JournalEntry, Posting
from app.ledger.queries import is_active_booking
from app.market_data.models import FxRate
from app.portfolio.models import Instrument

_IDEMPOTENCY_NAMESPACE = uuid.UUID("5b0c7d2e-4f1a-4c58-9a57-0e7f6c1d2b3a")


@dataclass(frozen=True)
class PostResult:
    entry: JournalEntry
    created: bool


@dataclass(frozen=True)
class CorrectionResult:
    original: JournalEntry
    reversal: JournalEntry
    replacement: JournalEntry | None
    created: bool


def entry_id_for_key(workspace_id: uuid.UUID, key: str) -> uuid.UUID:
    """Deterministic entry id for an idempotency key (scoped to the workspace)."""
    return uuid.uuid5(_IDEMPOTENCY_NAMESPACE, f"{workspace_id}:{key}")


def book_context(session: Session, workspace_id: uuid.UUID) -> BookContext:
    workspace = session.get(Workspace, workspace_id)
    if workspace is None:
        raise LedgerError("workspace_not_found", "The workspace was not found.", status_code=404)
    minor = {c.code: c.minor_units for c in session.scalars(select(Currency))}
    return BookContext(book_currency=workspace.book_currency, minor_units=minor)


def _load_accounts(
    session: Session, workspace_id: uuid.UUID, ids: set[uuid.UUID]
) -> dict[uuid.UUID, AccountInfo]:
    if not ids:
        return {}
    rows = session.scalars(
        select(Account).where(Account.workspace_id == workspace_id, Account.id.in_(ids))
    )
    return {
        a.id: AccountInfo(
            id=a.id, type=a.type, subtype=a.subtype, currency=a.currency, status=a.status
        )
        for a in rows
    }


def _load_rates(session: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, FxRateInfo]:
    if not ids:
        return {}
    rows = session.scalars(select(FxRate).where(FxRate.id.in_(ids)))
    return {
        r.id: FxRateInfo(
            id=r.id,
            base_currency=r.base_currency,
            quote_currency=r.quote_currency,
            rate_date=r.rate_date,
            rate=r.rate,
        )
        for r in rows
    }


def resolve_draft(
    session: Session, workspace_id: uuid.UUID, draft: DraftEntry
) -> list[ResolvedPosting]:
    """Validate a draft against this workspace's accounts and recorded FX rates (no writes)."""
    accounts = _load_accounts(session, workspace_id, {p.account_id for p in draft.postings})
    rates = _load_rates(session, {p.fx_rate_id for p in draft.postings if p.fx_rate_id})
    return resolve_postings(
        draft, accounts=accounts, rates=rates, book=book_context(session, workspace_id)
    )


def _check_references(session: Session, workspace_id: uuid.UUID, draft: DraftEntry) -> None:
    categories = {p.category_id for p in draft.postings if p.category_id}
    if categories:
        found = set(
            session.scalars(
                select(Category.id).where(
                    Category.workspace_id == workspace_id, Category.id.in_(categories)
                )
            )
        )
        if found != categories:
            raise LedgerError("category_not_found", "A posting category was not found.")
    instruments = {p.instrument_id for p in draft.postings if p.instrument_id}
    if instruments:
        found = set(session.scalars(select(Instrument.id).where(Instrument.id.in_(instruments))))
        if found != instruments:
            raise LedgerError("instrument_not_found", "A posting instrument was not found.")
    if draft.sources:
        _check_sources_free(session, workspace_id, draft.sources)


def _check_sources_free(
    session: Session, workspace_id: uuid.UUID, sources: Sequence[SourceLink]
) -> None:
    ids = {s.source_event_id for s in sources}
    found = set(
        session.scalars(
            select(SourceEvent.id).where(
                SourceEvent.workspace_id == workspace_id, SourceEvent.id.in_(ids)
            )
        )
    )
    if found != ids:
        raise LedgerError("source_event_not_found", "A linked source event was not found.")
    exclusive = {s.source_event_id for s in sources if s.role != EntrySourceRole.SPLIT}
    if exclusive:
        taken = session.scalar(
            select(func.count())
            .select_from(EntrySource)
            .where(is_active_booking(workspace_id), EntrySource.source_event_id.in_(exclusive))
        )
        if taken:
            raise _conflict(
                "source_event_already_booked", "A linked source event is already booked."
            )


def _existing_postings(entry: JournalEntry) -> list[ResolvedPosting]:
    return [
        ResolvedPosting(
            account_id=p.account_id,
            signed_amount_native=p.signed_amount_native,
            currency=p.currency,
            signed_amount_book=p.signed_amount_book,
            book_currency=p.book_currency,
            rate_used=p.rate_used,
            fx_rate_id=p.fx_rate_id,
            category_id=p.category_id,
            instrument_id=p.instrument_id,
            signed_quantity=p.signed_quantity,
        )
        for p in entry.postings
    ]


def _write_posted_entry(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    entry_id: uuid.UUID,
    effective_date: date,
    entry_type: str,
    description: str | None,
    policy_version: str,
    postings: Sequence[ResolvedPosting],
    source_event_id: uuid.UUID | None = None,
    reversal_of: uuid.UUID | None = None,
) -> JournalEntry:
    """Insert a draft entry + postings, then flip it to ``posted``. No validation here."""
    entry = JournalEntry(
        id=entry_id,
        workspace_id=workspace_id,
        effective_date=effective_date,
        type=entry_type,
        status=EntryStatus.DRAFT,
        description=description,
        policy_version=policy_version,
        source_event_id=source_event_id,
        reversal_of=reversal_of,
    )
    session.add(entry)
    session.flush()
    session.add_all(
        Posting(
            workspace_id=workspace_id,
            entry_id=entry.id,
            account_id=p.account_id,
            category_id=p.category_id,
            signed_amount_native=p.signed_amount_native,
            currency=p.currency,
            signed_amount_book=p.signed_amount_book,
            book_currency=p.book_currency,
            fx_rate_id=p.fx_rate_id,
            rate_used=p.rate_used,
            instrument_id=p.instrument_id,
            signed_quantity=p.signed_quantity,
        )
        for p in postings
    )
    session.flush()
    posted_at = session.scalar(select(func.now()))  # query first: autoflush must not see a
    entry.status = EntryStatus.POSTED  # posted status without posted_at
    entry.posted_at = posted_at
    session.flush()
    # Second line of defense, evaluated now (the deferred trigger re-checks at COMMIT).
    session.execute(text("SELECT private.assert_entry_balanced(:id)"), {"id": entry.id})
    session.refresh(entry, attribute_names=["postings"])
    return entry


def post_entry(
    session: Session,
    workspace_id: uuid.UUID,
    draft: DraftEntry,
    *,
    actor: str = "system",
    audit_action: str | None = "journal_entry.posted",
) -> PostResult:
    """Validate and post ``draft`` in the caller's transaction (flushes, never commits).

    Raises :class:`LedgerError` (nothing written) on any rule violation. With an
    ``idempotency_key``, a replay of identical content returns ``created=False``.
    """
    resolved = resolve_draft(session, workspace_id, draft)
    entry_id = uuid.uuid4()
    if draft.idempotency_key is not None:
        entry_id = entry_id_for_key(workspace_id, draft.idempotency_key)
        existing = session.get(JournalEntry, entry_id)
        if existing is not None:
            if existing.workspace_id != workspace_id or not _same_entry(existing, draft, resolved):
                raise _conflict(
                    "idempotency_conflict",
                    "The idempotency key was already used for a different entry.",
                )
            return PostResult(existing, created=False)
    _check_references(session, workspace_id, draft)
    primary = next(
        (s.source_event_id for s in draft.sources if s.role == EntrySourceRole.PRIMARY), None
    )
    entry = _write_posted_entry(
        session,
        workspace_id,
        entry_id=entry_id,
        effective_date=draft.effective_date,
        entry_type=draft.type,
        description=draft.description,
        policy_version=draft.policy_version,
        postings=resolved,
        source_event_id=primary,
    )
    for link in draft.sources:
        link_entry_source(session, workspace_id, entry.id, link)
    if audit_action:
        audit(session, workspace_id, audit_action, "journal_entry", entry.id, actor=actor)
    session.flush()
    return PostResult(entry, created=True)


def _same_entry(existing: JournalEntry, draft: DraftEntry, resolved: list[ResolvedPosting]) -> bool:
    return (
        existing.effective_date == draft.effective_date
        and existing.type == draft.type
        and existing.reversal_of is None
        and postings_signature(_existing_postings(existing)) == postings_signature(resolved)
    )


def link_entry_source(
    session: Session, workspace_id: uuid.UUID, entry_id: uuid.UUID, link: SourceLink
) -> EntrySource:
    """Record that ``entry_id`` books ``link.source_event_id`` (one active non-split owner)."""
    row = EntrySource(
        workspace_id=workspace_id,
        entry_id=entry_id,
        source_event_id=link.source_event_id,
        role=link.role,
        active=True,
    )
    session.add(row)
    session.flush()
    return row


def balance_with_rounding(
    session: Session, workspace_id: uuid.UUID, draft: DraftEntry
) -> DraftEntry:
    """Return ``draft`` plus an explicit rounding line if FX conversion left a difference.

    The line goes to the workspace rounding account; validation still rejects differences larger
    than one book minor unit per converted posting (those are FX gains/losses, not rounding).
    """
    check_draft_shape(draft)
    book = book_context(session, workspace_id)
    rates = _load_rates(session, {p.fx_rate_id for p in draft.postings if p.fx_rate_id})
    resolved = []
    for i, p in enumerate(draft.postings):
        amount, rate_used = convert_to_book(
            p,
            effective_date=draft.effective_date,
            book=book,
            rate=rates.get(p.fx_rate_id) if p.fx_rate_id else None,
            where=f"postings.{i}",
        )
        resolved.append(
            ResolvedPosting(
                account_id=p.account_id,
                signed_amount_native=p.amount,
                currency=p.currency,
                signed_amount_book=amount,
                book_currency=book.book_currency,
                rate_used=rate_used,
            )
        )
    rounding = rounding_account(session, workspace_id)
    line = rounding_line(resolved, rounding.id, book.book_currency)
    if line is None:
        return draft
    return replace(draft, postings=(*draft.postings, line))


def _load_entry_for_update(
    session: Session, workspace_id: uuid.UUID, entry_id: uuid.UUID
) -> JournalEntry:
    entry = find_scoped(session, JournalEntry, entry_id, workspace_id, for_update=True)
    if entry is None or entry.status == EntryStatus.DRAFT:
        raise _not_found()
    return entry


def reverse_entry(
    session: Session,
    workspace_id: uuid.UUID,
    entry_id: uuid.UUID,
    *,
    effective_date: date | None = None,
    reason_code: str = "reversal",
    actor: str = "system",
    reversal_id: uuid.UUID | None = None,
) -> JournalEntry:
    """Post the mirror entry of a posted entry and mark the original ``reversed``.

    The reversal negates the stored native/book amounts (same rates, accounts, quantities); its
    ``reversal_of`` is unique, so an entry can be reversed once. Reversal entries themselves are
    not reversible: correct the replacement instead. The original's source links are
    deactivated so the source events can be re-booked by a replacement.
    """
    check_reason_code(reason_code)
    original = _load_entry_for_update(session, workspace_id, entry_id)
    if original.reversal_of is not None or original.type == EntryType.REVERSAL:
        raise _conflict("cannot_reverse_reversal", "A reversal entry cannot be reversed.")
    if original.status != EntryStatus.POSTED:
        raise _conflict("entry_already_reversed", "The journal entry was already reversed.")
    mirror = reversed_postings(_existing_postings(original))
    reversal = _write_posted_entry(
        session,
        workspace_id,
        entry_id=reversal_id or uuid.uuid4(),
        effective_date=effective_date or original.effective_date,
        entry_type=EntryType.REVERSAL,
        description=original.description,
        policy_version=original.policy_version,
        postings=mirror,
        reversal_of=original.id,
    )
    original.status = EntryStatus.REVERSED  # the only change the DB allows on a posted entry
    session.flush()
    session.execute(
        update(EntrySource)
        .where(
            EntrySource.workspace_id == workspace_id,
            EntrySource.entry_id == original.id,
            EntrySource.active.is_(True),
        )
        .values(active=False)
    )
    audit(
        session,
        workspace_id,
        "journal_entry.reversed",
        "journal_entry",
        original.id,
        actor=actor,
        reason_code=reason_code,
    )
    session.flush()
    return reversal


def correct_entry(
    session: Session,
    workspace_id: uuid.UUID,
    entry_id: uuid.UUID,
    *,
    idempotency_key: str,
    reason_code: str,
    replacement: DraftEntry | None,
    reversal_date: date | None = None,
    actor: str = "owner",
) -> CorrectionResult:
    """Reversal + optional replacement, atomically in the caller's transaction.

    Idempotent on ``idempotency_key``: a retry returns the stored pair (``created=False``); the
    same key for another entry or different replacement content is a 409 conflict. The
    replacement inherits the original's source links unless it declares its own.
    """
    check_reason_code(reason_code)
    if not idempotency_key:
        raise LedgerError("idempotency_key_required", "An idempotency key is required.")
    reversal_id = entry_id_for_key(workspace_id, f"correction-reversal:{idempotency_key}")
    replacement_key = f"correction-replacement:{idempotency_key}"
    existing = session.get(JournalEntry, reversal_id)
    if existing is not None:
        return _replay_correction(
            session, workspace_id, entry_id, existing, replacement, replacement_key
        )

    original = _load_entry_for_update(session, workspace_id, entry_id)
    prior_links = list(
        session.scalars(
            select(EntrySource).where(
                EntrySource.workspace_id == workspace_id,
                EntrySource.entry_id == original.id,
                EntrySource.active.is_(True),
            )
        )
    )
    if replacement is not None:
        # Validate before writing anything so a bad replacement leaves no partial reversal.
        resolve_draft(session, workspace_id, replacement)
    reversal = reverse_entry(
        session,
        workspace_id,
        original.id,
        effective_date=reversal_date,
        reason_code=reason_code,
        actor=actor,
        reversal_id=reversal_id,
    )
    new_entry: JournalEntry | None = None
    if replacement is not None:
        sources = replacement.sources or tuple(
            SourceLink(link.source_event_id, EntrySourceRole(link.role)) for link in prior_links
        )
        draft = replace(replacement, idempotency_key=replacement_key, sources=sources)
        new_entry = post_entry(
            session,
            workspace_id,
            draft,
            actor=actor,
            audit_action="journal_entry.correction_posted",
        ).entry
    return CorrectionResult(original, reversal, new_entry, created=True)


def _replay_correction(
    session: Session,
    workspace_id: uuid.UUID,
    entry_id: uuid.UUID,
    reversal: JournalEntry,
    replacement: DraftEntry | None,
    replacement_key: str,
) -> CorrectionResult:
    if reversal.workspace_id != workspace_id or reversal.reversal_of != entry_id:
        raise _conflict(
            "idempotency_conflict", "The idempotency key was already used for another entry."
        )
    original = session.get(JournalEntry, entry_id)
    assert original is not None  # noqa: S101 - FK guarantees it
    stored = session.get(JournalEntry, entry_id_for_key(workspace_id, replacement_key))
    if (stored is None) != (replacement is None):
        raise _conflict(
            "idempotency_conflict", "The idempotency key was already used with other content."
        )
    if stored is not None and replacement is not None:
        resolved = resolve_draft(session, workspace_id, replacement)
        if not _same_entry(stored, replacement, resolved):
            raise _conflict(
                "idempotency_conflict", "The idempotency key was already used with other content."
            )
    return CorrectionResult(original, reversal, stored, created=False)
