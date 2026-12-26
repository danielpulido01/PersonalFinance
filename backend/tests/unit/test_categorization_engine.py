"""Merchant normalization, rule engine and metrics (pure). SYNTHETIC descriptions only."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from app.intelligence.categorization.engine import (
    Features,
    KeywordSpec,
    RuleSpec,
    RuleValidationError,
    SuggestionMethod,
    suggest,
    validate_keywords,
)
from app.intelligence.categorization.evaluation import evaluate, majority_baseline
from app.intelligence.categorization.merchant import normalize_description, tokenize
from app.intelligence.categorization.seed import DEFAULT_KEYWORDS, category_paths

GROCERIES = uuid.uuid4()
DINING = uuid.uuid4()
REFUNDS = uuid.uuid4()


def rule(name: str, category: uuid.UUID, *keywords: str, **kw: object) -> RuleSpec:
    return RuleSpec(
        id=uuid.uuid4(),
        name=name,
        category_id=category,
        priority=int(kw.pop("priority", 100)),  # type: ignore[call-overload]
        version=int(kw.pop("version", 1)),  # type: ignore[call-overload]
        keywords=keywords,
        **kw,  # type: ignore[arg-type]
    )


def test_normalization_drops_digits_accents_and_noise() -> None:
    n = normalize_description("POS Compra Café Demo #1234 **** 4242 REF:99AB")
    assert "1234" not in n.tokens and "4242" not in n.tokens and "99AB" not in n.tokens
    assert n.tokens == ("POS", "COMPRA", "CAFE", "DEMO", "REF")
    assert n.merchant == "CAFE DEMO"
    assert tokenize(None) == ()
    assert normalize_description("12345 6789").merchant is None


def test_rule_priority_and_reason_mentions_rule_version() -> None:
    features = Features.of("SYNTHETIC GROCERY CAFE #12", "credit_card", Decimal("-5"))
    low = rule("Groceries rule", GROCERIES, "GROCERY", priority=50, version=3)
    high = rule("Cafe rule", DINING, "CAFE", priority=10)
    s = suggest(features, [low, high])
    assert s is not None and s.category_id == DINING
    s = suggest(features, [low, rule("Cafe rule", DINING, "CAFE", priority=90)])
    assert s is not None and s.category_id == GROCERIES
    assert s.method is SuggestionMethod.RULE
    assert s.reason == 'Rule "Groceries rule" (v3, priority 50) matched "GROCERY"'
    assert s.model_version == f"rule:{low.id}:v3"


def test_rule_conditions_subtype_direction_and_all_mode() -> None:
    r = rule(
        "Card refunds",
        REFUNDS,
        "RETURN",
        "GROCERY",
        match_mode="all",
        account_subtype="credit_card",
        direction="inflow",
    )
    hit = Features.of("RETURN: SYNTHETIC GROCERY #12", "credit_card", Decimal("20.00"))
    s = suggest(hit, [r])
    assert s is not None
    assert "on a credit_card account" in s.reason and "for an inflow" in s.reason
    assert '"RETURN + GROCERY"' in s.reason
    assert suggest(Features.of("RETURN: SYNTHETIC GROCERY", "checking", Decimal(20)), [r]) is None
    assert (
        suggest(Features.of("RETURN: SYNTHETIC GROCERY", "credit_card", Decimal(-1)), [r]) is None
    )
    assert suggest(Features.of("RETURN ITEM", "credit_card", Decimal(1)), [r]) is None


def test_phrase_must_be_contiguous_whole_words() -> None:
    r = rule("Fresh", GROCERIES, "FRESH MARKET")
    assert suggest(Features.of("FRESH MARKET DEMO", None, None), [r]) is not None
    assert suggest(Features.of("MARKET FRESH", None, None), [r]) is None
    assert suggest(Features.of("FRESHMARKET", None, None), [r]) is None


def test_keyword_fallback_after_rules_and_none_when_nothing_matches() -> None:
    keywords = [KeywordSpec("GROCERY", GROCERIES)]
    s = suggest(Features.of("SYNTHETIC GROCERY", None, None), [], keywords)
    assert s is not None and s.method is SuggestionMethod.KEYWORD
    assert s.reason == 'Built-in keyword "GROCERY" (keywords-v1)'
    assert suggest(Features.of("UNKNOWN MERCHANT", None, None), [], keywords) is None


def test_rules_never_match_ids_or_card_numbers() -> None:
    with pytest.raises(RuleValidationError) as exc:
        validate_keywords(["4242 4242"])
    assert exc.value.code == "keyword_contains_digits"
    with pytest.raises(RuleValidationError):
        validate_keywords(["TXN-SYN-0001"])
    with pytest.raises(RuleValidationError):
        validate_keywords(["!!"])
    with pytest.raises(RuleValidationError):
        validate_keywords([])
    assert validate_keywords(["  fresh   market ", "Café", "FRESH MARKET"]) == (
        "FRESH MARKET",
        "CAFE",
    )


def test_seed_keywords_reference_existing_paths() -> None:
    paths = {f"{p}/{n}" if p else n for n, _g, p in category_paths()}
    assert all(path in paths for _phrase, path in DEFAULT_KEYWORDS)
    groups = {g.value for _n, g, _p in category_paths()}
    assert {"income", "consumption", "fee", "investment_income", "transfer"} <= groups


def test_metrics_macro_f1_coverage_and_review_rate() -> None:
    gold = ["a", "a", "b", "b"]
    pred: list[str | None] = ["a", "b", "b", None]
    m = evaluate(gold, pred)
    scores = {s.label: s for s in m.per_category}
    assert scores["a"].precision == Decimal("1.0000") and scores["a"].recall == Decimal("0.5000")
    assert scores["b"].precision == Decimal("0.5000") and scores["b"].recall == Decimal("0.5000")
    assert m.coverage == Decimal("0.7500") and m.review_rate == Decimal("0.2500")
    assert m.macro_f1 == Decimal("0.5834")  # (0.6667 + 0.5) / 2, half-even
    assert m.confusion[("b", "<review>")] == 1
    assert majority_baseline(["x", "y", "y"], 2) == ["y", "y"]
    assert majority_baseline([], 1) == [None]
    with pytest.raises(ValueError):
        evaluate(["a"], [])
