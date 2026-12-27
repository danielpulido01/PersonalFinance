---
name: pattern-strategy
description: Implement the Strategy pattern (interchangeable algorithms behind one interface, chosen by the caller or configuration). Use when asked for Strategy, or when a conditional selects between ways of doing the same task.
---

# Strategy

Extract each way of doing a task into its own unit with a common signature, and give the chosen one to the code that needs it.

## Use it when
- A conditional picks between algorithms that share inputs and outputs, and variants keep being added.
- Callers, configuration or tests need to swap the algorithm.

## Prefer something simpler when
- There are two short, stable branches: keep the `if`.
- The variants differ only in data: use a parameter or lookup table.
- The object changes its own behaviour as it moves through stages: use `pattern-state`.
- The variants share a skeleton and differ in a few steps: consider `pattern-template-method`.

## Steps
1. Find the conditional, and check that all branches answer the same question.
2. Define the shared signature: a `Callable` alias if it is a single stateless operation, a `Protocol` if it has several methods or configuration.
3. Move each branch into its own function or class. Bind variant-specific settings at construction and keep them out of the shared signature.
4. Inject the strategy into the consumer.
5. Select it in one place, with an explicit error for an unknown name.
6. Delete the original conditional.

## Example
```python
from collections.abc import Callable, Mapping
from decimal import Decimal

FeePolicy = Callable[[Decimal], Decimal]


def no_fee(amount: Decimal) -> Decimal:
    return Decimal(0)


def percentage_fee(rate: Decimal, minimum: Decimal) -> FeePolicy:
    """Settings are bound here, so every policy keeps one signature."""

    def policy(amount: Decimal) -> Decimal:
        return max(amount * rate, minimum)

    return policy


POLICIES: Mapping[str, FeePolicy] = {
    "free": no_fee,
    "standard": percentage_fee(rate=Decimal("0.01"), minimum=Decimal("1")),
}


def policy_for(plan: str) -> FeePolicy:
    try:
        return POLICIES[plan]
    except KeyError:
        raise ValueError(f"unknown plan: {plan}") from None


def total_due(amount: Decimal, fee: FeePolicy) -> Decimal:
    return amount + fee(amount)


assert total_due(Decimal("500"), policy_for("standard")) == Decimal("505.00")
assert total_due(Decimal("50"), policy_for("standard")) == Decimal("51")
assert total_due(Decimal("50"), policy_for("free")) == Decimal("50")
try:
    policy_for("gold")
except ValueError as exc:
    assert str(exc) == "unknown plan: gold"
else:
    raise AssertionError("unknown plan accepted")
```

## Pitfalls
- A wide interface where some strategies ignore parameters.
- Falling back silently to a default for an unknown name.
- The consumer checking which strategy it was given.

## Done when
- A new variant is one new unit plus one registration.
- Shared contract tests run against every strategy, and the consumer is tested with a stub.

## In this repo
`FxProvider` and `PriceProvider` (`backend/app/market_data/providers.py`), `LLMProvider` (`backend/app/research/assistant/provider.py`) and `ResponseCache` (`backend/app/research/edgar/cache.py`) are swappable `Protocol`s. Reuse them where they apply.

Reference: https://refactoring.guru/design-patterns/strategy
