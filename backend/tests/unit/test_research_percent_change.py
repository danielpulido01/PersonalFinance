"""One percent-change definition for the macro API and the assistant (synthetic values)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.research.assistant.calculations import CalculationBook
from app.research.assistant.schemas import Evidence
from app.research.fred.analytics import yoy_pct_change


def _evidence(source_id: str, value: str) -> Evidence:
    return Evidence(
        source_id=source_id,
        kind="macro_observation",
        title="Synthetic spread",
        source_url="https://fred.stlouisfed.org/series/SYNSPREAD",
        value=Decimal(value),
        unit="Percent",
    )


@pytest.mark.parametrize(
    ("earlier", "later", "expected"),
    [
        ("-2", "-1", "50"),  # less negative: up
        ("-1", "-2", "-100"),  # more negative: down
        ("-1", "1", "200"),  # crosses zero upwards
        ("1", "-1", "-200"),
        ("200", "210", "5"),
        ("-2", "-2", "0"),
        ("0", "5", None),  # zero base: unknown, never zero
    ],
)
def test_macro_and_assistant_agree(earlier: str, later: str, expected: str | None) -> None:
    want = None if expected is None else Decimal(expected)
    day = date(2024, 1, 1)
    macro = yoy_pct_change([(date(2023, 1, 1), Decimal(earlier)), (day, Decimal(later))])
    calc = CalculationBook().percent_change(
        _evidence("S1", earlier), _evidence("S2", later), "synthetic spread"
    )
    assert macro[day] == want
    assert (calc.result if calc else None) == want
