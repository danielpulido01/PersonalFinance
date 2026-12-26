"""Grounding checks for answers (model output and deterministic templates alike).

A claim is accepted only when:

* it cites at least one supplied source, and every source/calculation ID resolves to the
  evidence packet of this run;
* it contains no URL or markup (model output never introduces links or commands);
* every quantity in it (outside dates, years, form names and the cited units/titles) matches,
  at the written precision, a cited fact/observation value or a cited calculation result.
  Percentages must match a percent calculation (or a percent-unit observation). A quantitative
  claim citing only filing passages is rejected. A number written with an explicit minus must
  match a negative value;
* when every cited change calculation points the same way, the claim does not describe the
  change with only the opposite direction ("fell 25.00%" for a +25 % change).

Any failure rejects the whole model answer; the caller then falls back to the deterministic
answer or the raw cited evidence (never an invented answer).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from decimal import Decimal

from pydantic import ValidationError

from app.research.assistant.evidence import EvidencePacket
from app.research.assistant.numbers import extract_quantities, unsupported_quantities
from app.research.assistant.schemas import Calculation, Claim, ModelAnswer

_UNSAFE_RE = re.compile(r"(?i)https?://|www\.|<[a-z/!]|javascript:|\]\(")
_RISE_RE = re.compile(
    r"(?i)\b(?:rose|rise[sn]?|rising|increas(?:e|ed|es|ing)|gr[eo]w(?:n|s|th|ing)?|"
    r"climb(?:ed|s|ing)?|gain(?:ed|s)?|up|higher|jump(?:ed|s)?|improv(?:e|ed|es|ing))\b"
)
_FALL_RE = re.compile(
    r"(?i)\b(?:f[ae]ll(?:en|s|ing)?|decreas(?:e|ed|es|ing)|declin(?:e|ed|es|ing)|"
    r"dropp?(?:ed|s|ing)?|down|lower|shr[ai]nk(?:s|ing)?|shrunk|"
    r"contract(?:ed|ion)|reduc(?:e|ed|es|tion|ing)|plung(?:e|ed|es))\b"
)
MAX_LIMITATION_CHARS = 400


class GroundingError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _strip_known_text(text: str, strings: Sequence[str]) -> str:
    for s in sorted({s for s in strings if s}, key=len, reverse=True):
        text = text.replace(s, " ")
    return text


def check_claim(claim: Claim, packet: EvidencePacket) -> None:
    sources = packet.by_id()
    calcs = {c.calculation_id: c for c in packet.calculations}
    if not claim.source_ids:
        raise GroundingError(f"{claim.claim_id}: no source cited")
    unknown = [s for s in claim.source_ids if s not in sources]
    unknown += [k for k in claim.calculation_ids if k not in calcs]
    if unknown:
        raise GroundingError(f"{claim.claim_id}: unknown source/calculation id {unknown[0]!r}")
    if _UNSAFE_RE.search(claim.text):
        raise GroundingError(f"{claim.claim_id}: links or markup are not allowed in claims")

    cited = [sources[s] for s in claim.source_ids]
    cited_calcs = [calcs[k] for k in claim.calculation_ids]
    for calc in cited_calcs:
        if not set(calc.inputs) <= set(claim.source_ids):
            raise GroundingError(
                f"{claim.claim_id}: calculation {calc.calculation_id} inputs are not cited"
            )
    text = _strip_known_text(
        claim.text,
        [
            *(e.unit or "" for e in cited),
            *(e.title for e in cited),
            *(e.issuer_name or "" for e in cited),
        ],
    )
    _check_direction(claim, text, cited_calcs)
    quantities = extract_quantities(text)
    if not quantities:
        return
    structured = [e for e in cited if e.kind in ("fact", "macro_observation")]
    if not structured and not cited_calcs:
        raise GroundingError(
            f"{claim.claim_id}: quantitative claim without a cited fact, observation or calculation"
        )
    values: list[Decimal] = [e.value for e in structured if e.value is not None]
    percents: list[Decimal] = [
        e.value
        for e in structured
        if e.value is not None and e.unit and "percent" in e.unit.lower()
    ]
    for calc in cited_calcs:
        (percents if calc.unit == "percent" else values).append(calc.result)
    bad = unsupported_quantities(text, values, percents)
    if bad:
        raise GroundingError(
            f"{claim.claim_id}: quantity {bad[0]!r} does not match the cited facts/calculations"
        )


def _check_direction(claim: Claim, text: str, cited_calcs: Sequence[Calculation]) -> None:
    """Reject a claim whose direction words contradict every cited change calculation.

    Conservative: only applies when all cited calculations share a non-zero sign and the text
    uses only opposite-direction words (mixed wording, e.g. "rose despite lower costs", passes).
    """
    signs = {calc.result > 0 for calc in cited_calcs if calc.result != 0}
    if len(signs) != 1:
        return
    positive = signs.pop()
    rises, falls = bool(_RISE_RE.search(text)), bool(_FALL_RE.search(text))
    if (positive and falls and not rises) or (not positive and rises and not falls):
        raise GroundingError(
            f"{claim.claim_id}: direction of change contradicts the cited calculations"
        )


def check_claims(claims: Sequence[Claim], packet: EvidencePacket) -> None:
    for claim in claims:
        check_claim(claim, packet)


def parse_model_answer(raw: str, packet: EvidencePacket) -> tuple[list[Claim], list[str]]:
    """Validate strict JSON model output; return grounded claims and limitations."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        raise GroundingError("model output is not valid JSON") from None
    try:
        answer = ModelAnswer.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        raise GroundingError(f"model output does not match the schema ({loc})") from None
    if answer.as_of_date is not None and answer.as_of_date != packet.parsed.as_of:
        raise GroundingError("model output as_of_date differs from the requested as-of date")
    if not answer.claims:
        raise GroundingError("model output has no claims")
    claims = [
        Claim(
            claim_id=f"claim-{i}",
            text=c.text.strip(),
            source_ids=list(dict.fromkeys(c.source_ids)),
            calculation_ids=list(dict.fromkeys(c.calculation_ids)),
        )
        for i, c in enumerate(answer.claims, start=1)
    ]
    check_claims(claims, packet)
    limitations: list[str] = []
    for item in answer.limitations:
        item = item.strip()
        if not item:
            continue
        if _UNSAFE_RE.search(item) or len(item) > MAX_LIMITATION_CHARS:
            raise GroundingError("model limitation contains links/markup or is too long")
        limitations.append(item)
    return claims, limitations
