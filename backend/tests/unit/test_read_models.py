"""Every ``ReadModel`` maps a real source object, field by field. SYNTHETIC values.

mypy does not check the field names of ``from_attributes``, so these cases do: all values of a case
are different and set, so a missing, renamed or swapped field shows up.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.api.accounts import AccountCreated, AccountRead
from app.api.categories import RuleRead
from app.api.imports import DuplicateRead, ImportReconciliationRead
from app.api.jobs import JobRead
from app.api.portfolio import ComparisonRead, ValuationItemRead
from app.api.portfolio_performance import (
    AllocationItemRead,
    DietzRead,
    DisposalRead,
    ExcludedLineRead,
    PerformanceMetricRead,
    RealizedRead,
    SubPeriodRead,
    TwrRead,
    UnrealizedItemRead,
    UnrealizedRead,
)
from app.api.reconciliation import (
    CheckpointRead,
    ReconciliationRead,
    StatementReconciliationRead,
    UnmatchedRowRead,
)
from app.api.research import AnnualValueRead, FactVersionRead, SyncResponse, WatchlistItem
from app.api.research_filings import IndexResultRead
from app.api.research_macro import MacroSeriesRead
from app.api.transaction_review import CategorizeRead, FeedbackRead
from app.api.transactions import PostingRead
from app.api.transfers import TransferLegRead
from app.core.read_model import ReadModel
from app.ingestion.account_reconciliation import Checkpoint
from app.ingestion.queries import Duplicate
from app.ingestion.reconciliation_math import StatementReconciliation, UnmatchedRow
from app.intelligence.categorization.categorizing import CategorizeResult
from app.intelligence.models import CategoryFeedback, CategoryRule
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.ledger.enums import AccountStatus, AccountType
from app.ledger.models import Account, Posting
from app.ledger.transfers import LegDetail
from app.portfolio.analytics.allocation import AllocationItem, ExcludedLine
from app.portfolio.analytics.fifo import Disposal, UnrealizedItem, UnrealizedSummary
from app.portfolio.analytics.returns import DietzResult, Metric, SubPeriod, TwrResult
from app.portfolio.models import ValuationItem
from app.portfolio.valuation import Comparison
from app.research.edgar.metrics import AnnualValue, FactVersion, ValueStatus
from app.research.edgar.service import SyncReport, WatchlistEntry
from app.research.filings.service import IndexResult
from app.research.models import MacroSeries
from app.sources.enums import ReconciliationStatus, StagedRowStatus


def _id(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def _s(n: int) -> str:
    return str(_id(n))


def _at(day: int) -> datetime:
    return datetime(2026, 5, day, 12, tzinfo=UTC)


def _fact(n: int) -> FactVersion:
    return FactVersion(
        value=Decimal(100 + n),
        tag=f"SyntheticTag{n}",
        accession=f"0000990001-26-00000{n}",
        form="10-K",
        filed=date(2026, 2, n),
        fact_id=f"fact-{n}",
        source_url=f"https://example.test/{n}.htm",
    )


def _fact_json(n: int) -> dict[str, Any]:
    return {
        "value": str(100 + n),
        "tag": f"SyntheticTag{n}",
        "accession": f"0000990001-26-00000{n}",
        "form": "10-K",
        "filed": f"2026-02-0{n}",
        "fact_id": f"fact-{n}",
        "filing_url": f"https://example.test/{n}.htm",
    }


SUBPERIOD = SubPeriod(
    start=date(2026, 4, 1),
    end=date(2026, 4, 30),
    start_value=Decimal("100.00"),
    end_value=Decimal("110.00"),
    flow_at_end=Decimal("7.00"),
    period_return=Decimal("0.1"),
    cumulative_return=Decimal("0.21"),
)
SUBPERIOD_JSON = {
    "start": "2026-04-01",
    "end": "2026-04-30",
    "start_value": "100.00",
    "end_value": "110.00",
    "flow_at_end": "7.00",
    "period_return": "0.1",
    "cumulative_return": "0.21",
}
UNREALIZED = UnrealizedItem(
    account_id=_id(1),
    instrument_id=_id(2),
    symbol="SYNW",
    quantity=Decimal(6),
    lot_quantity=Decimal(5),
    market_value=Decimal("75.00"),
    basis=Decimal("60.00"),
    unrealized=Decimal("15.00"),
    reason="why",
)
UNREALIZED_JSON = {
    "account_id": _s(1),
    "instrument_id": _s(2),
    "symbol": "SYNW",
    "quantity": "6",
    "lot_quantity": "5",
    "market_value": "75.00",
    "basis": "60.00",
    "unrealized": "15.00",
    "reason": "why",
}

UNMATCHED = UnmatchedRow(
    row_number=7, status="invalid", booked_date=date(2026, 5, 3), amount=Decimal("-4.50")
)
UNMATCHED_JSON = {
    "row_number": 7,
    "status": "invalid",
    "booked_date": "2026-05-03",
    "amount": "-4.50",
}

CASES: list[tuple[type[ReadModel], object, dict[str, Any]]] = [
    (
        JobRead,
        Job(
            id=_id(1),
            workspace_id=_id(2),
            job_type="import.parse",
            state=JobState.FAILED,
            attempts=2,
            max_attempts=5,
            next_run_at=_at(1),
            error_code="synthetic_error",
            created_at=_at(2),
            finished_at=_at(3),
        ),
        {
            "id": _s(1),
            "job_type": "import.parse",
            "state": "failed",
            "attempts": 2,
            "max_attempts": 5,
            "next_run_at": "2026-05-01T12:00:00Z",
            "error_code": "synthetic_error",
            "created_at": "2026-05-02T12:00:00Z",
            "finished_at": "2026-05-03T12:00:00Z",
        },
    ),
    (
        AccountRead,
        Account(
            id=_id(1),
            workspace_id=_id(2),
            label="Synthetic checking",
            institution_alias="Synthetic bank",
            type=AccountType.LIABILITY,
            subtype="credit_card",
            currency="CRC",
            status=AccountStatus.CLOSED,
            created_at=_at(1),
        ),
        {
            "id": _s(1),
            "label": "Synthetic checking",
            "institution_alias": "Synthetic bank",
            "type": "liability",
            "subtype": "credit_card",
            "currency": "CRC",
            "status": "closed",
            "created_at": "2026-05-01T12:00:00Z",
        },
    ),
    (
        PostingRead,
        Posting(
            id=_id(1),
            workspace_id=_id(2),
            entry_id=_id(3),
            account_id=_id(4),
            category_id=_id(5),
            signed_amount_native=Decimal("500.00"),
            currency="CRC",
            signed_amount_book=Decimal("1.00"),
            book_currency="USD",
            rate_used=Decimal("0.002"),
            fx_rate_id=_id(6),
            instrument_id=_id(7),
            signed_quantity=Decimal("3.5"),
        ),
        {
            "id": _s(1),
            "account_id": _s(4),
            "category_id": _s(5),
            "signed_amount_native": "500.00",
            "currency": "CRC",
            "signed_amount_book": "1.00",
            "book_currency": "USD",
            "rate_used": "0.002",
            "fx_rate_id": _s(6),
            "instrument_id": _s(7),
            "signed_quantity": "3.5",
        },
    ),
    (UnmatchedRowRead, UNMATCHED, UNMATCHED_JSON),
    (
        ReconciliationRead,
        StatementReconciliation(
            status=ReconciliationStatus.DISCREPANCY,
            basis="booked",
            period_start=date(2026, 4, 1),
            period_end=date(2026, 4, 30),
            opening_balance=Decimal("100.00"),
            closing_balance=Decimal("160.00"),
            statement_movement=Decimal("60.00"),
            booked_movement=Decimal("55.00"),
            expected_closing=Decimal("155.00"),
            difference=Decimal("5.00"),
            ledger_closing=Decimal("158.00"),
            ledger_difference=Decimal("2.00"),
            unmatched_rows=(UNMATCHED,),
            missing_inputs=("synthetic_input",),
        ),
        {
            "status": "discrepancy",
            "basis": "booked",
            "period_start": "2026-04-01",
            "period_end": "2026-04-30",
            "opening_balance": "100.00",
            "closing_balance": "160.00",
            "statement_movement": "60.00",
            "booked_movement": "55.00",
            "expected_closing": "155.00",
            "difference": "5.00",
            "ledger_closing": "158.00",
            "ledger_difference": "2.00",
            "unmatched_rows": [UNMATCHED_JSON],
            "missing_inputs": ["synthetic_input"],
        },
    ),
    (
        CheckpointRead,
        Checkpoint(
            snapshot_id=_id(1),
            as_of_date=date(2026, 4, 30),
            kind="closing",
            source_file_id=_id(2),
            statement_balance=Decimal("160.00"),
            ledger_balance=Decimal("158.00"),
            difference=Decimal("2.00"),
            status=ReconciliationStatus.DISCREPANCY,
        ),
        {
            "snapshot_id": _s(1),
            "as_of_date": "2026-04-30",
            "kind": "closing",
            "source_file_id": _s(2),
            "statement_balance": "160.00",
            "ledger_balance": "158.00",
            "difference": "2.00",
            "status": "discrepancy",
        },
    ),
    (
        RuleRead,
        CategoryRule(
            id=_id(1),
            workspace_id=_id(2),
            name="Synthetic rule",
            category_id=_id(3),
            keywords=["FRESH", "MARKET"],
            priority=40,
            match_mode="all",
            account_subtype="checking",
            direction="outflow",
            active=False,
            version=6,
            created_at=_at(1),
            updated_at=_at(2),
        ),
        {
            "id": _s(1),
            "name": "Synthetic rule",
            "category_id": _s(3),
            "keywords": ["FRESH", "MARKET"],
            "priority": 40,
            "match_mode": "all",
            "account_subtype": "checking",
            "direction": "outflow",
            "active": False,
            "version": 6,
            "created_at": "2026-05-01T12:00:00Z",
            "updated_at": "2026-05-02T12:00:00Z",
        },
    ),
    (
        CategorizeRead,
        CategorizeResult(
            event_id=_id(1),
            entry_id=_id(2),
            previous_entry_id=_id(3),
            category_id=_id(4),
            method="manual",
            changed=True,
        ),
        {
            "event_id": _s(1),
            "entry_id": _s(2),
            "previous_entry_id": _s(3),
            "category_id": _s(4),
            "method": "manual",
            "changed": True,
        },
    ),
    (
        FeedbackRead,
        CategoryFeedback(
            id=_id(1),
            workspace_id=_id(2),
            event_id=_id(3),
            proposed_category=_id(4),
            user_category=_id(5),
            method="rule_accepted",
            model_version="keywords-v1",
            confidence=Decimal("0.9"),
            reviewed_at=_at(1),
        ),
        {
            "id": _s(1),
            "proposed_category": _s(4),
            "user_category": _s(5),
            "method": "rule_accepted",
            "model_version": "keywords-v1",
            "reviewed_at": "2026-05-01T12:00:00Z",
        },
    ),
    (
        WatchlistItem,
        WatchlistEntry(
            cik="0000990001",
            ticker="SYNW",
            label="core",
            added_at=_at(1),
            name="Synthetic Widgets",
            last_synced_at=_at(2),
        ),
        {
            "cik": "0000990001",
            "ticker": "SYNW",
            "label": "core",
            "added_at": "2026-05-01T12:00:00Z",
            "name": "Synthetic Widgets",
            "last_synced_at": "2026-05-02T12:00:00Z",
        },
    ),
    (
        SyncResponse,
        SyncReport(
            cik="0000990001",
            name="Synthetic Widgets",
            filings_seen=11,
            filings_inserted=10,
            facts_seen=9,
            facts_inserted=8,
            facts_skipped=7,
            facts_other_forms=6,
            facts_duplicate=5,
            companyfacts_available=True,
            older_filing_pages_skipped=4,
            sources=(
                {
                    "url": "https://example.test/synthetic.json",
                    "content_sha256": "ab" * 32,
                    "fetched_at": _at(1),
                    "validated_at": _at(2),
                    "etag": "synthetic-etag",
                    "last_modified": "synthetic-date",
                    "origin": "not_modified",
                },
            ),
        ),
        {
            "cik": "0000990001",
            "name": "Synthetic Widgets",
            "mode": "synchronous",
            "filings_seen": 11,
            "filings_inserted": 10,
            "facts_seen": 9,
            "facts_inserted": 8,
            "facts_skipped": 7,
            "facts_other_forms": 6,
            "facts_duplicate": 5,
            "companyfacts_available": True,
            "older_filing_pages_skipped": 4,
            "sources": [
                {
                    "url": "https://example.test/synthetic.json",
                    "content_sha256": "ab" * 32,
                    "fetched_at": "2026-05-01T12:00:00Z",
                    "validated_at": "2026-05-02T12:00:00Z",
                    "etag": "synthetic-etag",
                    "last_modified": "synthetic-date",
                    "origin": "not_modified",
                }
            ],
        },
    ),
    (FactVersionRead, _fact(1), _fact_json(1)),
    (
        AnnualValueRead,
        AnnualValue(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 31),
            status=ValueStatus.AVAILABLE,
            tag="SyntheticRevenue",
            value=Decimal("120"),
            original=_fact(1),
            latest=_fact(2),
            restated=True,
            versions=(_fact(1), _fact(2)),
            definition_changed=False,
            newer_filing_under_other_tag=True,
            reason="synthetic_reason",
        ),
        {
            "period_start": "2025-01-01",
            "period_end": "2025-12-31",
            "status": "available",
            "tag": "SyntheticRevenue",
            "value": "120",
            "original": _fact_json(1),
            "latest": _fact_json(2),
            "restated": True,
            "definition_changed": False,
            "newer_filing_under_other_tag": True,
            "versions": [_fact_json(1), _fact_json(2)],
            "reason": "synthetic_reason",
        },
    ),
    (
        IndexResultRead,
        IndexResult(
            accession="0000990001-26-000001",
            form="10-K",
            filed_date=date(2026, 2, 3),
            source_url="https://example.test/synthetic.htm",
            status="indexed",
            reason="synthetic_reason",
            revision_id=_id(1),
            content_hash="cd" * 32,
            public_blob_ref="synthetic-ref",
            fetched_at=_at(1),
            origin="network",
            chunk_count=12,
            sections=("Item 1", "Item 7"),
        ),
        {
            "accession": "0000990001-26-000001",
            "form": "10-K",
            "filed_date": "2026-02-03",
            "source_url": "https://example.test/synthetic.htm",
            "status": "indexed",
            "reason": "synthetic_reason",
            "revision_id": _s(1),
            "content_hash": "cd" * 32,
            "public_blob_ref": "synthetic-ref",
            "retrieved_at": "2026-05-01T12:00:00Z",
            "origin": "network",
            "chunk_count": 12,
            "sections": ["Item 1", "Item 7"],
        },
    ),
    (
        MacroSeriesRead,
        MacroSeries(
            series_id="SYNCPI",
            title="Synthetic price index",
            units="Index",
            frequency="Monthly",
            notes="Synthetic notes",
            source_uri="https://example.test/SYNCPI",
            updated_at=_at(1),
        ),
        {
            "series_id": "SYNCPI",
            "title": "Synthetic price index",
            "units": "Index",
            "frequency": "Monthly",
            "notes": "Synthetic notes",
            "source_uri": "https://example.test/SYNCPI",
            "updated_at": "2026-05-01T12:00:00Z",
        },
    ),
    (
        ComparisonRead,
        Comparison(
            status="discrepancy",
            as_of_date=date(2026, 4, 30),
            reported=Decimal(12),
            computed=Decimal(10),
            reason="synthetic_reason",
        ),
        {
            "status": "discrepancy",
            "as_of_date": "2026-04-30",
            "reported": "12",
            "computed": "10",
            "difference": "2",
            "reason": "synthetic_reason",
        },
    ),
    (
        ValuationItemRead,
        ValuationItem(
            id=_id(1),
            workspace_id=_id(2),
            run_id=_id(3),
            account_id=_id(4),
            instrument_id=_id(5),
            native_value=Decimal("500.00"),
            native_currency="CRC",
            rate_id=_id(6),
            price_id=_id(7),
            reporting_value=Decimal("1.00"),
            quality_reason="synthetic_reason",
        ),
        {
            "id": _s(1),
            "account_id": _s(4),
            "instrument_id": _s(5),
            "native_value": "500.00",
            "native_currency": "CRC",
            "rate_id": _s(6),
            "price_id": _s(7),
            "reporting_value": "1.00",
            "quality_reason": "synthetic_reason",
        },
    ),
    (
        PerformanceMetricRead,
        Metric(status="available", value=Decimal("1.5"), method="synthetic", reason="why"),
        {"status": "available", "value": "1.5", "method": "synthetic", "reason": "why"},
    ),
    (SubPeriodRead, SUBPERIOD, SUBPERIOD_JSON),
    (
        TwrRead,
        TwrResult(
            status="available",
            value=Decimal("0.1"),
            method="synthetic",
            reason="why",
            subperiods=(SUBPERIOD,),
            missing_dates=(date(2026, 4, 9),),
        ),
        {
            "status": "available",
            "value": "0.1",
            "method": "synthetic",
            "reason": "why",
            "missing_dates": ["2026-04-09"],
            "subperiods": [SUBPERIOD_JSON],
        },
    ),
    (
        DietzRead,
        DietzResult(
            status="available",
            value=Decimal("0.2"),
            method="synthetic",
            reason="why",
            numerator=Decimal("20.00"),
            denominator=Decimal("100.00"),
            disclosure="Synthetic disclosure",
            is_approximation=False,
        ),
        {
            "status": "available",
            "value": "0.2",
            "method": "synthetic",
            "reason": "why",
            "is_approximation": False,
            "disclosure": "Synthetic disclosure",
            "numerator": "20.00",
            "denominator": "100.00",
        },
    ),
    (
        ExcludedLineRead,
        ExcludedLine(
            kind="security", account_id=_id(1), instrument_id=_id(2), reason="price_missing"
        ),
        {
            "kind": "security",
            "account_id": _s(1),
            "instrument_id": _s(2),
            "reason": "price_missing",
        },
    ),
    (
        AllocationItemRead,
        AllocationItem(
            kind="cash",
            account_id=_id(1),
            instrument_id=_id(2),
            symbol="SYNW",
            native_currency="CRC",
            market_value=Decimal("25.00"),
            weight=Decimal("0.25"),
        ),
        {
            "kind": "cash",
            "account_id": _s(1),
            "instrument_id": _s(2),
            "symbol": "SYNW",
            "native_currency": "CRC",
            "market_value": "25.00",
            "weight": "0.25",
        },
    ),
    (
        DisposalRead,
        Disposal(
            trade_id=_id(1),
            account_id=_id(2),
            instrument_id=_id(3),
            trade_date=date(2026, 4, 5),
            quantity=Decimal(4),
            net_proceeds=Decimal("90.00"),
            allocated_cost=Decimal("60.00"),
            slices=(),
            reason="why",
        ),
        {
            "trade_id": _s(1),
            "account_id": _s(2),
            "instrument_id": _s(3),
            "trade_date": "2026-04-05",
            "quantity": "4",
            "net_proceeds": "90.00",
            "allocated_cost": "60.00",
            "realized": "30.00",
            "reason": "why",
        },
    ),
    (
        DuplicateRead,
        Duplicate(
            row_number=4,
            status=StagedRowStatus.DUPLICATE_CANDIDATE,
            reason="fingerprint_match",
            matched_source_event_id=_id(1),
        ),
        {
            "row_number": 4,
            "status": "duplicate_candidate",
            "reason": "fingerprint_match",
            "matched_source_event_id": _s(1),
        },
    ),
    (
        TransferLegRead,
        LegDetail(
            source_event_id=_id(1),
            account_id=_id(2),
            account_label="Synthetic checking",
            account_subtype="checking",
            booked_date=date(2026, 5, 4),
            amount=Decimal("-25.00"),
            currency="USD",
            description="SYNTHETIC PAYMENT",
            reference="SYN-1",
        ),
        {
            "source_event_id": _s(1),
            "account_id": _s(2),
            "account_label": "Synthetic checking",
            "account_subtype": "checking",
            "booked_date": "2026-05-04",
            "amount": "-25.00",
            "currency": "USD",
            "description": "SYNTHETIC PAYMENT",
            "reference": "SYN-1",
        },
    ),
    (UnrealizedItemRead, UNREALIZED, UNREALIZED_JSON),
    (
        UnrealizedRead,
        UnrealizedSummary(
            status="available",
            value=Decimal("15.00"),
            known_value=Decimal("14.00"),
            items=(UNREALIZED,),
            method="synthetic",
            reason="why",
        ),
        {
            "status": "available",
            "value": "15.00",
            "method": "synthetic",
            "reason": "why",
            "known_value": "14.00",
            "items": [UNREALIZED_JSON],
        },
    ),
]

#: Extend a read model with values from another object; route tests cover them.
BUILT_BY_HAND: set[type[ReadModel]] = {
    AccountCreated,
    ImportReconciliationRead,
    RealizedRead,
    StatementReconciliationRead,
}


@pytest.mark.parametrize(
    ("model", "source", "expected"), CASES, ids=[model.__name__ for model, _, _ in CASES]
)
def test_read_model_maps_its_source(
    model: type[ReadModel], source: object, expected: dict[str, Any]
) -> None:
    assert model.model_validate(source).model_dump(mode="json") == expected


def _subclasses(cls: type[ReadModel]) -> Iterator[type[ReadModel]]:
    for sub in cls.__subclasses__():
        yield sub
        yield from _subclasses(sub)


def test_every_read_model_has_a_case() -> None:
    import app.main  # noqa: F401 - defines every response model

    in_app = {m for m in _subclasses(ReadModel) if m.__module__.startswith("app.")}
    assert in_app == {model for model, _, _ in CASES} | BUILT_BY_HAND
