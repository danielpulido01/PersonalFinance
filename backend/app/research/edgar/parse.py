"""Pure parsers for SEC-shaped JSON (submissions, companyfacts, company_tickers).

Malformed entries are skipped and counted, never guessed. Numeric values become ``Decimal``
(JSON is decoded with ``parse_float=Decimal``); non-finite values are rejected.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.research.edgar.cik import InvalidCikError, is_accession, normalize_cik

#: Filing forms persisted to ``research.filing`` (amendments are kept as separate filings).
FILING_FORMS: frozenset[str] = frozenset({"10-K", "10-K/A", "10-Q", "10-Q/A"})


class SecPayloadError(ValueError):
    """The document is not shaped like the expected SEC response."""


@dataclass(frozen=True)
class FilingRecord:
    accession: str
    form: str
    filing_date: date
    report_date: date | None
    accepted_at: datetime | None
    primary_document: str | None


@dataclass(frozen=True)
class Submissions:
    cik: str
    name: str
    tickers: tuple[str, ...]
    exchanges: tuple[str, ...]
    metadata: dict[str, Any]
    filings: tuple[FilingRecord, ...]
    #: Older filing pages (``filings.files``) not fetched in the MVP.
    additional_files: tuple[str, ...]
    skipped: int


@dataclass(frozen=True)
class FactRecord:
    taxonomy: str
    tag: str
    unit: str
    start: date | None
    end: date
    value: Decimal
    accession: str
    fiscal_year: int | None
    fiscal_period: str | None
    form: str
    filed: date
    frame: str | None

    def fact_hash(self, cik: str) -> str:
        """Identity of a reported fact. ``frame`` is excluded (SEC may reassign it)."""
        parts = [
            cik,
            self.taxonomy,
            self.tag,
            self.unit,
            self.start.isoformat() if self.start else "",
            self.end.isoformat(),
            _canonical(self.value),
            self.accession,
            str(self.fiscal_year) if self.fiscal_year is not None else "",
            self.fiscal_period or "",
            self.form,
            self.filed.isoformat(),
        ]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()


@dataclass(frozen=True)
class CompanyFacts:
    cik: str
    entity_name: str
    facts: tuple[FactRecord, ...]
    skipped: int
    #: Facts from forms outside :data:`FILING_FORMS` (e.g. 8-K, S-1), not persisted.
    other_forms: int = 0
    exact_duplicates: int = 0
    taxonomies: tuple[str, ...] = field(default=())


def _canonical(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "0") else text


def _date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | Decimal | str):
        return None
    try:
        result = Decimal(value) if not isinstance(value, Decimal) else value
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def _str(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _cik(value: Any) -> str:
    try:
        return normalize_cik(value)
    except InvalidCikError:
        raise SecPayloadError("bad_cik") from None


def parse_submissions(doc: Any) -> Submissions:
    if not isinstance(doc, Mapping) or not isinstance(doc.get("filings"), Mapping):
        raise SecPayloadError("not_submissions")
    cik = _cik(doc.get("cik"))
    name = _str(doc.get("name"))
    if name is None:
        raise SecPayloadError("missing_name")
    recent = doc["filings"].get("recent")
    if not isinstance(recent, Mapping):
        raise SecPayloadError("missing_recent")
    columns = {
        key: recent.get(key)
        for key in (
            "accessionNumber",
            "filingDate",
            "reportDate",
            "acceptanceDateTime",
            "form",
            "primaryDocument",
        )
    }
    accessions = columns["accessionNumber"]
    if not isinstance(accessions, list):
        raise SecPayloadError("missing_accessions")

    def column(key: str, i: int) -> Any:
        values = columns[key]
        return values[i] if isinstance(values, list) and i < len(values) else None

    filings: list[FilingRecord] = []
    seen: set[str] = set()
    skipped = 0
    for i, accession in enumerate(accessions):
        form = _str(column("form", i))
        if form not in FILING_FORMS:
            continue
        filed = _date(column("filingDate", i))
        if not isinstance(accession, str) or not is_accession(accession) or filed is None:
            skipped += 1
            continue
        if accession in seen:
            continue
        seen.add(accession)
        filings.append(
            FilingRecord(
                accession=accession,
                form=form,
                filing_date=filed,
                report_date=_date(column("reportDate", i)),
                accepted_at=_datetime(column("acceptanceDateTime", i)),
                primary_document=_str(column("primaryDocument", i)),
            )
        )

    def strings(key: str) -> tuple[str, ...]:
        raw = doc.get(key)
        return tuple(v for v in raw if isinstance(v, str)) if isinstance(raw, list) else ()

    files = doc["filings"].get("files")
    additional = (
        tuple(str(f.get("name")) for f in files if isinstance(f, Mapping) and f.get("name"))
        if isinstance(files, list)
        else ()
    )
    metadata = {
        key: doc.get(key)
        for key in (
            "entityType",
            "sic",
            "sicDescription",
            "fiscalYearEnd",
            "stateOfIncorporation",
            "category",
        )
        if isinstance(doc.get(key), str)
    }
    return Submissions(
        cik=cik,
        name=name,
        tickers=strings("tickers"),
        exchanges=strings("exchanges"),
        metadata=metadata,
        filings=tuple(filings),
        additional_files=additional,
        skipped=skipped,
    )


def _iter_fact_entries(
    facts: Mapping[str, Any],
) -> Iterator[tuple[str, str, str, Any]]:
    for taxonomy, concepts in facts.items():
        if not isinstance(concepts, Mapping):
            continue
        for tag, concept in concepts.items():
            units = concept.get("units") if isinstance(concept, Mapping) else None
            if not isinstance(units, Mapping):
                continue
            for unit, entries in units.items():
                if isinstance(entries, list):
                    for entry in entries:
                        yield str(taxonomy), str(tag), str(unit), entry


def parse_companyfacts(doc: Any) -> CompanyFacts:
    if not isinstance(doc, Mapping) or not isinstance(doc.get("facts"), Mapping):
        raise SecPayloadError("not_companyfacts")
    cik = _cik(doc.get("cik"))
    out: list[FactRecord] = []
    seen: set[str] = set()
    skipped = other_forms = duplicates = 0
    for taxonomy, tag, unit, entry in _iter_fact_entries(doc["facts"]):
        if not isinstance(entry, Mapping):
            skipped += 1
            continue
        form = _str(entry.get("form"))
        if form is not None and form not in FILING_FORMS:
            other_forms += 1
            continue
        end = _date(entry.get("end"))
        filed = _date(entry.get("filed"))
        value = _decimal(entry.get("val"))
        accession = entry.get("accn")
        start = _date(entry.get("start")) if entry.get("start") is not None else None
        fy = entry.get("fy")
        if (
            form is None
            or end is None
            or filed is None
            or value is None
            or not isinstance(accession, str)
            or not is_accession(accession)
            or (entry.get("start") is not None and start is None)
            or (start is not None and start > end)
        ):
            skipped += 1
            continue
        record = FactRecord(
            taxonomy=taxonomy,
            tag=tag,
            unit=unit,
            start=start,
            end=end,
            value=value,
            accession=accession,
            fiscal_year=fy if isinstance(fy, int) and not isinstance(fy, bool) else None,
            fiscal_period=_str(entry.get("fp")),
            form=form,
            filed=filed,
            frame=_str(entry.get("frame")),
        )
        digest = record.fact_hash(cik)
        if digest in seen:
            duplicates += 1
            continue
        seen.add(digest)
        out.append(record)
    return CompanyFacts(
        cik=cik,
        entity_name=_str(doc.get("entityName")) or "",
        facts=tuple(out),
        skipped=skipped,
        other_forms=other_forms,
        exact_duplicates=duplicates,
        taxonomies=tuple(str(t) for t in doc["facts"]),
    )


def parse_company_tickers(doc: Any) -> dict[str, tuple[str, str]]:
    """``company_tickers.json`` -> ``{TICKER: (cik, title)}``."""
    if not isinstance(doc, Mapping):
        raise SecPayloadError("not_company_tickers")
    out: dict[str, tuple[str, str]] = {}
    for row in doc.values():
        if not isinstance(row, Mapping):
            continue
        ticker = _str(row.get("ticker"))
        try:
            cik = normalize_cik(row.get("cik_str"))  # type: ignore[arg-type]
        except (InvalidCikError, TypeError):
            continue
        if ticker:
            out.setdefault(ticker.upper(), (cik, _str(row.get("title")) or ""))
    return out
