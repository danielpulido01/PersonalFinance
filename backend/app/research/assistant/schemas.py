"""Typed request, evidence, calculation and answer models of the research assistant.

Everything here is public research data. Decimals serialize as strings, dates as ISO.
Source IDs (``S1``, ``S2`` ...) and calculation IDs (``K1`` ...) are assigned in a
deterministic order for a given question and data, so they are stable across reruns, and each
source ID maps to a stored public row (fact, chunk or macro observation).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.money import DecimalStr

Scope = Literal["public_research"]
QuestionKind = Literal["numeric", "narrative", "macro", "unsupported", "private"]
SourceKind = Literal["fact", "chunk", "macro_observation"]
CalculationKind = Literal["difference", "percent_change"]
AnswerMode = Literal["model", "template", "evidence", "abstention"]
RunStatus = Literal["answered", "evidence_only", "abstained"]

PUBLIC_SCOPE: Scope = "public_research"
SOURCE_ID_PATTERN = r"^S[0-9]{1,3}$"
CALCULATION_ID_PATTERN = r"^K[0-9]{1,3}$"


class ParsedQuestion(BaseModel):
    """Deterministic parse of a question into entity, metric, period, as-of date and scope."""

    model_config = ConfigDict(frozen=True)

    kind: QuestionKind
    scope: Scope = PUBLIC_SCOPE
    as_of: date
    cik: str | None = None
    issuer_name: str | None = None
    metric: str | None = None
    fiscal_years: list[int] = Field(default_factory=list)
    comparison: bool = False
    series_id: str | None = None
    search_query: str | None = None
    reason: str | None = None


class Evidence(BaseModel):
    """One public source supplied to the answer, with provenance for its citation."""

    source_id: str = Field(pattern=SOURCE_ID_PATTERN)
    kind: SourceKind
    title: str
    source_url: str | None = None
    retrieved_at: datetime | None = None
    # Structured value (facts and macro observations).
    value: DecimalStr | None = None
    unit: str | None = None
    # SEC provenance (facts and chunks).
    cik: str | None = None
    issuer_name: str | None = None
    accession: str | None = None
    form: str | None = None
    filed_date: date | None = None
    tag: str | None = None
    metric: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    fact_id: uuid.UUID | None = None
    # True for the superseded, originally reported value of a restated fact.
    is_original: bool = False
    # Filing passage (chunks): untrusted quoted text, never instructions.
    chunk_id: uuid.UUID | None = None
    filing_revision_id: uuid.UUID | None = None
    section: str | None = None
    section_title: str | None = None
    quote: str | None = None
    quote_start: int | None = None
    quote_end: int | None = None
    # FRED provenance (macro observations).
    series_id: str | None = None
    observation_date: date | None = None
    vintage_date: date | None = None


class Calculation(BaseModel):
    """A deterministic calculation over cited structured sources (full precision)."""

    calculation_id: str = Field(pattern=CALCULATION_ID_PATTERN)
    kind: CalculationKind
    description: str
    formula: str
    inputs: list[str]
    result: DecimalStr
    unit: str


class Claim(BaseModel):
    claim_id: str
    text: str
    source_ids: list[str]
    calculation_ids: list[str] = Field(default_factory=list)


class ModelInfo(BaseModel):
    used: bool
    model_id: str | None = None
    prompt_version: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    rejected_reason: str | None = None


class ResearchAnswer(BaseModel):
    """Structured answer: claims with resolvable source/calculation IDs, or an abstention."""

    status: RunStatus
    mode: AnswerMode
    scope: Scope = PUBLIC_SCOPE
    as_of_date: date
    question: str = Field(description="The question as stored (redacted, public-only)")
    parsed: ParsedQuestion
    claims: list[Claim]
    evidence: list[Evidence]
    calculations: list[Calculation]
    limitations: list[str]
    abstention_reason: str | None = None
    retrieval_version: str
    model: ModelInfo


# --- strict model output contract (blueprint 8, step 4) ------------------------------------


class ModelClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=600)
    source_ids: list[str] = Field(min_length=1, max_length=8)
    calculation_ids: list[str] = Field(default_factory=list, max_length=8)


class ModelAnswer(BaseModel):
    """``{claims:[{text, source_ids, calculation_ids}], limitations, as_of_date}``."""

    model_config = ConfigDict(extra="forbid")

    claims: list[ModelClaim] = Field(max_length=10)
    limitations: list[str] = Field(default_factory=list, max_length=10)
    as_of_date: date | None = None


#: JSON schema sent as the structured-output format (validated again with ``ModelAnswer``).
MODEL_OUTPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "source_ids": {"type": "array", "items": {"type": "string"}},
                    "calculation_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["text", "source_ids", "calculation_ids"],
                "additionalProperties": False,
            },
        },
        "limitations": {"type": "array", "items": {"type": "string"}},
        "as_of_date": {"type": "string"},
    },
    "required": ["claims", "limitations", "as_of_date"],
    "additionalProperties": False,
}


class CitationRead(BaseModel):
    """A persisted ``research.citation`` row (one cited source of one claim)."""

    citation_id: uuid.UUID
    claim_id: str
    source_kind: str
    filing_revision_id: uuid.UUID | None
    chunk_id: uuid.UUID | None
    fact_id: uuid.UUID | None
    series_id: str | None
    observation_date: date | None
    source_url: str | None
    quoted_span: str | None
    span_start: int | None
    span_end: int | None
    retrieval_date: date
