"""Research code never imports private-schema modules (CLAUDE.md hard rule)."""

from __future__ import annotations

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[2] / "app"
ALLOWED_PREFIXES = (
    "app.research",
    "app.core.base",
    "app.core.config",
    "app.core.db",
    "app.core.errors",
    # Pure helpers with no private-schema access (used by the WI-20 FRED module).
    "app.core.money",
    "app.core.redaction",
    # The public research API modules share helpers (CIK parsing, SEC client dependency).
    "app.api.research",
)
RESEARCH_FILES = [
    *sorted((APP_DIR / "research").rglob("*.py")),
    APP_DIR / "api" / "research.py",
    APP_DIR / "api" / "research_filings.py",
]


def _app_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names if a.name.startswith("app")}
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app"):
            found.add(node.module)
    return found


def test_research_imports_only_public_modules() -> None:
    assert len(RESEARCH_FILES) > 5
    for path in RESEARCH_FILES:
        for module in _app_imports(path):
            assert module.startswith(ALLOWED_PREFIXES), (path.name, module)
