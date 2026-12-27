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

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion.contracts import (
    BrokerCashEvent,
    BrokerTradeEvent,
    CorporateActionEvent,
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
from app.ledger.models import Account

BROKER_FINGERPRINT_VERSION: Final = "brk1"
TRADE_NAMESPACE: Final = "ibkr_trade"
CASH_NAMESPACE: Final = "ibkr_cash"
CORPORATE_ACTION_NAMESPACE: Final = "ibkr_corporate_action"
BROKER_NAMESPACES: Final = (TRADE_NAMESPACE, CASH_NAMESPACE, CORPORATE_ACTION_NAMESPACE)
CROSS_SECTION_OVERLAP: Final = "cross_section_overlap"

BrokerEvent = BrokerTradeEvent | BrokerCashEvent | CorporateActionEvent


def namespace_for(event: BrokerEvent) -> str:
    if isinstance(event, BrokerTradeEvent):
        return TRADE_NAMESPACE
    if isinstance(event, BrokerCashEvent):
        return CASH_NAMESPACE
    return CORPORATE_ACTION_NAMESPACE


def event_date_of(event: BrokerEvent) -> str:
    if isinstance(event, BrokerTradeEvent):
        return event.trade_date.isoformat()
    if isinstance(event, BrokerCashEvent):
        return event.booked_date.isoformat()
    return event.report_date.isoformat()


def broker_fingerprint(event: BrokerEvent) -> str:
    """Content fingerprint (no IDs, no row number): what a double report would share."""
    kind: str
    amount: Decimal | None
    qty: Decimal | None
    ccy: str | None
    if isinstance(event, BrokerTradeEvent):
        kind, amount, qty, ccy = event.side, event.proceeds, event.quantity, event.currency
    elif isinstance(event, BrokerCashEvent):
        kind, amount, qty, ccy = event.kind, event.amount, None, event.currency
    else:
        kind, amount, qty, ccy = event.action_type, event.amount, event.quantity, event.currency
    payload = [
        BROKER_FINGERPRINT_VERSION,
        event.account_alias,
        namespace_for(event),
        kind,
        event_date_of(event),
        canonical_amount(amount) if amount is not None else None,
        ccy,
        event.instrument_key,
        canonical_amount(qty) if qty is not None else None,
    ]
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def is_broker_event(event: TypedEvent) -> bool:
    return isinstance(event, BrokerTradeEvent | BrokerCashEvent | CorporateActionEvent)


def event_from_row(row: StagedRow) -> BrokerEvent:
    payload = row.normalized["broker"]
    if payload["event_type"] == "broker_trade":
        return BrokerTradeEvent.model_validate(payload)
    if payload["event_type"] == "broker_cash":
        return BrokerCashEvent.model_validate(payload)
    return CorporateActionEvent.model_validate(payload)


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
    issues = batch.counters.get("broker", {}).get("issues", [])
    return frozenset(
        n for i in issues if i.get("code") == CROSS_SECTION_OVERLAP for n in i["row_numbers"]
    )


def classify_broker_staged(
    session: Session, batch: ImportBatch, rows: Sequence[StagedRow]
) -> dict[int, tuple[StagedRowStatus, dict[str, Any] | None]]:
    """Fresh classification of the batch's non-invalid broker rows."""
    targets = [_identity(r) for r in rows if r.status != StagedRowStatus.INVALID and r.fingerprint]
    by_id, by_fp = _existing(session, batch.workspace_id, targets)
    result = classify_broker_rows(
        targets,
        existing_ids=by_id,
        existing_fingerprints=by_fp,
        overlap_rows=overlap_rows_of(batch),
    )
    return {c.row_number: (c.status, c.as_json()) for c in result}


# --------------------------------------------------------------------------- staged rows


def trade_description(side: str, quantity: Decimal, instrument_key: str) -> str:
    """Broker trades carry no text of their own; the review shows this summary."""
    return f"{side.upper()} {quantity} {instrument_key}"


def _fields(event: BrokerEvent) -> dict[str, Any]:
    amount: Decimal | None
    currency: str | None
    if isinstance(event, BrokerTradeEvent):
        amount, currency = event.proceeds, event.currency
        description = trade_description(event.side, event.quantity, event.instrument_key)
    elif isinstance(event, BrokerCashEvent):
        amount, currency, description = event.amount, event.currency, event.description
    else:
        amount, currency, description = event.amount, event.currency, event.description
    return {
        "event_type": event.event_type,
        "booked_date": event_date_of(event),
        "value_date": None,
        "amount": str(amount) if amount is not None else None,
        "currency": currency,
        "description": description,
        "original_description": description,
        "reference": None,
        "external_id": event.external_id,
        "namespace": namespace_for(event),
        "account_alias": event.account_alias,
        "broker": event.model_dump(mode="json"),
    }


def broker_snapshot(result: ImportResult, required_sections: Sequence[str]) -> dict[str, Any]:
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
    return {
        "sections_reported": sorted(present),
        "accounts": [a.model_dump(mode="json") for a in result.accounts],
        "instruments": [i.model_dump(mode="json") for i in result.instruments],
        "positions": [p.model_dump(mode="json") for p in result.position_snapshots],
        "balances": [b.model_dump(mode="json") for b in result.balance_snapshots],
        "issues": [i.model_dump(mode="json") for i in result.issues],
        "period_start": _iso(result.manifest.reported_period_start),
        "period_end": _iso(result.manifest.reported_period_end),
    }


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def staged_broker_rows(batch: ImportBatch, result: ImportResult, blob_ref: str) -> list[StagedRow]:
    rows: dict[int, StagedRow] = {}
    for err in result.row_errors:
        detail = {"code": err.code.value, "column": err.column, "section": err.section}
        row = rows.get(err.row_number)
        if row is None:
            rows[err.row_number] = StagedRow(
                workspace_id=batch.workspace_id,
                batch_id=batch.id,
                row_number=err.row_number,
                raw_payload_ref=f"{blob_ref}#row={err.row_number}",
                normalized={"errors": [detail]},
                status=StagedRowStatus.INVALID,
                error_code=err.code.value,
            )
        else:
            row.normalized = {"errors": [*row.normalized.get("errors", []), detail]}
    for event in result.typed_events:
        if event.row_number in rows:
            continue
        if not isinstance(event, BrokerTradeEvent | BrokerCashEvent | CorporateActionEvent):
            rows[event.row_number] = StagedRow(
                workspace_id=batch.workspace_id,
                batch_id=batch.id,
                row_number=event.row_number,
                raw_payload_ref=f"{blob_ref}#row={event.row_number}",
                normalized={"errors": [{"code": "unsupported_event_type", "column": None}]},
                status=StagedRowStatus.INVALID,
                error_code="unsupported_event_type",
            )
            continue
        rows[event.row_number] = StagedRow(
            workspace_id=batch.workspace_id,
            batch_id=batch.id,
            row_number=event.row_number,
            raw_payload_ref=f"{blob_ref}#row={event.row_number}",
            normalized=_fields(event),
            fingerprint=broker_fingerprint(event),
            external_id=event.external_id,
            status=StagedRowStatus.PENDING,
        )
    return [rows[n] for n in sorted(rows)]


def apply_broker_classification(
    rows: Sequence[StagedRow],
    fresh: dict[int, tuple[StagedRowStatus, dict[str, Any] | None]],
) -> bool:
    """Write classification into pending/classifiable rows; True if a reviewed row changed."""
    classifiable = {
        StagedRowStatus.PENDING,
        StagedRowStatus.VALID,
        StagedRowStatus.DUPLICATE,
        StagedRowStatus.DUPLICATE_CANDIDATE,
    }
    changed = False
    for row in rows:
        if row.row_number not in fresh or row.status not in classifiable:
            continue
        status, dup = fresh[row.row_number]
        normalized = dict(row.normalized)
        if row.status != status or normalized.get("duplicate") != dup:
            changed = changed or row.status != StagedRowStatus.PENDING
            row.status = status
            normalized["duplicate"] = dup
            row.normalized = normalized
    return changed
