"""Read values as of several days with one query (used for reports that value many dates).

The rows are grouped by *day index*: a row counts from the first requested day on or after its
own date. :func:`as_of_each_day` then carries the groups forward, so each day gets what one
query with ``date <= day`` would return.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Sequence
from datetime import date, timedelta

from sqlalchemy import ARRAY, ColumnElement, Date, Integer, func, literal
from sqlalchemy.orm import InstrumentedAttribute


def day_index(column: InstrumentedAttribute[date], days: Sequence[date]) -> ColumnElement[int]:
    """Position in the sorted ``days`` of the first day on or after ``column``.

    Rows after the last day get ``len(days)``: filter them out.
    """
    upper = literal([day + timedelta(days=1) for day in days], ARRAY(Date))
    return func.width_bucket(column, upper, type_=Integer)


def as_of_each_day[K: Hashable, V](
    days: Sequence[date],
    rows: Iterable[tuple[int, K, V]],
    combine: Callable[[V, V], V],
) -> dict[date, dict[K, V]]:
    """Values per key at the end of each day, from ``(day index, key, value)`` rows.

    ``combine(earlier, later)`` adds up movements or picks the later observation. A key without
    a row up to a day is left out of that day.
    """
    by_index: dict[int, list[tuple[K, V]]] = {}
    for index, key, value in rows:
        by_index.setdefault(index, []).append((key, value))
    current: dict[K, V] = {}
    out: dict[date, dict[K, V]] = {}
    for index, day in enumerate(days):
        for key, value in by_index.get(index, ()):
            current[key] = combine(current[key], value) if key in current else value
        out[day] = dict(current)
    return out
