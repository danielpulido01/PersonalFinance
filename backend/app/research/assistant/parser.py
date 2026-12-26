"""Deterministic question parser: entity (CIK), metric, period, as-of date and scope.

No model is involved. The parser only recognizes watchlist issuers, the explicit metric
mapping of WI-19 (:data:`app.research.edgar.metrics.METRICS`) and known FRED series. Questions
about the owner's private finances are classified ``private`` and are never answered here
(research is public-only).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from app.research.assistant.schemas import ParsedQuestion
from app.research.edgar.cik import InvalidCikError, normalize_cik

MAX_QUESTION_LENGTH = 500


@dataclass(frozen=True)
class IssuerRef:
    cik: str
    name: str | None
    ticker: str | None = None
    label: str | None = None
    #: Further tickers from the synced SEC submissions metadata.
    tickers: tuple[str, ...] = ()


_PRIVATE_RE = re.compile(
    r"(?i)\b(?:my|our|mine)\s+(?:[a-z-]+\s+){0,2}(?:accounts?|portfolio|holdings?|positions?|"
    r"balances?|transactions?|spending|budget|cash\s*flow|income|salary|savings|"
    r"investments?|net\s+worth|trades?|statements?|card|loans?|debts?|expenses?|cost\s+basis)\b"
    r"|\bnet\s+worth\b|\b(?:should\s+i|do\s+i\s+own|i\s+own|i\s+hold)\b"
    r"|\bi\s+(?:spent|spend|paid|pay|bought|sold|earned|owe)\b"
)

#: metric key -> phrases (lower case, matched on word boundaries).
METRIC_PHRASES: Mapping[str, tuple[str, ...]] = {
    "operating_cash_flow": (
        "operating cash flow",
        "cash from operations",
        "cash flow from operations",
        "cash provided by operating activities",
        "cash from operating activities",
        "operating cash",
    ),
    "capex": (
        "capex",
        "capital expenditure",
        "capital expenditures",
        "capital spending",
        "purchases of property",
    ),
    "net_income": ("net income", "net loss", "net earnings", "profit", "earnings"),
    "revenue": ("revenue", "revenues", "sales", "top line", "turnover"),
}

#: FRED series id -> phrases.
SERIES_PHRASES: Mapping[str, tuple[str, ...]] = {
    "CPIAUCSL": ("cpi", "consumer price index", "consumer prices", "inflation"),
    "FEDFUNDS": ("fed funds", "federal funds", "policy rate"),
    "DGS10": ("10-year treasury", "10 year treasury", "ten-year treasury", "10-year yield"),
}

_COMPARISON_RE = re.compile(
    r"(?i)\b(?:grow|grew|growth|change[ds]?|increase[ds]?|decrease[ds]?|decline[ds]?|"
    r"compare[ds]?|comparison|versus|vs\.?|yoy|year[- ]over[- ]year|from\s+\d{4}\s+to)\b"
)
_YEAR_RE = re.compile(r"(?i)(?<![\d-])(?:fy\s?'?)?((?:19[5-9]|20\d)\d)(?![\d-])")
_CIK_RE = re.compile(r"(?i)\bcik\s*#?:?\s*(\d{1,10})\b")
_WORD_RE = re.compile(r"[a-z][a-z0-9'-]{2,}")
_NAME_SUFFIXES = frozenset(
    {"corp", "corporation", "inc", "incorporated", "co", "company", "holdings", "holding",
     "group", "ltd", "limited", "plc", "llc", "the", "sa", "ag", "nv"}
)  # fmt: skip
_STOP_TEXT = """
    a about above after again all also am an and any are as at be been before being below
    between both but by can could did do does doing during each few for from had has have
    having how i if in into is it its itself just me more most no nor not of off on once
    only or other our out over own same she should so some such than that the their them
    then there these they this those through to too under until up very was we were what
    when where which while who whom why will with would you your describe described explain
    tell say said says discuss discussed mention mentioned company company's filing filings
    report reported reports annual quarterly fiscal year years item part form
"""
_STOP_WORDS = frozenset(_STOP_TEXT.split())


def _phrase_in(text: str, phrase: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text) is not None


def _name_core(name: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _NAME_SUFFIXES]
    return " ".join(words)


def _match_issuer(
    question: str, lower: str, issuers: Sequence[IssuerRef], explicit_cik: str | None
) -> IssuerRef | None:
    by_cik = {i.cik: i for i in issuers}
    if explicit_cik is not None:
        return by_cik.get(explicit_cik, IssuerRef(explicit_cik, None))
    m = _CIK_RE.search(question)
    if m:
        try:
            cik = normalize_cik(m.group(1))
        except InvalidCikError:
            cik = None
        if cik is not None:
            return by_cik.get(cik, IssuerRef(cik, None))
    for issuer in issuers:
        for ticker in (issuer.ticker, *issuer.tickers):
            if ticker and re.search(
                rf"(?<![A-Za-z0-9]){re.escape(ticker)}(?![A-Za-z0-9])", question, re.I
            ):
                return issuer
    best: tuple[int, IssuerRef] | None = None
    for issuer in issuers:
        for name in (issuer.name, issuer.label):
            core = _name_core(name) if name else ""
            if core and _phrase_in(lower, core) and (best is None or len(core) > best[0]):
                best = (len(core), issuer)
    return best[1] if best else None


def _match_first(lower: str, table: Mapping[str, tuple[str, ...]]) -> str | None:
    for key, phrases in table.items():
        if any(_phrase_in(lower, p) for p in phrases):
            return key
    return None


def search_terms(lower: str, issuer: IssuerRef | None) -> str | None:
    """Content words of the question as an ``or`` websearch query (ranked by ts_rank_cd)."""
    exclude: set[str] = set()
    if issuer is not None:
        for name in (issuer.name, issuer.label, issuer.ticker, *issuer.tickers):
            if name:
                exclude |= set(re.findall(r"[a-z0-9]+", name.lower()))
    words: list[str] = []
    for word in _WORD_RE.findall(lower):
        word = word.strip("'-")
        if len(word) < 3 or word in _STOP_WORDS or word in exclude or word in words:
            continue
        words.append(word)
    if not words:
        return None
    return " or ".join(words[:12])


def parse_question(
    question: str,
    *,
    issuers: Sequence[IssuerRef],
    as_of: date,
    known_series: Iterable[str] = (),
    explicit_cik: str | None = None,
) -> ParsedQuestion:
    lower = " ".join(question.lower().split())
    if _PRIVATE_RE.search(lower):
        return ParsedQuestion(
            kind="private",
            as_of=as_of,
            reason="Questions about your private finances are not answered by public research.",
        )
    years = sorted({int(y) for y in _YEAR_RE.findall(question)})
    comparison = bool(_COMPARISON_RE.search(lower)) or len(years) >= 2
    years = years[-2:]

    series = _match_first(lower, SERIES_PHRASES)
    if series is None:
        known = {s.upper() for s in known_series}
        for token in re.findall(r"\b[A-Z][A-Z0-9]{3,}\b", question):
            if token in known:
                series = token
                break
    issuer = _match_issuer(question, lower, issuers, explicit_cik)
    metric = _match_first(lower, METRIC_PHRASES)

    if series is not None and issuer is None:
        return ParsedQuestion(
            kind="macro", as_of=as_of, series_id=series, fiscal_years=years, comparison=comparison
        )
    if issuer is None:
        return ParsedQuestion(
            kind="unsupported",
            as_of=as_of,
            metric=metric,
            fiscal_years=years,
            reason=(
                "No watchlist issuer or supported macro series was recognized in the question. "
                "Name a watchlist company (name, ticker or CIK) or choose one."
            ),
        )
    base = ParsedQuestion(
        kind="unsupported",
        as_of=as_of,
        cik=issuer.cik,
        issuer_name=issuer.name,
        fiscal_years=years,
        comparison=comparison,
    )
    if metric is not None:
        return base.model_copy(update={"kind": "numeric", "metric": metric})
    query = search_terms(lower, issuer)
    if query is None:
        return base.model_copy(
            update={"reason": "The question has no searchable terms or supported metric."}
        )
    return base.model_copy(update={"kind": "narrative", "search_query": query})
