"""Controlled ledger writes: posting, reversal, corrections, accounts and system accounts.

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

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import violated_constraint
from app.core.models import AuditEvent, Currency, Workspace
from app.core.money import MoneyError, to_storage_money
from app.core.scoped import find_scoped
from app.ingestion.models import SourceEvent
from app.ledger.domain import (
    AccountInfo,
    BookContext,
    DraftEntry,
    DraftPosting,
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
from app.ledger.enums import (
    SUBTYPES_BY_TYPE,
    AccountStatus,
    AccountSubtype,
    AccountType,
    EntrySourceRole,
    EntryStatus,
    EntryType,
)
from app.ledger.models import Account, Category, EntrySource, JournalEntry, Posting
from app.ledger.queries import is_active_booking
from app.market_data.models import FxRate
from app.portfolio.models import Instrument

_IDEMPOTENCY_NAMESPACE = uuid.UUID("5b0c7d2e-4f1a-4c58-9a57-0e7f6c1d2b3a")
_REASON_CODE = re.compile(r"^[a-z0-9_]{1,64}$")
#: A run of 6+ digits looks like an account/card number; labels must be aliases.
_ACCOUNT_NUMBER_LIKE = re.compile(r"\d[\d \-]{4,}\d")

OPENING_EQUITY_LABEL = "Opening balance equity"
ROUNDING_LABEL = "FX rounding"
CASH_SUBTYPES = frozenset(
    {
        AccountSubtype.CHECKING,
        AccountSubtype.SAVINGS,
        AccountSubtype.CASH,
        AccountSubtype.CREDIT_CARD,
        AccountSubtype.BROKER_CASH,
    }
)


def suspense_label(currency: str) -> str:
    return f"Review suspense {currency}"


def transfer_clearing_label(currency: str) -> str:
    return f"Transfers in transit {currency}"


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


def _conflict(code: str, message: str) -> LedgerError:
    return LedgerError(code, message, status_code=409)


def _not_found(message: str = "The journal entry was not found.") -> LedgerError:
    return LedgerError("not_found", message, status_code=404)


def check_reason_code(reason_code: str) -> str:
    """Audit reason codes are short slugs (never free text, so never PII)."""
    if not _REASON_CODE.fullmatch(reason_code):
        raise LedgerError(
            "invalid_reason_code",
            "Reason code must be a short lowercase slug.",
            field="reason_code",
        )
    return reason_code


def audit(
    session: Session,
    workspace_id: uuid.UUID,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None,
    *,
    actor: str,
    reason_code: str | None = None,
) -> None:
    """Append an audit event: ids and codes only, no descriptions, amounts or PII."""
    session.add(
        AuditEvent(
            workspace_id=workspace_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            actor=actor,
            reason_code=reason_code,
        )
    )


# --------------------------------------------------------------------------- context loading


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


# --------------------------------------------------------------------------- posting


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


# --------------------------------------------------------------------------- reversal/correction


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


# --------------------------------------------------------------------------- accounts


def validate_account_label(label: str) -> str:
    cleaned = label.strip()
    if not cleaned:
        raise LedgerError("blank_label", "Account label must not be blank.", field="label")
    if _ACCOUNT_NUMBER_LIKE.search(cleaned):
        raise LedgerError(
            "label_looks_like_account_number",
            "Use an alias, not an account or card number.",
            field="label",
        )
    return cleaned


def _label_exists() -> LedgerError:
    return _conflict("account_label_exists", "An account with this label already exists.")


def create_account(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    label: str,
    type: AccountType,
    subtype: str,
    currency: str | None,
    institution_alias: str | None = None,
    actor: str = "owner",
) -> Account:
    """Create an account (flush only). Labels are aliases; cash accounts need a currency."""
    label = validate_account_label(label)
    if institution_alias is not None:
        institution_alias = validate_account_label(institution_alias)
    try:
        sub = AccountSubtype(subtype)
    except ValueError:
        raise LedgerError("invalid_subtype", "Unknown account subtype.", field="subtype") from None
    if sub not in SUBTYPES_BY_TYPE[type]:
        raise LedgerError(
            "subtype_type_mismatch", "The subtype is not valid for this type.", field="subtype"
        )
    if sub in CASH_SUBTYPES and currency is None:
        raise LedgerError(
            "currency_required", "Cash and card accounts need a currency.", field="currency"
        )
    if currency is not None and session.get(Currency, currency) is None:
        raise LedgerError("unknown_currency", "The currency is not supported.", field="currency")
    duplicate = session.scalar(
        select(Account.id).where(Account.workspace_id == workspace_id, Account.label == label)
    )
    if duplicate is not None:
        raise _label_exists()
    account = Account(
        workspace_id=workspace_id,
        label=label,
        institution_alias=institution_alias,
        type=type,
        subtype=sub,
        currency=currency,
        status=AccountStatus.ACTIVE,
    )
    try:
        with session.begin_nested():
            session.add(account)
    except IntegrityError as exc:
        if violated_constraint(exc) != "uq_account_workspace_id_label":
            raise
        raise _label_exists() from None  # a simultaneous request created it after the check
    audit(session, workspace_id, "account.created", "account", account.id, actor=actor)
    return account


def _system_account(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    type: AccountType,
    subtype: AccountSubtype,
    label: str,
    currency: str | None,
) -> Account:
    """Get-or-create a workspace system account (race-safe via a savepoint)."""
    stmt = (
        select(Account)
        .where(
            Account.workspace_id == workspace_id,
            Account.type == type,
            Account.subtype == subtype,
            Account.status == AccountStatus.ACTIVE,
            Account.currency.is_(None) if currency is None else Account.currency == currency,
        )
        .order_by(Account.created_at, Account.id)
        .limit(1)
    )
    found = session.scalars(stmt).first()
    if found is not None:
        return found
    try:
        with session.begin_nested():
            account = Account(
                workspace_id=workspace_id,
                label=label,
                type=type,
                subtype=subtype,
                currency=currency,
                status=AccountStatus.ACTIVE,
            )
            session.add(account)
    except IntegrityError:
        found = session.scalars(stmt).first()
        if found is None:
            raise _conflict(
                "system_account_label_taken", "A system account label is used by another account."
            ) from None
        return found
    audit(session, workspace_id, "account.created", "account", account.id, actor="system")
    return account


#: Public get-or-create for workspace system accounts (used by categorization, WI-09).
system_account = _system_account


def opening_equity_account(session: Session, workspace_id: uuid.UUID) -> Account:
    return _system_account(
        session,
        workspace_id,
        type=AccountType.EQUITY,
        subtype=AccountSubtype.OPENING_EQUITY,
        label=OPENING_EQUITY_LABEL,
        currency=None,
    )


def rounding_account(session: Session, workspace_id: uuid.UUID) -> Account:
    return _system_account(
        session,
        workspace_id,
        type=AccountType.EXPENSE,
        subtype=AccountSubtype.ROUNDING,
        label=ROUNDING_LABEL,
        currency=None,
    )


def suspense_account(session: Session, workspace_id: uuid.UUID, currency: str) -> Account:
    """Review/suspense account for unknown counterparties (one per currency).

    Postings here are unreconciled by definition and must be excluded from official
    consumption/income reports (TODO(WI-09/WI-10): reports and review queue consume this).
    """
    return _system_account(
        session,
        workspace_id,
        type=AccountType.ASSET,
        subtype=AccountSubtype.SUSPENSE,
        label=suspense_label(currency),
        currency=currency,
    )


def transfer_clearing_account(session: Session, workspace_id: uuid.UUID, currency: str) -> Account:
    """Clearing account for confirmed internal transfers (one per currency).

    Each leg of a confirmed transfer is booked against it on the leg's own date, so the two
    legs net to zero here; it is never income, consumption or a holding.
    """
    return _system_account(
        session,
        workspace_id,
        type=AccountType.ASSET,
        subtype=AccountSubtype.TRANSFER_CLEARING,
        label=transfer_clearing_label(currency),
        currency=currency,
    )


def post_opening_balance(
    session: Session,
    workspace_id: uuid.UUID,
    account: Account,
    *,
    balance: object,
    effective_date: date,
    fx_rate_id: uuid.UUID | None = None,
    actor: str = "owner",
    idempotency_key: str | None = None,
) -> JournalEntry:
    """Book an opening balance against Opening equity (never income).

    ``balance`` uses the account's natural sign: positive = money held (asset) or owed
    (liability). Idempotent per account (default key ``opening:<account_id>``).
    """
    draft = opening_balance_draft(
        session,
        workspace_id,
        account,
        balance=balance,
        effective_date=effective_date,
        fx_rate_id=fx_rate_id,
        idempotency_key=idempotency_key or f"opening:{account.id}",
    )
    return post_entry(session, workspace_id, draft, actor=actor).entry


def opening_balance_draft(
    session: Session,
    workspace_id: uuid.UUID,
    account: Account,
    *,
    balance: object,
    effective_date: date,
    fx_rate_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
) -> DraftEntry:
    """Validated (unposted) opening balance entry; see :func:`post_opening_balance`."""
    if account.type not in (AccountType.ASSET, AccountType.LIABILITY):
        raise LedgerError(
            "opening_balance_not_allowed",
            "Opening balances apply to asset and liability accounts.",
            field="opening_balance",
        )
    if account.currency is None or account.subtype == AccountSubtype.BROKER_SECURITY:
        raise LedgerError(
            "opening_balance_not_allowed",
            "Opening balances need a single-currency cash-like account.",
            field="opening_balance",
        )
    try:
        amount = to_storage_money(balance)
    except MoneyError:
        raise LedgerError(
            "invalid_amount", "Opening balance is not a valid decimal.", field="opening_balance"
        ) from None
    if amount == 0:
        raise LedgerError(
            "zero_posting", "Opening balance must be nonzero.", field="opening_balance"
        )
    signed = amount if account.type == AccountType.ASSET else -amount
    equity = opening_equity_account(session, workspace_id)
    draft = DraftEntry(
        effective_date=effective_date,
        type=EntryType.OPENING_BALANCE,
        description="Opening balance",
        idempotency_key=idempotency_key,
        postings=(
            DraftPosting(account.id, signed, account.currency, fx_rate_id=fx_rate_id),
            DraftPosting(equity.id, -signed, account.currency, fx_rate_id=fx_rate_id),
        ),
    )
    return draft
