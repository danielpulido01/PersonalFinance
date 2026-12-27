"""Default category tree and built-in keyword map (synthetic-safe, generic words only).

Each workspace gets the tree once (``categories.ensure_categories``).
Categories are referenced here by ``"Root/Child"`` paths; the owner can rename, add or
deactivate categories afterwards (keywords pointing to inactive/renamed ones are skipped).
"""

from __future__ import annotations

from typing import Final

from app.ledger.enums import FlowGroup

#: ``(root name, flow group, children)``; children inherit the root's flow group.
DEFAULT_TREE: Final[tuple[tuple[str, FlowGroup, tuple[str, ...]], ...]] = (
    ("Income", FlowGroup.INCOME, ("Salary", "Interest", "Refunds", "Other income")),
    ("Investment income", FlowGroup.INVESTMENT_INCOME, ("Dividends", "Capital gains")),
    (
        "Living",
        FlowGroup.CONSUMPTION,
        (
            "Groceries",
            "Dining",
            "Housing",
            "Utilities",
            "Transport",
            "Travel",
            "Health",
            "Shopping",
            "Entertainment",
            "Subscriptions",
            "Education",
        ),
    ),
    ("Fees", FlowGroup.FEE, ("Bank fees", "Card fees", "Broker fees")),
    ("Taxes", FlowGroup.TAX, ()),
    ("Transfers", FlowGroup.TRANSFER, ("Card payment", "Internal transfer")),
    ("Investments", FlowGroup.INVESTMENT, ("Brokerage contribution",)),
    ("Other", FlowGroup.OTHER, ()),
)

#: Built-in keyword phrase -> category path, evaluated after user rules in this order.
DEFAULT_KEYWORDS: Final[tuple[tuple[str, str], ...]] = (
    ("PAYMENT THANK YOU", "Transfers/Card payment"),
    ("CARD PAYMENT", "Transfers/Card payment"),
    ("FEE", "Fees/Bank fees"),
    ("COMISION", "Fees/Bank fees"),
    ("TRANSFER", "Transfers/Internal transfer"),
    ("TRANSFERENCIA", "Transfers/Internal transfer"),
    ("SINPE", "Transfers/Internal transfer"),
    ("PAYROLL", "Income/Salary"),
    ("SALARY", "Income/Salary"),
    ("SALARIO", "Income/Salary"),
    ("DIVIDEND", "Investment income/Dividends"),
    ("INTEREST", "Income/Interest"),
    ("INTERESES", "Income/Interest"),
    ("RETURN", "Income/Refunds"),
    ("REFUND", "Income/Refunds"),
    ("TAX", "Taxes"),
    ("IMPUESTO", "Taxes"),
    ("GROCERY", "Living/Groceries"),
    ("SUPERMARKET", "Living/Groceries"),
    ("SUPERMERCADO", "Living/Groceries"),
    ("RESTAURANT", "Living/Dining"),
    ("CAFE", "Living/Dining"),
    ("COFFEE", "Living/Dining"),
    ("RENT", "Living/Housing"),
    ("ELECTRIC", "Living/Utilities"),
    ("WATER", "Living/Utilities"),
    ("INTERNET", "Living/Utilities"),
    ("TAXI", "Living/Transport"),
    ("FUEL", "Living/Transport"),
    ("GAS STATION", "Living/Transport"),
    ("AIRLINE", "Living/Travel"),
    ("HOTEL", "Living/Travel"),
    ("PHARMACY", "Living/Health"),
    ("CLINIC", "Living/Health"),
    ("STREAMING", "Living/Subscriptions"),
    ("CINEMA", "Living/Entertainment"),
)


def category_paths() -> list[tuple[str, FlowGroup, str | None]]:
    """Flattened ``(name, flow_group, parent name)`` in creation order (roots first)."""
    out: list[tuple[str, FlowGroup, str | None]] = []
    for root, group, children in DEFAULT_TREE:
        out.append((root, group, None))
        out.extend((child, group, root) for child in children)
    return out
