"""Release documentation gates (WI-24): ADRs, architecture, calculations, runbook, threat model,
screenshots, drill record, README sections, changelog, version and outbound provider consistency.

These checks keep the shipped docs complete and their internal links valid; they read only
committed files (no network, no Docker).
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

from app import __version__
from app.providers import PROVIDERS

REPO = Path(__file__).resolve().parents[3]
DOCS = REPO / "docs"
README = REPO / "README.md"
LINK = re.compile(r"\]\(([^)\s]+)\)")

ADRS = {
    "001": "monolith",
    "002": "double-entry",
    "003": "local-first",
    "004": "immutable",
    "005": "valuation",
    "006": "llm",
    "007": "fx",
}
#: Provider named by ADR 006 ("Live requests go only to ...") -> key in ``app.providers``.
ADR_006_PROVIDERS = {
    "SEC": "sec_edgar",
    "FRED": "fred",
    "IBKR Flex": "ibkr_flex",
    "the optional model": "anthropic",
}
SCREENSHOTS = [
    "01-login",
    "02-overview-usd",
    "03-overview-crc",
    "04-transactions",
    "05-imports",
    "06-import-review-duplicates",
    "07-investments",
    "08-investments-missing-price",
    "09-research-cited-answer",
    "10-research-abstention",
    "11-settings",
]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _markdown_files() -> list[Path]:
    files = [README, REPO / "CHANGELOG.md", REPO / "demo" / "README.md"]
    files += sorted(p for p in DOCS.rglob("*.md") if p.name != "blueprint.md")
    return files


@pytest.mark.parametrize(("number", "slug"), sorted(ADRS.items()))
def test_adr_exists_with_required_sections(number: str, slug: str) -> None:
    matches = sorted((DOCS / "adr").glob(f"{number}-*.md"))
    assert len(matches) == 1, f"ADR {number} missing or duplicated"
    path = matches[0]
    assert slug in path.name
    text = _text(path)
    assert text.startswith(f"# ADR {number}:")
    assert "Status: Accepted" in text
    for section in ("## Context", "## Decision", "## Consequences"):
        assert section in text, f"{path.name} lacks {section}"
    assert path.name in _text(DOCS / "adr" / "README.md")


def test_architecture_has_module_map_and_diagrams() -> None:
    text = _text(DOCS / "architecture" / "README.md")
    assert text.count("```mermaid") >= 3
    assert "## Module map" in text
    app_modules = sorted(
        p.name for p in (REPO / "backend" / "app").iterdir() if (p / "__init__.py").is_file()
    )
    for module in app_modules:
        assert f"`{module}`" in text, f"module {module} missing from the module map"


def test_calculations_cover_every_metric_and_policy() -> None:
    text = _text(DOCS / "calculations" / "README.md").lower()
    for term in (
        "rounding",
        "round_half_even",
        "crc per usd",
        "as-of",
        "stale",
        "net worth",
        "cash balance",
        "operating income",
        "consumption",
        "household savings",
        "savings rate",
        "position quantity",
        "market value",
        "allocation",
        "external flow",
        "absolute gain",
        "exact twr",
        "modified dietz",
        "realized p&l",
        "unrealized p&l",
        "fifo",
        "known approximations",
    ):
        assert term in text, f"calculations doc lacks {term!r}"


def test_providers_allowed_by_adr_006_are_in_the_provider_table() -> None:
    """The Settings page lists what ADR 006 allows: neither may gain a provider alone."""
    text = " ".join(_text(next((DOCS / "adr").glob("006-*.md"))).split())
    sentence = re.search(r"Live requests go only to (.+?)\. Demo,", text)
    assert sentence, "ADR 006 no longer states the allowed providers; update this test"
    allowed = set(re.split(r", | and ", re.sub(r" \([^)]*\)", "", sentence[1])))
    assert allowed == set(ADR_006_PROVIDERS)
    assert {p.key for p in PROVIDERS} == set(ADR_006_PROVIDERS.values())


def test_runbook_covers_operations_and_connectors() -> None:
    text = _text(DOCS / "runbook" / "README.md")
    for heading in (
        "## 1. Setup",
        "## 2. Migrations",
        "## 3. Reset",
        "## 4. Backup and restore",
        "## 5. Connectors",
        "## 6. Troubleshooting",
    ):
        assert heading in text
    for setting in (
        "WI_SEC_USER_AGENT",
        "WI_FRED_API_KEY",
        "WI_IBKR_FLEX_TOKEN_FILE",
        "WI_IBKR_FLEX_QUERY_ID",
        "WI_BLOB_KEY_FILE",
        "scripts/backup_restore_drill.sh",
        "alembic upgrade head",
    ):
        assert setting in text, f"runbook lacks {setting}"


def test_drill_was_executed_and_recorded() -> None:
    text = _text(DOCS / "runbook" / "backup-restore-drill-log.md")
    assert "## Result: PASS" in text
    for check in ("wrong backup key", "truncated archive", "Table fingerprints", "API on the"):
        assert check in text
    assert (REPO / "scripts" / "backup_restore_drill.sh").is_file()


def test_threat_model_is_complete() -> None:
    text = _text(DOCS / "threat-model" / "threat-model.md")
    for threat in (
        "Raw files exposed",
        "Unauthorized local or network access",
        "Cross-site request forgery",
        "Secret leakage",
        "Malicious upload",
        "SQL injection",
        "Research prompt injection",
        "Accidental outbound disclosure",
        "Incorrect or misleading finance output",
        "Accidental deletion or corruption",
        "## Residual risks",
    ):
        assert threat in text, f"threat model lacks {threat!r}"
    assert not re.search(r"TODO\(WI-\d+", text), "threat model still has open WI TODOs"


def test_screenshots_exist_are_png_and_are_in_the_readme() -> None:
    readme = _text(README)
    shots = DOCS / "screenshots"
    for name in SCREENSHOTS:
        path = shots / f"{name}.png"
        assert path.is_file(), f"missing screenshot {name}"
        assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert f"docs/screenshots/{name}.png" in readme
    extra = {p.stem for p in shots.glob("*.png")} - set(SCREENSHOTS)
    assert not extra, f"unlisted screenshots: {sorted(extra)}"
    spec = _text(REPO / "frontend" / "e2e" / "screenshots.spec.ts")
    assert "SYNTHETIC" in spec
    for name in SCREENSHOTS:
        assert f'"{name}"' in spec, f"{name} is not produced by the Playwright spec"


def test_readme_has_release_sections() -> None:
    text = _text(README)
    for heading in (
        "## Features",
        "## Quick start",
        "## 3-minute demo walkthrough",
        "## Test and evaluation results",
        "## Known limitations",
        "## Synthetic-data policy",
    ):
        assert heading in text
    walkthrough = text.split("## 3-minute demo walkthrough", 1)[1].split("\n## ", 1)[0]
    for step in (
        "Import twice",
        "Review transfer",
        "Reconcile",
        "Switch currency",
        "Position snapshot",
        "Cited research answer",
        "Abstention",
        "Test run",
    ):
        assert f"**{step}**" in walkthrough, f"walkthrough lacks {step}"
    for item in range(1, 9):
        assert f"WI-S0{item}" in text


@pytest.mark.parametrize("path", _markdown_files(), ids=lambda p: str(p.relative_to(REPO)))
def test_relative_links_resolve(path: Path) -> None:
    for target in LINK.findall(_text(path)):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        file_part = target.split("#", 1)[0]
        assert (path.parent / file_part).exists(), f"{path.name}: broken link {target}"


def test_version_is_consistent_and_in_the_changelog() -> None:
    pyproject = tomllib.loads(_text(REPO / "backend" / "pyproject.toml"))
    package = json.loads(_text(REPO / "frontend" / "package.json"))
    assert pyproject["project"]["version"] == __version__ == package["version"]
    changelog = _text(REPO / "CHANGELOG.md")
    assert f"## [{__version__}]" in changelog
    assert f"releases/tag/v{__version__}" in changelog
