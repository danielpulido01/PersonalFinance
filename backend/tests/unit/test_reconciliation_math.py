"""Pure statement reconciliation arithmetic (SYNTHETIC amounts only)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.ingestion.enums import ReconciliationStatus
from app.ingestion.reconciliation_math import RowAmount, ledger_signed_balance, reconcile_statement
from app.ledger.enums import AccountType

D = date(2026, 3, 2)


def rows(*items: tuple[str | None, str]) -> list[RowAmount]:
    return [
        RowAmount(i, status, D, Decimal(a) if a is not None else None)
        for i, (a, status) in enumerate(items, start=1)
    ]


def test_ledger_sign_of_statement_balances() -> None:
    assert ledger_signed_balance(AccountType.ASSET, Decimal("10")) == Decimal("10")
    assert ledger_signed_balance(AccountType.LIABILITY, Decimal("400")) == Decimal("-400")


def test_reconciled_including_fees_and_interest() -> None:
    r = reconcile_statement(
        opening=Decimal("1000.00"),
        closing=Decimal("874.92"),
        rows=rows(("-120.50", "posted"), ("-5.00", "posted"), ("0.42", "posted")),
        approved=True,
        ledger_closing=Decimal("874.92"),
    )
    assert r.status is ReconciliationStatus.RECONCILED
    assert r.difference == 0 and r.ledger_difference == 0
    assert r.expected_closing == Decimal("874.92")


def test_card_statement_in_ledger_sign() -> None:
    # Owed 300 -> purchases 100 -> payment 250 -> owed 150 (liability credit-negative).
    r = reconcile_statement(
        opening=Decimal("-300"),
        closing=Decimal("-150"),
        rows=rows(("-100", "posted"), ("250", "posted")),
        approved=True,
    )
    assert r.status is ReconciliationStatus.RECONCILED


def test_discrepancy_with_amount_and_unmatched_rows() -> None:
    r = reconcile_statement(
        opening=Decimal("100"),
        closing=Decimal("70"),
        rows=rows(("-20", "posted"), ("-10", "rejected"), (None, "invalid")),
        approved=True,
    )
    assert r.status is ReconciliationStatus.DISCREPANCY
    assert r.difference == Decimal("-10")
    assert [(u.row_number, u.status) for u in r.unmatched_rows] == [(2, "rejected"), (3, "invalid")]
    assert r.statement_movement is None  # a row without an amount: unknown, not zero


def test_skipped_duplicates_count_as_booked() -> None:
    r = reconcile_statement(
        opening=Decimal("0"),
        closing=Decimal("-30"),
        rows=rows(("-20", "posted"), ("-10", "skipped")),
        approved=True,
    )
    assert r.status is ReconciliationStatus.RECONCILED and not r.unmatched_rows


def test_ledger_mismatch_is_a_discrepancy() -> None:
    r = reconcile_statement(
        opening=Decimal("0"),
        closing=Decimal("-30"),
        rows=rows(("-30", "posted")),
        approved=True,
        ledger_closing=Decimal("-45"),
    )
    assert r.status is ReconciliationStatus.DISCREPANCY
    assert r.difference == 0 and r.ledger_difference == Decimal("15")


def test_missing_balance_is_unverified_never_reconciled() -> None:
    for opening, closing in ((None, Decimal("1")), (Decimal("1"), None), (None, None)):
        r = reconcile_statement(
            opening=opening, closing=closing, rows=rows(("0.5", "posted")), approved=True
        )
        assert r.status is ReconciliationStatus.UNVERIFIED
        assert r.missing_inputs
        assert r.difference is None


def test_preview_before_approval_is_pending() -> None:
    r = reconcile_statement(
        opening=Decimal("10"),
        closing=Decimal("15"),
        rows=rows(("5", "valid")),
        approved=False,
    )
    assert r.status is ReconciliationStatus.PENDING
    assert r.basis == "statement_preview" and r.difference == 0


def test_missing_ledger_anchor_is_unverified_never_reconciled() -> None:
    r = reconcile_statement(
        opening=Decimal("10"),
        closing=Decimal("15"),
        rows=rows(("5", "posted")),
        approved=True,
        ledger_check_missing="opening_anchor",
    )
    assert r.status is ReconciliationStatus.UNVERIFIED  # statement adds up, ledger unchecked
    assert r.missing_inputs == ("opening_anchor",)
    bad = reconcile_statement(
        opening=Decimal("10"),
        closing=Decimal("16"),
        rows=rows(("5", "posted")),
        approved=True,
        ledger_check_missing="opening_anchor",
    )
    assert bad.status is ReconciliationStatus.DISCREPANCY and bad.difference == 1
