"""Full-text search over indexed filing chunks (PostgreSQL FTS baseline, blueprint 8).

* Query: ``websearch_to_tsquery('english', q)`` (quoted phrases, ``-exclusions``, ``or``)
  against the generated, GIN-indexed ``research.chunk.search_vector``.
* Scope: chunks of the current index version, of the newest indexed revision of each filing.
* Filters: issuer CIK, form, report period end range, and ``as_of`` (only filings *filed* on
  or before that date, for point-in-time research).
* Order: ``ts_rank_cd`` descending, then chunk id; keyset cursor pagination on that pair.
* Excerpts: ``ts_headline`` with private control-character markers, parsed into plain text +
  highlight ranges, with offsets into the extracted document text. Clients render the text
  escaped (the excerpt is untrusted quoted filing text, never markup).
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import REAL, Float, and_, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import REGCONFIG, distinct_on
from sqlalchemy.orm import Session

from app.research.filings.chunking import DEFAULT_CHUNK_CONFIG
from app.research.models import SEARCH_CONFIG, Chunk, Filing, FilingRevision, Issuer

MAX_LIMIT = 50
DEFAULT_LIMIT = 10
_START_SEL = "\x02"
_STOP_SEL = "\x03"
_HEADLINE_OPTIONS = (
    f"StartSel={_START_SEL}, StopSel={_STOP_SEL}, MaxWords=45, MinWords=20, ShortWord=2,"
    " MaxFragments=0"
)


class InvalidCursorError(ValueError):
    code = "invalid_cursor"


@dataclass(frozen=True)
class SearchFilters:
    cik: str | None = None
    form: str | None = None
    as_of: date | None = None
    period_end_from: date | None = None
    period_end_to: date | None = None
    section: str | None = None


@dataclass(frozen=True)
class Excerpt:
    text: str
    start_offset: int  # into the extracted document text
    end_offset: int
    highlights: tuple[tuple[int, int], ...]  # [start, end) within ``text``


@dataclass(frozen=True)
class SearchHit:
    chunk_id: uuid.UUID
    score: float
    section: str | None
    section_title: str | None
    ordinal: int
    start_offset: int
    end_offset: int
    accession: str
    cik: str
    issuer_name: str
    form: str
    filed_date: date
    report_period_end: date | None
    source_url: str
    revision_id: uuid.UUID
    content_hash: str
    retrieved_at: datetime
    excerpt: Excerpt


@dataclass(frozen=True)
class SearchPage:
    hits: list[SearchHit]
    next_cursor: str | None
    index_version: str


def _fingerprint(q: str, filters: SearchFilters, index_version: str) -> str:
    raw = json.dumps(
        [q, index_version, *[str(v) for v in filters.__dict__.values()]], sort_keys=True
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def encode_cursor(score: float, chunk_id: uuid.UUID, fingerprint: str) -> str:
    payload = json.dumps({"s": repr(score), "id": str(chunk_id), "f": fingerprint})
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(cursor: str, fingerprint: str) -> tuple[float, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data: Any = json.loads(base64.urlsafe_b64decode(padded.encode()))
        score = float(data["s"])
        chunk_id = uuid.UUID(str(data["id"]))
        same_query = data["f"] == fingerprint
    except (ValueError, KeyError, TypeError):
        raise InvalidCursorError from None
    if not same_query:  # a cursor only continues the query (and filters) it came from
        raise InvalidCursorError
    return score, chunk_id


def parse_headline(marked: str) -> tuple[str, tuple[tuple[int, int], ...]]:
    """Split ``ts_headline`` output into plain text and highlight ranges."""
    out: list[str] = []
    ranges: list[tuple[int, int]] = []
    length = 0
    open_at: int | None = None
    for ch in marked:
        if ch == _START_SEL:
            open_at = length
        elif ch == _STOP_SEL:
            if open_at is not None and length > open_at:
                ranges.append((open_at, length))
            open_at = None
        else:
            out.append(ch)
            length += 1
    return "".join(out), tuple(ranges)


def _excerpt(chunk_text: str, chunk_start: int, marked: str | None) -> Excerpt:
    plain, ranges = parse_headline(marked or "")
    local = chunk_text.find(plain) if plain else -1
    if local < 0:  # defensive: fall back to the chunk head without highlights
        plain, ranges, local = chunk_text[:300], (), 0
    return Excerpt(
        text=plain,
        start_offset=chunk_start + local,
        end_offset=chunk_start + local + len(plain),
        highlights=ranges,
    )


def _config() -> Any:
    return cast(literal(SEARCH_CONFIG), REGCONFIG)


def newest_revision_ids(index_version: str) -> Any:
    """Subquery: id of the newest revision per accession that has chunks of ``index_version``."""
    has_chunks = (
        select(Chunk.id)
        .where(Chunk.filing_revision_id == FilingRevision.id, Chunk.index_version == index_version)
        .exists()
    )
    return (
        select(FilingRevision.id)
        .where(has_chunks)
        .ext(distinct_on(FilingRevision.accession))
        .order_by(FilingRevision.accession, FilingRevision.fetched_at.desc(), FilingRevision.id)
    )


def search_chunks(
    session: Session,
    q: str,
    filters: SearchFilters | None = None,
    *,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    index_version: str = DEFAULT_CHUNK_CONFIG.index_version,
) -> SearchPage:
    filters = filters or SearchFilters()
    limit = max(1, min(limit, MAX_LIMIT))
    fingerprint = _fingerprint(q, filters, index_version)
    after = decode_cursor(cursor, fingerprint) if cursor else None

    tsquery = func.websearch_to_tsquery(_config(), q)
    rank = func.ts_rank_cd(Chunk.search_vector, tsquery)
    stmt = (
        select(
            Chunk,
            cast(rank, Float).label("score"),
            Filing,
            Issuer.name,
            FilingRevision,
        )
        .join(FilingRevision, FilingRevision.id == Chunk.filing_revision_id)
        .join(Filing, Filing.accession == FilingRevision.accession)
        .join(Issuer, Issuer.cik == Filing.cik)
        .where(
            Chunk.search_vector.op("@@")(tsquery),
            Chunk.index_version == index_version,
            FilingRevision.id.in_(newest_revision_ids(index_version)),
        )
    )
    if filters.cik:
        stmt = stmt.where(Filing.cik == filters.cik)
    if filters.form:
        stmt = stmt.where(Filing.form == filters.form)
    if filters.as_of:
        stmt = stmt.where(Filing.filed_date <= filters.as_of)
    if filters.period_end_from:
        stmt = stmt.where(Filing.report_period_end >= filters.period_end_from)
    if filters.period_end_to:
        stmt = stmt.where(Filing.report_period_end <= filters.period_end_to)
    if filters.section:
        stmt = stmt.where(Chunk.section == filters.section)
    if after is not None:
        score, last_id = after
        # Compare at real (float4) precision, the type ts_rank_cd returns.
        bound = cast(literal(score, Float), REAL)
        stmt = stmt.where(or_(rank < bound, and_(rank == bound, Chunk.id > last_id)))
    stmt = stmt.order_by(rank.desc(), Chunk.id).limit(limit + 1)
    rows = session.execute(stmt).all()

    page = rows[:limit]
    headlines: dict[uuid.UUID, str] = {}
    if page:
        ids = [r[0].id for r in page]
        headline = func.ts_headline(_config(), Chunk.text, tsquery, _HEADLINE_OPTIONS)
        headline_rows = session.execute(select(Chunk.id, headline).where(Chunk.id.in_(ids)))
        headlines = {chunk_id: text for chunk_id, text in headline_rows}
    hits = [
        SearchHit(
            chunk_id=chunk.id,
            score=float(score),
            section=chunk.section,
            section_title=chunk.section_title,
            ordinal=chunk.ordinal,
            start_offset=chunk.start_offset,
            end_offset=chunk.end_offset,
            accession=filing.accession,
            cik=filing.cik,
            issuer_name=issuer_name,
            form=filing.form,
            filed_date=filing.filed_date,
            report_period_end=filing.report_period_end,
            source_url=filing.source_url,
            revision_id=revision.id,
            content_hash=revision.content_hash,
            retrieved_at=revision.fetched_at,
            excerpt=_excerpt(chunk.text, chunk.start_offset, headlines.get(chunk.id)),
        )
        for chunk, score, filing, issuer_name, revision in page
    ]
    next_cursor = None
    if len(rows) > limit and page:
        last_chunk, last_score = page[-1][0], page[-1][1]
        next_cursor = encode_cursor(float(last_score), last_chunk.id, fingerprint)
    return SearchPage(hits=hits, next_cursor=next_cursor, index_version=index_version)
