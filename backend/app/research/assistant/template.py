"""Deterministic answers built only from cited facts, observations and calculations."""

from __future__ import annotations

from decimal import Decimal

from app.core.money import round_presentation
from app.research.assistant.evidence import EvidencePacket
from app.research.assistant.schemas import Calculation, Claim, Evidence
from app.research.edgar.metrics import METRICS


def fmt_amount(value: Decimal) -> str:
    """Thousands separators, full reported precision (no float conversion)."""
    text = format(value, ",f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def fmt_percent(value: Decimal) -> str:
    return format(round_presentation(value), ",f")


def _calc_claim(
    claims: list[Claim], pair: tuple[Evidence, Evidence], calcs: list[Calculation], what: str
) -> None:
    diff = next((c for c in calcs if c.kind == "difference"), None)
    pct = next((c for c in calcs if c.kind == "percent_change"), None)
    if diff is None:
        return
    earlier, later = pair
    unit = f" {diff.unit}" if diff.unit == "USD" else ""
    text = f"{what} changed by {fmt_amount(diff.result)}{unit}"
    ids = [diff.calculation_id]
    if pct is not None:
        text += f" ({fmt_percent(pct.result)}%)"
        ids.append(pct.calculation_id)
    claims.append(
        Claim(
            claim_id=f"claim-{len(claims) + 1}",
            text=text + ".",
            source_ids=[earlier.source_id, later.source_id],
            calculation_ids=ids,
        )
    )


def template_claims(packet: EvidencePacket) -> list[Claim]:
    claims: list[Claim] = []
    parsed = packet.parsed
    if parsed.kind == "numeric" and parsed.metric:
        label = METRICS[parsed.metric].label
        latest: list[Evidence] = []
        for ev in packet.evidence:
            if ev.value is None:
                continue
            original = ev.title.endswith("originally reported")
            if original:
                text = (
                    f"The amount originally reported for the fiscal year ended {ev.period_end} "
                    f"was {fmt_amount(ev.value)} USD ({ev.form} filed {ev.filed_date})."
                )
            else:
                latest.append(ev)
                text = (
                    f"{ev.issuer_name} reported {label.lower()} of {fmt_amount(ev.value)} USD "
                    f"for the fiscal year ended {ev.period_end} ({ev.form} filed "
                    f"{ev.filed_date})."
                )
            claims.append(
                Claim(claim_id=f"claim-{len(claims) + 1}", text=text, source_ids=[ev.source_id])
            )
        if len(latest) == 2 and packet.calculations:
            what = (
                f"{label} from the fiscal year ended {latest[0].period_end} to the fiscal year "
                f"ended {latest[1].period_end}"
            )
            _calc_claim(claims, (latest[0], latest[1]), packet.calculations, what)
    elif parsed.kind == "macro":
        for ev in packet.evidence:
            if ev.value is None:
                continue
            claims.append(
                Claim(
                    claim_id=f"claim-{len(claims) + 1}",
                    text=(
                        f"{ev.series_id} was {fmt_amount(ev.value)} ({ev.unit or 'units n/a'}) "
                        f"for {ev.observation_date} (vintage from {ev.vintage_date})."
                    ),
                    source_ids=[ev.source_id],
                )
            )
        if len(packet.evidence) == 2 and packet.calculations:
            a, b = packet.evidence
            what = f"From {a.observation_date} to {b.observation_date}, {a.series_id}"
            _calc_claim(claims, (a, b), packet.calculations, what)
    return claims
