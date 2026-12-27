"""``/api/v1/research/macro``: sync FRED series and read latest or point-in-time observations.

Public research data only (``research.*``); no private table is read or written. Sync needs the
owner's FRED API key in settings (``WI_FRED_API_KEY``); without it the sync endpoint answers
503 ``fred_disabled`` and reads of already stored data keep working.

Macro data is descriptive public data, not a market prediction.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from typing import Annotated, Any, Literal, Self

import httpx2
from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, model_validator

from app.auth.deps import AppSettings
from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.money import DecimalStr
from app.research.fred.analytics import yoy_pct_change
from app.research.fred.client import FredClient, FredError, normalize_series_id
from app.research.fred.service import (
    fetch_series,
    get_series,
    query_observations,
    store_observations,
    values_by_date,
)
from app.research.models import MacroSeries
from app.research.replay import replay_transport

router = APIRouter(prefix="/research/macro", tags=["research"])

SeriesIdPath = Annotated[
    str, Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.]*$")
]
PROVIDER = "FRED (Federal Reserve Bank of St. Louis)"
DISCLAIMER = "Descriptive public macro data, not a market prediction."

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Series not found"},
    502: {"model": ErrorResponse, "description": "FRED rejected the request or failed"},
    503: {"model": ErrorResponse, "description": "FRED disabled (no key) or rate limited"},
}


def _app_error(exc: FredError) -> AppError:
    return AppError(exc.code, exc.message, status_code=exc.status_code)


def get_fred_client(settings: AppSettings) -> Iterator[FredClient]:
    """A FRED client using the configured key; 503 ``fred_disabled`` when no key is set."""
    if settings.fred_api_key is None:
        raise AppError(
            "fred_disabled",
            "FRED integration is disabled: no API key is configured.",
            status_code=503,
        )
    transport = replay_transport(settings.public_replay_dir)
    http = httpx2.Client(transport=transport, timeout=15.0) if transport is not None else None
    try:
        with FredClient(settings.fred_api_key, http=http) as client:
            yield client
    finally:
        if http is not None:
            http.close()


FredClientDep = Annotated[FredClient, Depends(get_fred_client)]


class MacroSeriesRead(BaseModel):
    series_id: str
    title: str
    units: str | None
    frequency: str | None
    notes: str | None
    source_uri: str | None
    updated_at: dt.datetime | None

    @classmethod
    def of(cls, row: MacroSeries) -> Self:
        return cls(
            series_id=row.series_id,
            title=row.title,
            units=row.units,
            frequency=row.frequency,
            notes=row.notes,
            source_uri=row.source_uri,
            updated_at=row.updated_at,
        )


class MacroSyncRequest(BaseModel):
    """Explicit observation date range; optional vintage window for point-in-time research."""

    model_config = ConfigDict(extra="forbid")

    start: dt.date
    end: dt.date
    realtime_start: dt.date | None = None
    realtime_end: dt.date | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.start > self.end:
            raise ValueError("start must not be after end")
        if (self.realtime_start is None) != (self.realtime_end is None):
            raise ValueError("realtime_start and realtime_end must be given together")
        if self.realtime_start and self.realtime_end and self.realtime_start > self.realtime_end:
            raise ValueError("realtime_start must not be after realtime_end")
        return self


class MacroSyncResponse(BaseModel):
    series: MacroSeriesRead
    fetched: int
    inserted: int
    revised: int
    unchanged: int
    missing: int
    vintage: bool
    retrieved_at: dt.datetime


class MacroObservationRead(BaseModel):
    date: dt.date
    value: DecimalStr | None  # null = missing in FRED ("."), never zero
    realtime_start: dt.date
    realtime_end: dt.date
    revision: int
    retrieved_at: dt.datetime
    yoy_pct_change: DecimalStr | None = None


class MacroObservationsResponse(BaseModel):
    series: MacroSeriesRead
    view: Literal["latest", "point_in_time"]
    as_of: dt.date | None
    start: dt.date | None
    end: dt.date | None
    observations: list[MacroObservationRead]
    missing_count: int
    provider: str = PROVIDER
    disclaimer: str = DISCLAIMER


def _series_id(raw: str) -> str:
    try:
        return normalize_series_id(raw)
    except ValueError:
        raise AppError(
            "validation_error", "The series id is invalid.", status_code=422, field="series_id"
        ) from None


@router.post("/{series_id}/sync", operation_id="syncMacroSeries", responses=_ERRORS)
def sync_macro_series(
    series_id: SeriesIdPath, body: MacroSyncRequest, client: FredClientDep, session: DbSession
) -> MacroSyncResponse:
    """Fetch metadata + observations from FRED and store new values/revisions."""
    sid = _series_id(series_id)
    vintage = body.realtime_start is not None
    try:
        metadata, observations = fetch_series(
            client,
            sid,
            body.start,
            body.end,
            realtime_start=body.realtime_start,
            realtime_end=body.realtime_end,
        )
    except FredError as exc:
        raise _app_error(exc) from None
    with session.begin():
        result = store_observations(session, metadata, observations, vintage=vintage)
        row = get_series(session, sid)
        assert row is not None  # noqa: S101 - upserted above
        series = MacroSeriesRead.of(row)
    return MacroSyncResponse(
        series=series,
        fetched=result.fetched,
        inserted=result.inserted,
        revised=result.revised,
        unchanged=result.unchanged,
        missing=result.missing,
        vintage=result.vintage,
        retrieved_at=result.retrieved_at,
    )


@router.get("/{series_id}", operation_id="getMacroSeries", responses=_ERRORS)
def get_macro_series(
    series_id: SeriesIdPath,
    session: DbSession,
    start: dt.date | None = None,
    end: dt.date | None = None,
    as_of: Annotated[
        dt.date | None, Query(description="Point-in-time view: values known on this date")
    ] = None,
    include_yoy: bool = False,
) -> MacroObservationsResponse:
    """Stored observations: latest values, or the point-in-time view when ``as_of`` is given."""
    sid = _series_id(series_id)
    if start and end and start > end:
        raise AppError(
            "validation_error", "start must not be after end.", status_code=422, field="start"
        )
    with session.begin():
        row = get_series(session, sid)
        if row is None:
            raise AppError("not_found", "The macro series was not found.", status_code=404)
        series = MacroSeriesRead.of(row)
        rows = query_observations(session, sid, start=start, end=end, as_of=as_of)
    yoy = yoy_pct_change(values_by_date(rows)) if include_yoy else {}
    observations = [
        MacroObservationRead(
            date=r.observation_date,
            value=r.value,
            realtime_start=r.realtime_start,
            realtime_end=r.realtime_end,
            revision=r.revision,
            retrieved_at=r.retrieved_at,
            yoy_pct_change=yoy.get(r.observation_date),
        )
        for r in rows
    ]
    return MacroObservationsResponse(
        series=series,
        view="point_in_time" if as_of else "latest",
        as_of=as_of,
        start=start,
        end=end,
        observations=observations,
        missing_count=sum(1 for r in rows if r.value is None),
    )
