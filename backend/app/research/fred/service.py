"""Persist FRED series/observations with revision versions; latest and point-in-time views.

Storage model (``research.macro_observation``, PK series/date/realtime_start/realtime_end/
revision):

* Every stored row is one value of one observation date as FRED reported it for a real-time
  period, plus the ``retrieved_at`` timestamp of the fetch. Rows are never updated or deleted.
* ``revision`` counts the distinct stored values of an observation date (1, 2, ...).
* Re-syncing identical data stores nothing. A latest-mode sync (no vintage parameters; FRED
  reports real-time period = today) stores a new revision only when the value differs from the
  currently latest stored row. A vintage-mode sync (``realtime_start``/``realtime_end`` given)
  stores every vintage whose real-time period and value are not yet stored.
* Latest view: per date, the row with the greatest ``realtime_start`` (then ``revision``).
* Point-in-time view ``as_of``: per date, among rows with ``realtime_start <= as_of``, the one
  with the greatest ``realtime_start`` (then ``revision``) - i.e. what was known on ``as_of``
  according to the data we hold. Dates first reported after ``as_of`` are excluded. Observation
  date is never treated as the release date.

Research code: only public ``research.*`` tables are touched here.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.db import advisory_xact_lock
from app.research.fred.client import FredClient, Observation, SeriesMetadata, normalize_series_id
from app.research.models import MacroObservation, MacroSeries


@dataclass(frozen=True, slots=True)
class SyncResult:
    series_id: str
    fetched: int
    inserted: int  # first value stored for a date
    revised: int  # new revision of an already stored date
    unchanged: int
    missing: int  # fetched observations whose value is "." (stored as NULL)
    retrieved_at: datetime
    vintage: bool


def fetch_series(
    client: FredClient,
    series_id: str,
    start: date,
    end: date,
    *,
    realtime_start: date | None = None,
    realtime_end: date | None = None,
) -> tuple[SeriesMetadata, list[Observation]]:
    """Network part of a sync (call outside any DB transaction). The first call that fails ends
    it, and all calls share one time limit for retries: a sync runs inside a web request."""
    with client.shared_time_limit():
        metadata = client.get_series(series_id)
        observations = client.get_observations(
            metadata.series_id, start, end, realtime_start=realtime_start, realtime_end=realtime_end
        )
    return metadata, observations


def _upsert_series(session: Session, metadata: SeriesMetadata) -> None:
    values = {
        "series_id": metadata.series_id,
        "title": metadata.title,
        "units": metadata.units,
        "frequency": metadata.frequency,
        "notes": metadata.notes,
        "source_uri": metadata.source_uri,
        "updated_at": metadata.last_updated,
    }
    stmt = pg_insert(MacroSeries).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[MacroSeries.series_id],
        set_={k: stmt.excluded[k] for k in values if k != "series_id"},
    )
    session.execute(stmt)


def _latest(rows: list[MacroObservation]) -> MacroObservation:
    return max(rows, key=lambda r: (r.realtime_start, r.revision))


def store_observations(
    session: Session,
    metadata: SeriesMetadata,
    observations: list[Observation],
    *,
    vintage: bool,
    retrieved_at: datetime | None = None,
) -> SyncResult:
    """Upsert the series and store new observation values (caller owns the transaction)."""
    sid = metadata.series_id
    retrieved_at = retrieved_at or datetime.now(UTC)
    # Serialize concurrent syncs of one series so revision numbers cannot collide.
    advisory_xact_lock(session, f"research.macro:{sid}")
    _upsert_series(session, metadata)

    existing: dict[date, list[MacroObservation]] = defaultdict(list)
    if observations:
        dates = [o.observation_date for o in observations]
        stmt = select(MacroObservation).where(
            MacroObservation.series_id == sid,
            MacroObservation.observation_date >= min(dates),
            MacroObservation.observation_date <= max(dates),
        )
        for row in session.scalars(stmt):
            existing[row.observation_date].append(row)

    inserted = revised = unchanged = missing = 0
    for obs in observations:
        if obs.value is None:
            missing += 1
        rows = existing[obs.observation_date]
        same_period = [
            r
            for r in rows
            if r.realtime_start == obs.realtime_start and r.realtime_end == obs.realtime_end
        ]
        if any(r.value == obs.value for r in same_period):
            unchanged += 1
            continue
        if not vintage and rows:
            latest = _latest(rows)
            if latest.realtime_start <= obs.realtime_start and latest.value == obs.value:
                unchanged += 1
                continue
        row = MacroObservation(
            series_id=sid,
            observation_date=obs.observation_date,
            realtime_start=obs.realtime_start,
            realtime_end=obs.realtime_end,
            value=obs.value,
            retrieved_at=retrieved_at,
            revision=max((r.revision for r in rows), default=0) + 1,
        )
        session.add(row)
        if rows:
            revised += 1
        else:
            inserted += 1
        rows.append(row)
    session.flush()
    return SyncResult(
        series_id=sid,
        fetched=len(observations),
        inserted=inserted,
        revised=revised,
        unchanged=unchanged,
        missing=missing,
        retrieved_at=retrieved_at,
        vintage=vintage,
    )


def get_series(session: Session, series_id: str) -> MacroSeries | None:
    return session.get(MacroSeries, normalize_series_id(series_id))


def query_observations(
    session: Session,
    series_id: str,
    *,
    start: date | None = None,
    end: date | None = None,
    as_of: date | None = None,
) -> list[MacroObservation]:
    """One row per observation date: latest view, or point-in-time view when ``as_of`` given."""
    sid = normalize_series_id(series_id)
    stmt = select(MacroObservation).where(MacroObservation.series_id == sid)
    if start is not None:
        stmt = stmt.where(MacroObservation.observation_date >= start)
    if end is not None:
        stmt = stmt.where(MacroObservation.observation_date <= end)
    if as_of is not None:
        stmt = stmt.where(MacroObservation.realtime_start <= as_of)
    stmt = stmt.ext(distinct_on(MacroObservation.observation_date)).order_by(
        MacroObservation.observation_date,
        MacroObservation.realtime_start.desc(),
        MacroObservation.revision.desc(),
    )
    return list(session.scalars(stmt))


def revision_counts(session: Session, series_id: str) -> dict[date, int]:
    """Number of stored revisions per observation date (for diagnostics/tests)."""
    sid = normalize_series_id(series_id)
    stmt = (
        select(MacroObservation.observation_date, func.count())
        .where(MacroObservation.series_id == sid)
        .group_by(MacroObservation.observation_date)
    )
    return {day: int(count) for day, count in session.execute(stmt).all()}


def values_by_date(rows: list[MacroObservation]) -> list[tuple[date, Decimal | None]]:
    return [(r.observation_date, r.value) for r in rows]
