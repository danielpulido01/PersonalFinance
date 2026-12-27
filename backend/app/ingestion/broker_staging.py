"""Staging of broker (IBKR Activity Flex) imports: staged rows + duplicate classification.

The IBKR adapter (WI-13) already drops records that repeat a transaction/trade ID inside one
report and flags cross-section overlaps (e.g. a deposit reported twice under different IDs,
revealed by the CashReport totals). Staging turns every typed broker event into one
``staged_row`` and classifies it (pure :func:`classify_broker_rows`):

* ``duplicate``: the stable ID ``(account alias, namespace, external id)`` was already imported
  (overlapping reports / re-imports), or repeats inside the file. Skipped by default.
* ``duplicate_candidate``: a cash movement the adapter flagged as a cross-section overlap whose
  content fingerprint equals an earlier movement of the same report; or an event without ID
  whose fingerprint matches an existing event. The owner decides (never auto-collapsed).
* ``valid`` otherwise. Corporate actions are staged as ``valid`` but are never posted.

Report-level facts that are not ledger events (accounts, instruments, positions, cash
balances, adapter issues) are kept as normalized JSON in ``import_batch.counters["broker"]``
for the approval step (:mod:`app.portfolio.broker_import`); raw text never enters the DB.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion.contracts import (
    BROKER_NAMESPACES,
    CASH_NAMESPACE,
    BrokerEvent,
    BrokerReport,
    BrokerTradeEvent,
    CashTransactionEvent,
    ImportResult,
    TypedEvent,
)
from app.ingestion.dedup import (
    EXTERNAL_ID_MATCH,
    EXTERNAL_ID_REPEATED_IN_FILE,
    FINGERPRINT_MATCH,
)
from app.ingestion.enums import StagedRowStatus
from app.ingestion.fingerprint import canonical_amount
from app.ingestion.models import ImportBatch, SourceEvent, StagedRow
from app.ingestion.review import EventRow, RowClassification, build_staged_rows
from app.ledger.models import Account

BROKER_FINGERPRINT_VERSION: Final = "brk1"
CROSS_SECTION_OVERLAP: Final = "cross_section_overlap"

_EVENT: Final[TypeAdapter[BrokerEvent]] = TypeAdapter(BrokerEvent)


def broker_fingerprint(event: BrokerEvent) -> str:
    """Content fingerprint (no IDs, no row number): what a double report would share."""
    amount, units = event.cash_amount, event.units
    payload = [
        BROKER_FINGERPRINT_VERSION,
        event.account_alias,
        event.namespace,
        event.kind_code,
        event.event_date.isoformat(),
        canonical_amount(amount) if amount is not None else None,
        event.currency,
        event.instrument_key,
        canonical_amount(units) if units is not None else None,
    ]
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def event_from_row(row: StagedRow) -> BrokerEvent:
    return _EVENT.validate_python(row.normalized["broker"])


# --------------------------------------------------------------------------- classification


@dataclass(frozen=True)
class BrokerRowIdentity:
    row_number: int
    alias: str
    namespace: str
    external_id: str | None
    fingerprint: str


@dataclass(frozen=True)
class BrokerClassification:
    row_number: int
    status: StagedRowStatus
    reason: str | None = None
    matched_source_event_id: uuid.UUID | None = None
    matched_row_number: int | None = None

    def as_json(self) -> dict[str, Any] | None:
        if self.reason is None:
            return None
        return {
            "reason": self.reason,
            "matched_source_event_id": (
                str(self.matched_source_event_id) if self.matched_source_event_id else None
            ),
            "matched_row_number": self.matched_row_number,
        }


def classify_broker_rows(
    rows: Sequence[BrokerRowIdentity],
    *,
    existing_ids: dict[tuple[str, str, str], uuid.UUID],
    existing_fingerprints: dict[tuple[str, str], uuid.UUID],
    overlap_rows: frozenset[int],
) -> list[BrokerClassification]:
    """Classify rows in file order (see module docstring)."""
    seen_ids: set[tuple[str, str, str]] = set()
    first_by_fp: dict[tuple[str, str], int] = {}
    out: list[BrokerClassification] = []
    for row in sorted(rows, key=lambda r: r.row_number):
        fp_key = (row.alias, row.fingerprint)
        earlier = first_by_fp.get(fp_key)
        first_by_fp.setdefault(fp_key, row.row_number)
        if row.external_id is not None:
            key = (row.alias, row.namespace, row.external_id)
            if key in seen_ids:
                out.append(
                    BrokerClassification(
                        row.row_number, StagedRowStatus.DUPLICATE, EXTERNAL_ID_REPEATED_IN_FILE
                    )
                )
                continue
            seen_ids.add(key)
            match = existing_ids.get(key)
            if match is not None:
                out.append(
                    BrokerClassification(
                        row.row_number, StagedRowStatus.DUPLICATE, EXTERNAL_ID_MATCH, match
                    )
                )
                continue
        if (
            row.namespace == CASH_NAMESPACE
            and row.row_number in overlap_rows
            and earlier is not None
        ):
            out.append(
                BrokerClassification(
                    row.row_number,
                    StagedRowStatus.DUPLICATE_CANDIDATE,
                    CROSS_SECTION_OVERLAP,
                    matched_row_number=earlier,
                )
            )
            continue
        if row.external_id is None and fp_key in existing_fingerprints:
            out.append(
                BrokerClassification(
                    row.row_number,
                    StagedRowStatus.DUPLICATE_CANDIDATE,
                    FINGERPRINT_MATCH,
                    existing_fingerprints[fp_key],
                )
            )
            continue
        out.append(BrokerClassification(row.row_number, StagedRowStatus.VALID))
    return out


def _identity(row: StagedRow) -> BrokerRowIdentity:
    n = row.normalized
    return BrokerRowIdentity(
        row_number=row.row_number,
        alias=n["account_alias"],
        namespace=n["namespace"],
        external_id=row.external_id,
        fingerprint=row.fingerprint or "",
    )


def _existing(
    session: Session, workspace_id: uuid.UUID, identities: Iterable[BrokerRowIdentity]
) -> tuple[dict[tuple[str, str, str], uuid.UUID], dict[tuple[str, str], uuid.UUID]]:
    idents = list(identities)
    aliases = sorted({i.alias for i in idents})
    if not aliases:
        return {}, {}
    rows = session.execute(
        select(
            SourceEvent.id,
            Account.institution_alias,
            SourceEvent.source_namespace,
            SourceEvent.external_id,
            SourceEvent.row_fingerprint,
        )
        .join(
            Account,
            (Account.workspace_id == SourceEvent.workspace_id)
            & (Account.id == SourceEvent.account_id),
        )
        .where(
            SourceEvent.workspace_id == workspace_id,
            Account.institution_alias.in_(aliases),
            SourceEvent.source_namespace.in_(BROKER_NAMESPACES),
        )
    )
    by_id: dict[tuple[str, str, str], uuid.UUID] = {}
    by_fp: dict[tuple[str, str], uuid.UUID] = {}
    for r in rows:
        alias = r.institution_alias or ""
        if r.external_id is not None:
            by_id[(alias, r.source_namespace, r.external_id)] = r.id
        by_fp.setdefault((alias, r.row_fingerprint), r.id)
    return by_id, by_fp


def overlap_rows_of(batch: ImportBatch) -> frozenset[int]:
    issues = stored_report(batch).issues
    return frozenset(n for i in issues if i.code == CROSS_SECTION_OVERLAP for n in i.row_numbers)


def classify_broker_staged(
    session: Session, batch: ImportBatch, rows: Sequence[StagedRow]
) -> dict[int, RowClassification]:
    """Fresh classification of the batch's non-invalid broker rows."""
    targets = [_identity(r) for r in rows if r.status != StagedRowStatus.INVALID and r.fingerprint]
    by_id, by_fp = _existing(session, batch.workspace_id, targets)
    result = classify_broker_rows(
        targets,
        existing_ids=by_id,
        existing_fingerprints=by_fp,
        overlap_rows=overlap_rows_of(batch),
    )
    return {c.row_number: RowClassification(c.status, c.as_json()) for c in result}


# --------------------------------------------------------------------------- staged rows


def trade_description(side: str, quantity: Decimal, instrument_key: str) -> str:
    """Broker trades carry no text of their own; the review shows this summary."""
    return f"{side.upper()} {quantity} {instrument_key}"


def _fields(event: BrokerEvent) -> dict[str, Any]:
    amount = event.cash_amount
    if isinstance(event, BrokerTradeEvent):
        description = trade_description(event.side, event.quantity, event.instrument_key)
    else:
        description = event.description
    return {
        "event_type": event.event_type,
        "booked_date": event.event_date.isoformat(),
        "value_date": None,
        "amount": str(amount) if amount is not None else None,
        "currency": event.currency,
        "description": description,
        "original_description": description,
        "reference": None,
        "external_id": event.external_id,
        "namespace": event.namespace,
        "account_alias": event.account_alias,
        "broker": event.model_dump(mode="json"),
    }


def broker_report(result: ImportResult, required_sections: Sequence[str]) -> BrokerReport:
    """Report-level facts kept for approval (normalized; no raw text).

    ``sections_reported``: sections known to be present (required by the profile, so the
    adapter rejected files without them, or non-empty). An optional section that yields no
    records may be absent, so its checks stay unverified.
    """
    present = set(required_sections)
    if result.position_snapshots:
        present.add("OpenPositions")
    if result.balance_snapshots:
        present.add("CashReport")
    return BrokerReport(
        sections_reported=tuple(sorted(present)),
        accounts=result.accounts,
        instruments=result.instruments,
        positions=result.position_snapshots,
        balances=result.balance_snapshots,
        issues=result.issues,
        period_start=result.manifest.reported_period_start,
        period_end=result.manifest.reported_period_end,
    )


def stored_report(batch: ImportBatch) -> BrokerReport:
    """The report facts of a broker batch, as stored by the parse."""
    return BrokerReport.model_validate(batch.counters["broker"])


def _event_row(event: TypedEvent) -> EventRow | None:
    if isinstance(event, CashTransactionEvent):
        return None
    return EventRow(_fields(event), broker_fingerprint(event), event.external_id)


def staged_broker_rows(batch: ImportBatch, result: ImportResult, blob_ref: str) -> list[StagedRow]:
    return build_staged_rows(batch, result, blob_ref, _event_row)
