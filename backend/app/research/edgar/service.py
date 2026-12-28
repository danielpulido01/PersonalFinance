"""SEC EDGAR use cases: watchlist, issuer sync and annual comparable facts.

Persistence rules:

* ``research.issuer`` is metadata (name, tickers, SIC, provenance of the last sync) and is
  refreshed on every sync.
* ``research.filing`` keeps 10-K/10-Q filings (and their amendments, as separate rows). Existing
  rows are never overwritten; only missing optional fields are filled in.
* ``research.fact`` is append-only: rows are deduplicated by ``fact_hash`` (``ON CONFLICT DO
  NOTHING``), so an amendment adds new rows next to the original values instead of replacing
  them.

TODO(WI-05): when the job queue lands, ``POST .../sync`` should enqueue :func:`sync_issuer` as a
job (idempotency key ``sec_sync:<cik>``) instead of running it inside the request.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import Table, case, func, literal_column, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import utcnow
from app.core.errors import AppError
from app.research.edgar.cik import (
    COMPANY_TICKERS_URL,
    companyfacts_url,
    filing_url,
    normalize_cik,
    normalize_ticker,
    submissions_url,
)
from app.research.edgar.client import EdgarClient, EdgarNotFoundError, FetchResult
from app.research.edgar.metrics import (
    ALL_METRIC_TAGS,
    TAXONOMY,
    FactInput,
    MetricSeries,
    annual_metrics,
)
from app.research.edgar.parse import (
    CompanyFacts,
    FactRecord,
    FilingRecord,
    Submissions,
    parse_company_tickers,
    parse_companyfacts,
    parse_submissions,
)
from app.research.models import Fact, Filing, Issuer, Watchlist

logger = logging.getLogger("app.research.edgar")

#: MVP watchlist bound (blueprint 5.3: watchlist only, avoid whole-market crawling).
MAX_WATCHLIST = 25
_INSERT_CHUNK = 1000
_NOT_AT_SEC = "SEC has no such issuer."
ISSUER_TABLE: Table = Issuer.__table__  # type: ignore[assignment]


class NotOnWatchlistError(AppError):
    def __init__(self) -> None:
        super().__init__(
            "not_on_watchlist", "Add the issuer to the watchlist first.", status_code=409
        )


class WatchlistFullError(AppError):
    def __init__(self) -> None:
        super().__init__("watchlist_full", "The watchlist is full.", status_code=409)


class IssuerNotFoundError(AppError):
    """The default message is for readers of synced data; other callers say what is missing."""

    def __init__(self, message: str = "The issuer has not been synced.") -> None:
        super().__init__("issuer_not_found", message, status_code=404)


class TickerNotFoundError(AppError):
    def __init__(self) -> None:
        super().__init__("ticker_not_found", "Unknown ticker.", status_code=404)


@dataclass(frozen=True)
class WatchlistEntry:
    cik: str
    ticker: str | None
    label: str | None
    added_at: datetime
    name: str | None
    last_synced_at: datetime | None


@dataclass(frozen=True)
class SyncReport:
    cik: str
    name: str
    filings_seen: int
    filings_inserted: int
    facts_seen: int
    facts_inserted: int
    facts_skipped: int
    facts_other_forms: int
    facts_duplicate: int
    companyfacts_available: bool
    older_filing_pages_skipped: int
    sources: tuple[dict[str, Any], ...]


# --- watchlist -----------------------------------------------------------------------------


def list_watchlist(session: Session) -> list[WatchlistEntry]:
    rows = session.execute(
        select(Watchlist, Issuer.name, Issuer.fetched_at)
        .outerjoin(Issuer, Issuer.cik == Watchlist.cik)
        .order_by(Watchlist.added_at, Watchlist.cik)
    ).all()
    return [
        WatchlistEntry(w.cik, w.ticker, w.label, w.added_at, name, fetched)
        for w, name, fetched in rows
    ]


def get_watchlist_entry(session: Session, cik: str) -> WatchlistEntry | None:
    return next((e for e in list_watchlist(session) if e.cik == cik), None)


def add_to_watchlist(
    session: Session, *, cik: str, ticker: str | None = None, label: str | None = None
) -> tuple[WatchlistEntry, bool]:
    """Add an issuer (idempotent). Returns ``(entry, created)``. Caller owns the transaction."""
    cik = normalize_cik(cik)
    existing = session.get(Watchlist, cik)
    created = existing is None
    if existing is None:
        count = session.scalar(select(func.count()).select_from(Watchlist)) or 0
        if count >= MAX_WATCHLIST:
            raise WatchlistFullError
        session.add(Watchlist(cik=cik, ticker=ticker, label=label))
        session.flush()
    entry = get_watchlist_entry(session, cik)
    assert entry is not None  # noqa: S101
    return entry, created


def resolve_ticker(client: EdgarClient, ticker: str) -> tuple[str, str]:
    """Ticker -> ``(cik, title)`` from SEC ``company_tickers.json`` (cached like any source)."""
    symbol = normalize_ticker(ticker)
    doc, _ = client.get_json(COMPANY_TICKERS_URL)
    found = parse_company_tickers(doc).get(symbol)
    if found is None:
        raise TickerNotFoundError
    return found


# --- sync ----------------------------------------------------------------------------------


def _fetch(
    client: EdgarClient, cik: str
) -> tuple[Submissions, FetchResult, CompanyFacts | None, FetchResult | None]:
    try:
        sub_doc, sub_src = client.get_json(submissions_url(cik))
    except EdgarNotFoundError:
        raise IssuerNotFoundError(_NOT_AT_SEC) from None
    submissions = parse_submissions(sub_doc)
    if submissions.cik != cik:
        raise IssuerNotFoundError(_NOT_AT_SEC)
    try:
        facts_doc, facts_src = client.get_json(companyfacts_url(cik))
    except EdgarNotFoundError:  # issuers without XBRL financial data
        return submissions, sub_src, None, None
    facts = parse_companyfacts(facts_doc)
    if facts.cik != cik:
        return submissions, sub_src, None, None
    return submissions, sub_src, facts, facts_src


def _filing_rows(
    cik: str, submissions: Submissions, facts: Sequence[FactRecord], fetched_at: datetime
) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for f in submissions.filings:
        rows[f.accession] = _filing_row(cik, f, fetched_at)
    # Older filings referenced by facts but not in submissions' "recent" page.
    for fact in sorted(facts, key=lambda x: (x.filed, x.accession)):
        if fact.accession not in rows:
            record = FilingRecord(fact.accession, fact.form, fact.filed, None, None, None)
            rows[fact.accession] = _filing_row(cik, record, fetched_at)
    return list(rows.values())


def _filing_row(cik: str, f: FilingRecord, fetched_at: datetime) -> dict[str, Any]:
    return {
        "accession": f.accession,
        "cik": cik,
        "form": f.form,
        "report_period_end": f.report_date,
        "filed_date": f.filing_date,
        "accepted_at": f.accepted_at,
        "primary_document": f.primary_document,
        "source_url": filing_url(cik, f.accession, f.primary_document),
        "fetched_at": fetched_at,
    }


def _fact_row(cik: str, f: FactRecord) -> dict[str, Any]:
    return {
        # Explicit per-row id: a multi-row VALUES insert must not share one Python default.
        "id": uuid.uuid4(),
        "accession": f.accession,
        "cik": cik,
        "taxonomy": f.taxonomy,
        "tag": f.tag,
        "unit": f.unit,
        "start_date": f.start,
        "end_date": f.end,
        "fiscal_year": f.fiscal_year,
        "fiscal_period": f.fiscal_period,
        "value": f.value,
        "filed_date": f.filed,
        "frame": f.frame,
        "fact_hash": f.fact_hash(cik),
    }


def _storable(f: FactRecord) -> bool:
    return (
        len(f.taxonomy) <= 32
        and len(f.tag) <= 255
        and len(f.unit) <= 64
        and len(f.fiscal_period or "") <= 8
        and len(f.frame or "") <= 32
        and (f.fiscal_year is None or 0 < f.fiscal_year < 10000)
    )


def _chunks(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    return [rows[i : i + _INSERT_CHUNK] for i in range(0, len(rows), _INSERT_CHUNK)]


def persist_issuer(
    session: Session,
    *,
    submissions: Submissions,
    submissions_source: FetchResult,
    facts: CompanyFacts | None,
    facts_source: FetchResult | None,
) -> SyncReport:
    """Write issuer, filings and facts (caller owns the transaction). Never overwrites facts."""
    cik = submissions.cik
    now = utcnow()
    sources = [submissions_source.provenance()]
    if facts_source is not None:
        sources.append(facts_source.provenance())
    metadata = {
        **submissions.metadata,
        "tickers": list(submissions.tickers),
        "exchanges": list(submissions.exchanges),
        "sources": {
            "submissions": submissions_source.provenance(),
            "companyfacts": facts_source.provenance() if facts_source else None,
        },
    }
    issuer_stmt = insert(ISSUER_TABLE).values(
        {"cik": cik, "name": submissions.name, "metadata": metadata, "fetched_at": now}
    )
    session.execute(
        issuer_stmt.on_conflict_do_update(
            index_elements=["cik"],
            set_={
                "name": issuer_stmt.excluded["name"],
                "metadata": issuer_stmt.excluded["metadata"],
                "fetched_at": issuer_stmt.excluded["fetched_at"],
            },
        )
    )

    fact_records = [f for f in (facts.facts if facts else ()) if _storable(f)]
    filing_rows = _filing_rows(cik, submissions, fact_records, now)
    filings_inserted = 0
    for chunk in _chunks(filing_rows):
        base = insert(Filing).values(chunk)
        stmt: Any = base.on_conflict_do_update(
            index_elements=[Filing.accession],
            # Fill only missing optional fields; existing values are never overwritten.
            set_={
                "report_period_end": func.coalesce(
                    Filing.report_period_end, base.excluded.report_period_end
                ),
                "accepted_at": func.coalesce(Filing.accepted_at, base.excluded.accepted_at),
                "primary_document": func.coalesce(
                    Filing.primary_document, base.excluded.primary_document
                ),
                # A row first created from facts alone points at the filing index; once
                # submissions supplies the primary document, point at that document instead.
                # (SET expressions see the pre-update row, so this pairs with the line above.)
                "source_url": case(
                    (
                        Filing.primary_document.is_(None)
                        & base.excluded.primary_document.is_not(None),
                        base.excluded.source_url,
                    ),
                    else_=Filing.source_url,
                ),
            },
        ).returning(literal_column("(xmax = 0)"))  # true for inserted (not updated) rows
        filings_inserted += sum(1 for (inserted,) in session.execute(stmt) if inserted)

    facts_inserted = 0
    fact_rows = [_fact_row(cik, f) for f in fact_records]
    for chunk in _chunks(fact_rows):
        stmt_f = (
            insert(Fact)
            .values(chunk)
            .on_conflict_do_nothing(index_elements=[Fact.fact_hash])
            .returning(Fact.id)
        )
        facts_inserted += len(session.execute(stmt_f).all())

    report = SyncReport(
        cik=cik,
        name=submissions.name,
        filings_seen=len(filing_rows),
        filings_inserted=filings_inserted,
        facts_seen=len(fact_rows),
        facts_inserted=facts_inserted,
        facts_skipped=(facts.skipped if facts else 0)
        + (len(facts.facts) - len(fact_records) if facts else 0),
        facts_other_forms=facts.other_forms if facts else 0,
        facts_duplicate=facts.exact_duplicates if facts else 0,
        companyfacts_available=facts is not None,
        older_filing_pages_skipped=len(submissions.additional_files),
        sources=tuple(sources),
    )
    logger.info(
        "sec_sync",
        extra={
            "cik": cik,
            "filings_inserted": filings_inserted,
            "facts_inserted": facts_inserted,
        },
    )
    return report


def sync_issuer(
    session_factory: sessionmaker[Session], client: EdgarClient, cik: str
) -> SyncReport:
    """Fetch submissions + companyfacts for a watchlisted issuer and persist them.

    Network I/O happens outside any database transaction; the writes are one transaction.
    """
    cik = normalize_cik(cik)
    with session_factory() as session, session.begin():
        if session.get(Watchlist, cik) is None:
            raise NotOnWatchlistError
    submissions, sub_src, facts, facts_src = _fetch(client, cik)
    with session_factory() as session, session.begin():
        return persist_issuer(
            session,
            submissions=submissions,
            submissions_source=sub_src,
            facts=facts,
            facts_source=facts_src,
        )


# --- annual comparable facts ---------------------------------------------------------------


def load_metric_facts(session: Session, cik: str, as_of: date | None) -> list[FactInput]:
    stmt = (
        select(Fact, Filing.form, Filing.source_url)
        .join(Filing, Filing.accession == Fact.accession)
        .where(
            Fact.cik == cik,
            Fact.taxonomy == TAXONOMY,
            Fact.tag.in_(sorted(ALL_METRIC_TAGS)),
        )
        .order_by(Fact.filed_date, Fact.accession, Fact.id)
    )
    if as_of is not None:
        stmt = stmt.where(Fact.filed_date <= as_of)
    return [
        FactInput(
            taxonomy=f.taxonomy,
            tag=f.tag,
            unit=f.unit,
            start=f.start_date,
            end=f.end_date,
            value=f.value,
            accession=f.accession,
            form=form,
            filed=f.filed_date,
            fiscal_year=f.fiscal_year,
            fiscal_period=f.fiscal_period,
            fact_id=str(f.id),
            source_url=source_url,
        )
        for f, form, source_url in session.execute(stmt).all()
    ]


def issuer_annual_metrics(
    session: Session, cik: str, *, metrics: Sequence[str] | None, as_of: date | None
) -> tuple[Issuer, list[MetricSeries]]:
    cik = normalize_cik(cik)
    issuer = session.get(Issuer, cik)
    if issuer is None:
        raise IssuerNotFoundError
    facts = load_metric_facts(session, cik, as_of)
    return issuer, annual_metrics(facts, metrics=metrics, as_of=as_of)
