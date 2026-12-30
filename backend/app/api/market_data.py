"""``/api/v1/market-data``: import public market data and read FX observations.

* ``POST /market-data/import`` (multipart): ``kind=fx`` (see :mod:`app.market_data.fx_csv`) or
  ``kind=prices`` (instrument end-of-day closes, see :mod:`app.market_data.prices_csv`; only
  the ``long`` layout; identifiers must name registered instruments).
  A file is all-or-nothing: if any row is invalid nothing is stored and the response has
  ``status="rejected"`` with every row error. Re-importing the same file is idempotent;
  a changed value stores a new revision (see :mod:`app.market_data.fx_store`).
* ``GET /market-data/fx?pair=USD/CRC&start&end``: stored observations (both orientations) plus
  the as-of reference and actual rate on ``end``, labeled fresh/stale/missing.

Market data is public (``market`` schema, no workspace scope) but the routes still require a
session like every feature route.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.core.deps import AppSettings
from app.core.errors import AppError, error_responses
from app.core.money import RateStr
from app.ingestion.file_validation import format_from_filename, read_bounded
from app.market_data.fx import (
    CurrencyPair,
    FxLookup,
    FxMissing,
    RateBasis,
    basis_of,
    kinds_for,
    lookup_rate,
)
from app.market_data.fx_csv import FxCsvLayout, parse_fx_csv
from app.market_data.fx_store import import_fx_rows, load_as_of_candidates, load_fx_rows
from app.market_data.models import FxRate, PriceKind
from app.market_data.price_store import import_price_rows, validate_price_rows
from app.market_data.prices_csv import parse_prices_csv
from app.market_data.providers import DateRange
from app.tabular.errors import CellError, FileErrorCode, ImportFileError

router = APIRouter(prefix="/market-data", tags=["market-data"])

MAX_RANGE_DAYS = 3660
_PAIR_PATTERN = r"^[A-Z]{3}/[A-Z]{3}$"


class MarketDataKind(StrEnum):
    FX = "fx"
    PRICES = "prices"


class ImportRowError(BaseModel):
    row: int = Field(description="1-based CSV record number")
    column: str | None
    code: str


class MarketDataImportResult(BaseModel):
    kind: MarketDataKind
    status: Literal["imported", "rejected"]
    records_read: int
    inserted: int = Field(description="New observations (revision 1)")
    revised: int = Field(description="Changed values stored as a new revision")
    unchanged: int = Field(description="Identical to the latest revision (idempotent re-import)")
    duplicates_collapsed: int = Field(description="Identical duplicate rows within the file")
    errors: list[ImportRowError]


#: Statuses of a rejected file here (400 otherwise). Statement uploads answer 422 for the same
#: files, except 413. The codes and messages are the same, and the difference in status is kept
#: on purpose: see ``ImportFileError`` in ``app/api/errors.py``.
_FILE_STATUS = {
    FileErrorCode.FILE_TOO_LARGE: 413,
    FileErrorCode.UNSUPPORTED_EXTENSION: 415,
    FileErrorCode.UNSUPPORTED_FORMAT: 415,
    FileErrorCode.SIGNATURE_MISMATCH: 415,
    FileErrorCode.BINARY_CONTENT: 415,
    FileErrorCode.MACRO_CONTENT: 415,
}


def _file_error(exc: ImportFileError) -> AppError:
    return AppError(
        exc.code.value, exc.message, status_code=_FILE_STATUS.get(exc.code, 400), field="file"
    )


def _import_fx(
    session: Session,
    data: bytes,
    layout: FxCsvLayout,
    source: str | None,
    source_uri: str | None,
) -> MarketDataImportResult:
    if layout is FxCsvLayout.BCCR and not (source and source.strip()):
        raise AppError(
            "missing_source",
            "The bccr layout needs the source attribution in the 'source' field.",
            status_code=422,
            field="source",
        )
    try:
        parsed = parse_fx_csv(
            data, layout=layout, default_source=source, default_source_uri=source_uri
        )
    except CellError:
        raise AppError(
            "invalid_source", "The source attribution is invalid.", status_code=422, field="source"
        ) from None
    errors = [ImportRowError(row=e.row, column=e.column, code=e.code) for e in parsed.errors]
    result = MarketDataImportResult(
        kind=MarketDataKind.FX,
        status="rejected" if errors else "imported",
        records_read=parsed.records_read,
        inserted=0,
        revised=0,
        unchanged=0,
        duplicates_collapsed=parsed.duplicates_collapsed,
        errors=errors,
    )
    if errors:
        return result
    with session.begin():
        summary = import_fx_rows(session, parsed.rows)
    result.inserted, result.revised, result.unchanged = (
        summary.inserted,
        summary.revised,
        summary.unchanged,
    )
    return result


def _import_prices(
    session: Session,
    data: bytes,
    layout: FxCsvLayout,
    source: str | None,
    _source_uri: str | None,
) -> MarketDataImportResult:
    if layout is not FxCsvLayout.LONG:
        raise AppError(
            "unsupported_layout",
            "Price imports only support the long layout.",
            status_code=422,
            field="layout",
        )
    try:
        parsed = parse_prices_csv(data, default_source=source)
    except CellError:
        raise AppError(
            "invalid_source", "The source attribution is invalid.", status_code=422, field="source"
        ) from None
    result = MarketDataImportResult(
        kind=MarketDataKind.PRICES,
        status="imported",
        records_read=parsed.records_read,
        inserted=0,
        revised=0,
        unchanged=0,
        duplicates_collapsed=parsed.duplicates_collapsed,
        errors=[],
    )
    with session.begin():
        validated = validate_price_rows(session, parsed.rows)
        errors = sorted([*parsed.errors, *validated.errors], key=lambda e: (e.row, e.column or ""))
        result.duplicates_collapsed += validated.duplicates_collapsed
        if errors:
            result.status = "rejected"
            result.errors = [
                ImportRowError(row=e.row, column=e.column, code=e.code) for e in errors
            ]
            return result
        summary = import_price_rows(session, validated.items)
    result.inserted, result.revised, result.unchanged = (
        summary.inserted,
        summary.revised,
        summary.unchanged,
    )
    return result


_Importer = Callable[[Session, bytes, FxCsvLayout, str | None, str | None], MarketDataImportResult]
_IMPORTERS: dict[MarketDataKind, _Importer] = {
    MarketDataKind.FX: _import_fx,
    MarketDataKind.PRICES: _import_prices,
}


@router.post(
    "/import",
    operation_id="importMarketData",
    responses=error_responses(
        (400, "The file cannot be read"),
        (413, "The file is too large"),
        (415, "Unsupported file type"),
    ),
)
def import_market_data(
    session: DbSession,
    settings: AppSettings,
    file: Annotated[UploadFile, File(description="CSV file")],
    kind: Annotated[MarketDataKind, Form()],
    layout: Annotated[FxCsvLayout, Form()] = FxCsvLayout.LONG,
    source: Annotated[str | None, Form(max_length=64)] = None,
    source_uri: Annotated[str | None, Form(max_length=2000)] = None,
) -> MarketDataImportResult:
    """Import a vetted CSV (all-or-nothing). ``source`` fills blank/missing source cells."""
    try:
        if format_from_filename(file.filename or "") != "csv":
            raise ImportFileError(FileErrorCode.UNSUPPORTED_EXTENSION)
        data, _sha256 = read_bounded(file.file, settings.import_max_file_bytes)
        return _IMPORTERS[kind](session, data, layout, source, source_uri)
    except ImportFileError as exc:
        raise _file_error(exc) from None


class FxObservationRead(BaseModel):
    id: uuid.UUID
    pair: str
    base_currency: str
    quote_currency: str
    rate_date: date
    kind: PriceKind
    basis: RateBasis
    rate: RateStr = Field(description="Quote currency units per one base unit")
    source: str
    source_uri: str | None
    revision: int
    retrieved_at: datetime


class FxAsOfRead(BaseModel):
    """As-of rate on ``as_of`` for one basis; ``status='missing'`` never carries a rate."""

    status: Literal["fresh", "stale", "missing"]
    basis: RateBasis
    pair: str
    as_of: date
    stale_after_days: int
    rate: RateStr | None = None
    rate_date: date | None = None
    age_days: int | None = None
    kind: PriceKind | None = None
    derivation: str | None = None
    inverted: bool = False
    source_pair: str | None = None
    source_rate: RateStr | None = None
    source: str | None = None
    observation_ids: list[uuid.UUID] = Field(default_factory=list)
    missing_reason: str | None = None


class FxSeriesRead(BaseModel):
    pair: str
    start: date
    end: date
    observations: list[FxObservationRead]
    reference_as_of_end: FxAsOfRead
    actual_as_of_end: FxAsOfRead


def _observation(row: FxRate) -> FxObservationRead:
    return FxObservationRead(
        id=row.id,
        pair=f"{row.base_currency}/{row.quote_currency}",
        base_currency=row.base_currency,
        quote_currency=row.quote_currency,
        rate_date=row.rate_date,
        kind=row.price_kind,
        basis=basis_of(row.price_kind),
        rate=row.rate,
        source=row.source,
        source_uri=row.source_uri,
        revision=row.revision,
        retrieved_at=row.retrieved_at,
    )


def _as_of(result: FxLookup, stale_after_days: int) -> FxAsOfRead:
    if isinstance(result, FxMissing):
        return FxAsOfRead(
            status="missing",
            basis=result.basis,
            pair=str(result.pair),
            as_of=result.as_of,
            stale_after_days=stale_after_days,
            kind=result.kind,
            missing_reason=result.reason.value,
        )
    return FxAsOfRead(
        status=result.freshness.value,
        basis=result.basis,
        pair=str(result.pair),
        as_of=result.as_of,
        stale_after_days=result.stale_after_days,
        rate=result.rate,
        rate_date=result.rate_date,
        age_days=result.age_days,
        kind=result.kind,
        derivation=result.derivation.value,
        inverted=result.inverted,
        source_pair=str(result.source_pair) if result.source_pair else None,
        source_rate=result.source_rate,
        source=result.source,
        observation_ids=list(result.observation_ids),
    )


@router.get("/fx", operation_id="getFxRates")
def get_fx_rates(
    session: DbSession,
    settings: AppSettings,
    pair: Annotated[str, Query(pattern=_PAIR_PATTERN, examples=["USD/CRC"])],
    start: date,
    end: date,
    include_revisions: bool = False,
    stale_after_days: Annotated[int | None, Query(ge=0, le=366)] = None,
    source: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> FxSeriesRead:
    """Observations in ``[start, end]`` and the labeled as-of rates on ``end``.

    ``source`` restricts both to one source attribution (default: every source; on the as-of
    date ``reference`` wins over ``mid`` and ``mid`` over the buy/sell midpoint, then the stored
    orientation, then the source name).
    """
    try:
        currency_pair = CurrencyPair.parse(pair)
        date_range = DateRange(start, end)
    except ValueError as exc:
        raise AppError(str(exc), "The pair or date range is invalid.", status_code=422) from None
    if (end - start).days > MAX_RANGE_DAYS:
        raise AppError("range_too_large", "The date range is too large.", status_code=422)
    threshold = settings.fx_stale_after_days if stale_after_days is None else stale_after_days
    with session.begin():
        rows = load_fx_rows(
            session, currency_pair, date_range, latest_only=not include_revisions, source=source
        )
        as_of = {}
        for basis in RateBasis:
            candidates = load_as_of_candidates(
                session, currency_pair, end, kinds_for(basis), source=source
            )
            as_of[basis] = _as_of(
                lookup_rate(
                    candidates, currency_pair, end, basis=basis, stale_after_days=threshold
                ),
                threshold,
            )
        return FxSeriesRead(
            pair=str(currency_pair),
            start=start,
            end=end,
            observations=[_observation(r) for r in rows],
            reference_as_of_end=as_of[RateBasis.REFERENCE],
            actual_as_of_end=as_of[RateBasis.ACTUAL],
        )
