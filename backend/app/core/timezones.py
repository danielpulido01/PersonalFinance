"""Time zone names accepted from the client (IANA database)."""

from __future__ import annotations

import zoneinfo
from functools import lru_cache
from typing import Annotated, Final

from pydantic import AfterValidator, Field

#: Database entries that are not a place: the host's own zone and "not configured".
_NOT_ZONES: Final = frozenset({"localtime", "Factory"})


@lru_cache(maxsize=1)
def known_time_zones() -> frozenset[str]:
    """Every IANA name (cached: listing them reads the whole database)."""
    return frozenset(zoneinfo.available_timezones()) - _NOT_ZONES


def _check_known(value: str) -> str:
    if value not in known_time_zones():
        raise ValueError("unknown time zone")
    return value


TimeZoneName = Annotated[
    str,
    Field(max_length=64, examples=["America/Costa_Rica"]),
    AfterValidator(_check_known),
]
