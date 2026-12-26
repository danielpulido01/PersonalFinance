"""Classification metrics for the categorization baseline (pure, no dependencies).

``None`` predictions are abstentions: they count as "sent to review", reduce coverage and
count as misses for recall, but do not count against any category's precision.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

_Q = Decimal("0.0001")


def _ratio(num: int, den: int) -> Decimal | None:
    if den == 0:
        return None
    return (Decimal(num) / Decimal(den)).quantize(_Q, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class CategoryScore:
    label: str
    support: int
    precision: Decimal | None
    recall: Decimal | None
    f1: Decimal | None


@dataclass(frozen=True)
class Metrics:
    n: int
    accuracy: Decimal | None
    macro_f1: Decimal | None
    coverage: Decimal | None
    review_rate: Decimal | None
    per_category: tuple[CategoryScore, ...]
    confusion: dict[tuple[str, str], int]


def _f1(p: Decimal | None, r: Decimal | None) -> Decimal | None:
    if p is None or r is None:
        return None
    if p + r == 0:
        return Decimal("0.0000")
    return (2 * p * r / (p + r)).quantize(_Q, rounding=ROUND_HALF_EVEN)


def evaluate(gold: Sequence[str], predicted: Sequence[str | None]) -> Metrics:
    """Macro F1 over gold labels, per-category P/R, coverage and review rate."""
    if len(gold) != len(predicted):
        raise ValueError("gold and predicted must have the same length")
    n = len(gold)
    covered = sum(1 for p in predicted if p is not None)
    correct = sum(1 for g, p in zip(gold, predicted, strict=True) if g == p)
    confusion: Counter[tuple[str, str]] = Counter(
        (g, p if p is not None else "<review>") for g, p in zip(gold, predicted, strict=True)
    )
    scores: list[CategoryScore] = []
    for label in sorted(set(gold)):
        tp = confusion[(label, label)]
        predicted_as = sum(1 for p in predicted if p == label)
        support = sum(1 for g in gold if g == label)
        precision = _ratio(tp, predicted_as)
        recall = _ratio(tp, support)
        # A category never predicted has precision 0 for F1 purposes (it found nothing).
        f1 = _f1(precision if precision is not None else Decimal(0), recall)
        scores.append(CategoryScore(label, support, precision, recall, f1))
    f1s = [s.f1 for s in scores if s.f1 is not None]
    macro = (
        (sum(f1s, Decimal(0)) / Decimal(len(f1s))).quantize(_Q, rounding=ROUND_HALF_EVEN)
        if f1s
        else None
    )
    return Metrics(
        n=n,
        accuracy=_ratio(correct, n),
        macro_f1=macro,
        coverage=_ratio(covered, n),
        review_rate=_ratio(n - covered, n),
        per_category=tuple(scores),
        confusion=dict(confusion),
    )


def majority_baseline(train_labels: Sequence[str], n: int) -> list[str | None]:
    """Predict the most frequent training label for every item (ties: alphabetical)."""
    if not train_labels:
        return [None] * n
    counts = Counter(train_labels)
    top = min(counts, key=lambda k: (-counts[k], k))
    return [top] * n
