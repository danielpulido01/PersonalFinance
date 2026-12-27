"""Synthetic FRED API payloads for respx mocks (not real FRED data; values are made up).

Shapes follow the documented FRED API v1 JSON responses of ``/fred/series`` and
``/fred/series/observations``. Every number here is synthetic.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx2

FAKE_KEY = "synthetic0fred0key0abcdef12345678"  # 32 chars like a real key; not a real key
OTHER_FAKE_KEY = "synthetic0fred0key0zzzzzz99999999"
FRED = "https://api.stlouisfed.org/fred"

# (observation date, value as FRED text) - "." is FRED's missing marker.
Row = tuple[str, str]


def series_payload(
    series_id: str,
    *,
    title: str = "Synthetic Series Title",
    units: str = "Synthetic Units (Index 2000=100)",
    frequency: str = "Monthly",
    last_updated: str = "2026-12-10 07:44:02-06",
) -> dict[str, Any]:
    return {
        "realtime_start": "2026-12-20",
        "realtime_end": "2026-12-20",
        "seriess": [
            {
                "id": series_id,
                "realtime_start": "2026-12-20",
                "realtime_end": "2026-12-20",
                "title": title,
                "observation_start": "2000-01-01",
                "observation_end": "2026-11-01",
                "frequency": frequency,
                "frequency_short": frequency[:1],
                "units": units,
                "units_short": "Synth",
                "seasonal_adjustment": "Not Seasonally Adjusted",
                "seasonal_adjustment_short": "NSA",
                "last_updated": last_updated,
                "popularity": 1,
                "notes": "Synthetic notes for tests.",
            }
        ],
    }


def observations_payload(
    rows: Sequence[Row],
    *,
    realtime: tuple[str, str] = ("2026-12-20", "2026-12-20"),
    count: int | None = None,
    offset: int = 0,
    limit: int = 100000,
) -> dict[str, Any]:
    return {
        "realtime_start": realtime[0],
        "realtime_end": realtime[1],
        "observation_start": "1776-07-04",
        "observation_end": "9999-12-31",
        "units": "lin",
        "output_type": 1,
        "file_type": "json",
        "order_by": "observation_date",
        "sort_order": "asc",
        "count": len(rows) if count is None else count,
        "offset": offset,
        "limit": limit,
        "observations": [
            {"realtime_start": realtime[0], "realtime_end": realtime[1], "date": d, "value": v}
            for d, v in rows
        ],
    }


def vintage_observations_payload(
    rows: Sequence[tuple[str, str, str, str]],
) -> dict[str, Any]:
    """ALFRED-style rows: (realtime_start, realtime_end, date, value)."""
    return {
        "count": len(rows),
        "offset": 0,
        "limit": 100000,
        "observations": [
            {"realtime_start": rs, "realtime_end": re_, "date": d, "value": v}
            for rs, re_, d, v in rows
        ],
    }


def bad_key_response() -> httpx2.Response:
    # FRED answers an unregistered key with HTTP 400 and this kind of message.
    return httpx2.Response(
        400,
        json={
            "error_code": 400,
            "error_message": "Bad Request.  The value for variable api_key is not registered."
            "  Read https://fred.stlouisfed.org/docs/api/api_key.html for more information.",
        },
    )


def not_found_response() -> httpx2.Response:
    return httpx2.Response(
        400,
        json={"error_code": 400, "error_message": "Bad Request.  The series does not exist."},
    )


def rate_limited_response(retry_after: str = "3") -> httpx2.Response:
    return httpx2.Response(
        429,
        headers={"Retry-After": retry_after},
        json={"error_code": 429, "error_message": "Too Many Requests.  Exceeded Rate Limit"},
    )
