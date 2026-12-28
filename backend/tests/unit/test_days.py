"""Carrying values forward over the requested days (``app/core/days.py``)."""

from __future__ import annotations

from datetime import date
from operator import add

from app.core.days import as_of_each_day

DAYS = [date(2026, 1, 5), date(2026, 1, 9), date(2026, 2, 1)]


def test_values_carry_forward_and_a_key_starts_with_its_first_row() -> None:
    rows = [(2, "a", 1), (0, "a", 10), (1, "b", -5), (2, "b", 5)]
    assert as_of_each_day(DAYS, rows, add) == {
        DAYS[0]: {"a": 10},
        DAYS[1]: {"a": 10, "b": -5},
        DAYS[2]: {"a": 11, "b": 0},
    }


def test_combine_gets_the_earlier_value_first() -> None:
    rows = [(1, "a", "later"), (0, "a", "earlier")]
    found = as_of_each_day(DAYS, rows, lambda earlier, later: f"{earlier}<{later}")
    assert found[DAYS[0]] == {"a": "earlier"}
    assert found[DAYS[2]] == {"a": "earlier<later"}


def test_without_rows_every_day_is_empty() -> None:
    assert as_of_each_day(DAYS, [], add) == {day: {} for day in DAYS}
    assert as_of_each_day([], [], add) == {}
