"""Index selected watchlist 10-K/10-Q filings: fetch, store revision, extract, chunk.

Flow for one filing (``index_filings``):

1. Read the filing row (synced by WI-19) and check the issuer is on the watchlist.
2. Fetch its primary document through :class:`~app.research.edgar.client.EdgarClient`
   (HTTPS, SEC hosts only, shared rate limit, cache + conditional requests). Network I/O
   happens outside any database transaction.
3. Keep a public copy in the content-addressed public store (``public_blob_ref``).
4. Extract canonical text + sections and chunk them (deterministic, versioned).
5. In one transaction (filing row locked ``FOR UPDATE``): insert the ``filing_revision``
   (unique per accession + content hash), insert the chunks for the current index version
   unless they already exist, and point ``filing.content_hash`` at the content seen last.

Re-indexing unchanged content is a no-op (``unchanged``). New content adds a new revision; old
revisions and chunks are kept (citations may reference them) and search uses the current one
(``search.current_revision_ids``). When a filing returns to content that is already stored, that
revision becomes current again and keeps its original ``fetched_at`` (its provenance).

TODO(WI-05): run indexing as a background job instead of inside the request.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import AppError
from app.research.edgar.client import EdgarClient, EdgarNotFoundError, FetchResult
from app.research.edgar.parse import FILING_FORMS
from app.research.edgar.service import IssuerNotFoundError, NotOnWatchlistError
from app.research.filings.chunking import DEFAULT_CHUNK_CONFIG, ChunkConfig, chunk_document
from app.research.filings.extract import extract_document
from app.research.filings.public_store import PublicBlobStore
from app.research.filings.search import current_revision_ids
from app.research.models import Chunk, Filing, FilingRevision, Issuer, Watchlist

logger = logging.getLogger("app.research.filings")

INDEXABLE_FORMS: frozenset[str] = FILING_FORMS
#: Most filings one index request may fetch (bounded SEC traffic; no crawling).
MAX_INDEX_PER_REQUEST = 8
_HTML_SUFFIXES = (".htm", ".html")
_INSERT_BATCH = 500

IndexStatus = Literal["indexed", "unchanged", "skipped"]


class FilingNotFoundError(AppError):
    def __init__(self) -> None:
        super().__init__(
            "filing_not_found", "The filing is not known for this issuer.", status_code=404
        )


@dataclass(frozen=True)
class FilingSummary:
    accession: str
    cik: str
    form: str
    filed_date: date
    report_period_end: date | None
    primary_document: str | None
    source_url: str
    indexable: bool
    revision_id: uuid.UUID | None
    content_hash: str | None
    indexed_at: datetime | None
    chunk_count: int


@dataclass(frozen=True)
class IndexResult:
    accession: str
    form: str
    filed_date: date
    source_url: str
    status: IndexStatus
    reason: str | None
    revision_id: uuid.UUID | None
    content_hash: str | None
    public_blob_ref: str | None
    fetched_at: datetime | None
    origin: str | None
    chunk_count: int
    sections: tuple[str, ...]


def _indexable(f: Filing) -> bool:
    doc = (f.primary_document or "").lower()
    return f.form in INDEXABLE_FORMS and doc.endswith(_HTML_SUFFIXES)


def current_revisions(
    session: Session, accessions: Sequence[str], index_version: str
) -> dict[str, tuple[FilingRevision, int]]:
    """Current revision (with chunks of ``index_version``) per accession, plus its chunk count."""
    if not accessions:
        return {}
    rows = session.execute(
        select(FilingRevision, func.count())
        .join(Chunk, Chunk.filing_revision_id == FilingRevision.id)
        .where(
            Chunk.index_version == index_version,
            FilingRevision.accession.in_(list(accessions)),
            FilingRevision.id.in_(current_revision_ids(index_version)),
        )
        .group_by(FilingRevision.id)
    ).all()
    return {rev.accession: (rev, n) for rev, n in rows}


def list_filings(
    session: Session,
    cik: str,
    *,
    forms: Sequence[str] | None = None,
    index_version: str = DEFAULT_CHUNK_CONFIG.index_version,
) -> list[FilingSummary]:
    """10-K/10-Q filings of a synced issuer, newest first, with their index status."""
    if session.get(Issuer, cik) is None:
        raise IssuerNotFoundError
    wanted = sorted(set(forms) & INDEXABLE_FORMS) if forms else sorted(INDEXABLE_FORMS)
    filings = list(
        session.scalars(
            select(Filing)
            .where(Filing.cik == cik, Filing.form.in_(wanted))
            .order_by(Filing.filed_date.desc(), Filing.accession.desc())
        )
    )
    revisions = current_revisions(session, [f.accession for f in filings], index_version)
    out: list[FilingSummary] = []
    for f in filings:
        rev, n = revisions.get(f.accession, (None, 0))
        out.append(
            FilingSummary(
                accession=f.accession,
                cik=f.cik,
                form=f.form,
                filed_date=f.filed_date,
                report_period_end=f.report_period_end,
                primary_document=f.primary_document,
                source_url=f.source_url,
                indexable=_indexable(f),
                revision_id=rev.id if rev else None,
                content_hash=rev.content_hash if rev else None,
                indexed_at=rev.fetched_at if rev else None,
                chunk_count=n,
            )
        )
    return out


def select_filings(
    session: Session,
    cik: str,
    *,
    accessions: Sequence[str] | None,
    forms: Sequence[str] | None,
    limit: int,
) -> list[Filing]:
    """The filings to index: the given accessions, or the newest ``limit`` of ``forms``."""
    if session.get(Watchlist, cik) is None:
        raise NotOnWatchlistError
    if session.get(Issuer, cik) is None:
        raise IssuerNotFoundError("Sync the issuer before indexing filings.")
    limit = max(1, min(limit, MAX_INDEX_PER_REQUEST))
    stmt = select(Filing).where(Filing.cik == cik)
    if accessions:
        unique = list(dict.fromkeys(accessions))[:MAX_INDEX_PER_REQUEST]
        found = {f.accession: f for f in session.scalars(stmt.where(Filing.accession.in_(unique)))}
        if len(found) < len(unique):
            raise FilingNotFoundError
        return [found[a] for a in unique]
    wanted = sorted(set(forms) & INDEXABLE_FORMS) if forms else sorted(INDEXABLE_FORMS)
    stmt = (
        stmt.where(
            Filing.form.in_(wanted),
            func.lower(Filing.primary_document).regexp_match(r"\.html?$"),
        )
        .order_by(Filing.filed_date.desc(), Filing.accession.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt))


def _looks_like_html(body: bytes) -> bool:
    head = body[:2048].lstrip().lower()
    if head.startswith((b"%pdf", b"\x89png", b"pk\x03\x04", b"{", b"[")):
        return False
    return b"<" in head


def store_indexed_document(
    session: Session,
    *,
    filing: Filing,
    fetch: FetchResult,
    blob_ref: str,
    config: ChunkConfig = DEFAULT_CHUNK_CONFIG,
) -> IndexResult:
    """Persist one fetched document (caller owns the transaction)."""
    locked = session.execute(
        select(Filing).where(Filing.accession == filing.accession).with_for_update()
    ).scalar_one()
    doc = extract_document(fetch.body, locked.form)
    chunks = chunk_document(doc, config)
    if not chunks:
        return _skipped(locked, "no_text")

    rev_stmt = (
        insert(FilingRevision)
        .values(
            id=uuid.uuid4(),
            accession=locked.accession,
            content_hash=fetch.content_sha256,
            fetched_at=fetch.fetched_at,
            public_blob_ref=blob_ref,
            source_url=fetch.url,
            content_type="text/html",
            byte_size=len(fetch.body),
        )
        .on_conflict_do_nothing(index_elements=["accession", "content_hash"])
    )
    session.execute(rev_stmt)
    revision = session.execute(
        select(FilingRevision).where(
            FilingRevision.accession == locked.accession,
            FilingRevision.content_hash == fetch.content_sha256,
        )
    ).scalar_one()
    existing = session.scalar(
        select(func.count())
        .select_from(Chunk)
        .where(Chunk.filing_revision_id == revision.id, Chunk.index_version == config.index_version)
    )
    status: IndexStatus = "unchanged" if existing else "indexed"
    if not existing:
        rows = [
            {
                "id": uuid.uuid4(),
                "filing_revision_id": revision.id,
                "index_version": config.index_version,
                "section": c.section,
                "section_title": c.section_title,
                "ordinal": c.ordinal,
                "text": c.text,
                "text_hash": c.text_hash,
                "start_offset": c.start,
                "end_offset": c.end,
            }
            for c in chunks
        ]
        for i in range(0, len(rows), _INSERT_BATCH):
            session.execute(insert(Chunk).values(rows[i : i + _INSERT_BATCH]))
    # Fetches run outside the transaction, so an older one may arrive after a newer download.
    # ``validated_at`` is when the source last confirmed this body, also for known content.
    last_download = session.scalar(
        select(FilingRevision.fetched_at).where(
            FilingRevision.accession == locked.accession,
            FilingRevision.content_hash == locked.content_hash,
        )
    )
    if last_download is None or fetch.validated_at >= last_download:
        locked.content_hash = fetch.content_sha256
    sections = tuple(dict.fromkeys(c.section for c in chunks if c.section))
    return IndexResult(
        accession=locked.accession,
        form=locked.form,
        filed_date=locked.filed_date,
        source_url=locked.source_url,
        status=status,
        reason=None,
        revision_id=revision.id,
        content_hash=revision.content_hash,
        public_blob_ref=revision.public_blob_ref,
        fetched_at=revision.fetched_at,
        origin=fetch.origin,
        chunk_count=len(chunks),
        sections=sections,
    )


def _skipped(f: Filing, reason: str) -> IndexResult:
    return IndexResult(
        accession=f.accession,
        form=f.form,
        filed_date=f.filed_date,
        source_url=f.source_url,
        status="skipped",
        reason=reason,
        revision_id=None,
        content_hash=None,
        public_blob_ref=None,
        fetched_at=None,
        origin=None,
        chunk_count=0,
        sections=(),
    )


def index_filings(
    session_factory: sessionmaker[Session],
    client: EdgarClient,
    store: PublicBlobStore,
    cik: str,
    *,
    accessions: Sequence[str] | None = None,
    forms: Sequence[str] | None = None,
    limit: int = 2,
    config: ChunkConfig = DEFAULT_CHUNK_CONFIG,
) -> list[IndexResult]:
    """Fetch and index selected filings of a watchlisted issuer (see module docstring)."""
    with session_factory() as session, session.begin():
        filings = select_filings(session, cik, accessions=accessions, forms=forms, limit=limit)
        session.expunge_all()
    results: list[IndexResult] = []
    for filing in filings:
        if not _indexable(filing):
            results.append(_skipped(filing, "no_html_primary_document"))
            continue
        try:
            fetch = client.get(filing.source_url)  # other EdgarErrors propagate (API maps them)
        except EdgarNotFoundError:
            results.append(_skipped(filing, "document_not_found"))
            continue
        if not _looks_like_html(fetch.body):
            results.append(_skipped(filing, "not_html"))
            continue
        blob_ref = store.put(fetch.body)
        with session_factory() as session, session.begin():
            result = store_indexed_document(
                session,
                filing=filing,
                fetch=fetch,
                blob_ref=blob_ref,
                config=config,
            )
        logger.info(
            "filing_indexed",
            extra={
                "accession": result.accession,
                "status": result.status,
                "chunks": result.chunk_count,
            },
        )
        results.append(result)
    return results
