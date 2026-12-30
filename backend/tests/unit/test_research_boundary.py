"""Research code never imports private-schema modules (CLAUDE.md hard rule).

Two static (AST) checks:

* every research module imports only allowlisted ``app.*`` modules;
* the transitive ``app.*`` import closure of the research packages and research API modules
  (WI-22 assistant included) contains no private module (ledger, ingestion, sources, portfolio,
  intelligence, auth, private models), and no research source mentions the private schema.

The import-linter contract in ``pyproject.toml`` forbids the same imports; a test here keeps its
list of research API modules complete.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[2] / "app"
ALLOWED_PREFIXES = (
    "app.research",
    "app.core.base",
    "app.core.clock",
    "app.core.config",
    "app.core.db",
    # Settings and session factory dependencies (no authentication, no private data).
    "app.core.deps",
    "app.core.errors",
    # Outbound HTTP safety rules (allowed hosts, size limit, retry delays, rate limit).
    "app.core.http",
    # The retry loop of the SEC and FRED clients (imports only app.core.http).
    "app.core.retry",
    # Pure helpers with no private-schema access (used by the WI-20 FRED module).
    "app.core.money",
    "app.core.redaction",
    # Cursor encoding and page trimming.
    "app.core.pagination",
    # Base class of response models (imports only Pydantic).
    "app.core.read_model",
    # The public research API modules share helpers (CIK parsing, SEC client dependency).
    "app.api.research",
)
PRIVATE_MODULES = (
    "app.ledger",
    "app.ingestion",
    "app.portfolio",
    "app.intelligence",
    "app.auth",
    "app.jobs",
    "app.sources",
    "app.core.models",
    "app.core.workspaces",
    "app.core.storage",
    "app.models",
)
RESEARCH_API_FILES = sorted((APP_DIR / "api").glob("research*.py"))
RESEARCH_FILES = [*sorted((APP_DIR / "research").rglob("*.py")), *RESEARCH_API_FILES]
ASSISTANT_DIR = APP_DIR / "research" / "assistant"


def _app_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names if a.name.startswith("app")}
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app"):
            found.add(node.module)
            # ``from app.api import research`` style imports name submodules.
            for alias in node.names:
                candidate = f"{node.module}.{alias.name}"
                if _module_path(candidate) is not None:
                    found.add(candidate)
    return found


def _module_path(module: str) -> Path | None:
    base = APP_DIR.parent.joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.exists():
            return candidate
    return None


def _module_name(path: Path) -> str:
    rel = path.relative_to(APP_DIR.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _closure(start: list[Path]) -> set[str]:
    seen: set[str] = set()
    stack = [_module_name(p) for p in start]
    while stack:
        module = stack.pop()
        if module in seen:
            continue
        seen.add(module)
        path = _module_path(module)
        if path is None:
            continue
        stack.extend(_app_imports(path) - seen)
        # Importing a submodule imports its parent packages too.
        parts = module.split(".")
        stack.extend(".".join(parts[:i]) for i in range(2, len(parts)))
    return seen


def test_research_imports_only_public_modules() -> None:
    assert len(RESEARCH_FILES) > 5
    for path in RESEARCH_FILES:
        for module in _app_imports(path):
            assert module.startswith(ALLOWED_PREFIXES), (path.name, module)


def test_import_linter_contract_covers_every_research_module() -> None:
    config = tomllib.loads((APP_DIR.parent / "pyproject.toml").read_text(encoding="utf-8"))
    contracts = config["tool"]["importlinter"]["contracts"]
    (contract,) = [c for c in contracts if c["type"] == "forbidden"]
    expected = {"app.research", *(_module_name(p) for p in RESEARCH_API_FILES)}
    assert "app.api.research_macro" in expected
    assert set(contract["source_modules"]) == expected
    assert set(PRIVATE_MODULES) <= set(contract["forbidden_modules"])


def test_assistant_is_covered_by_the_scan() -> None:
    names = {p.name for p in RESEARCH_FILES if p.parent == ASSISTANT_DIR}
    assert {"service.py", "provider.py", "evidence.py", "prompt.py"} <= names


def test_research_import_closure_has_no_private_module() -> None:
    closure = _closure(RESEARCH_FILES)
    assert "app.research.assistant.service" in closure
    leaked = sorted(m for m in closure if m.startswith(PRIVATE_MODULES))
    assert leaked == []


def test_research_sources_never_reference_private_schema() -> None:
    pattern = re.compile(r"""["']private\.|schema\s*=\s*["']private|\bPRIVATE\b""")
    for path in RESEARCH_FILES:
        assert not pattern.search(path.read_text(encoding="utf-8")), path.name
