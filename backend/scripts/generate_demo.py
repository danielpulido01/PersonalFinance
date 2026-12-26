"""Regenerate the committed SYNTHETIC demo dataset (``demo/data``) and the recorded public-shaped
SEC/FRED replay files (``demo/public``).

Usage (from ``backend/``)::

    python -m uv run python scripts/generate_demo.py            # rewrite both directories
    python -m uv run python scripts/generate_demo.py --check    # exit 1 if anything drifted

Private-side files come from :mod:`app.demo.generator` (seeded, deterministic). The public
replay files are rendered from the synthetic WI-19/WI-21 fixture generators in
``tests/support`` plus two synthetic FRED-shaped series: every issuer, filing, number and
sentence is invented. ``tests/unit/test_demo_dataset.py`` fails if the committed files drift.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.demo.generator import DEFAULT_SEED, generate  # noqa: E402
from app.research.edgar.cik import (  # noqa: E402
    COMPANY_TICKERS_URL,
    companyfacts_url,
    filing_url,
    submissions_url,
)
from app.research.fred.client import FRED_BASE_URL  # noqa: E402
from tests.support import fred_fixtures as fred  # noqa: E402
from tests.support import sec_fixtures as sec  # noqa: E402
from tests.support.filing_fixtures import WIDGETS_DOCUMENTS  # noqa: E402

REPO = BACKEND.parent
DATA_DIR = REPO / "demo" / "data"
PUBLIC_DIR = REPO / "demo" / "public"

#: Synthetic FRED-shaped vintages: (realtime_start, realtime_end, observation date, value).
#: SYNCPI has a revision (2023-12 first 209.0, revised to 210.0); SYNGAP has a missing value
#: (FRED's "." marker) for its latest quarter.
FRED_SERIES: dict[str, dict[str, Any]] = {
    "SYNCPI": {
        "title": "Synthetic consumer price index (SYNTHETIC)",
        "units": "Index 2000=100",
        "frequency": "Monthly",
        "rows": [
            ("2023-01-12", "9999-12-31", "2022-12-01", "200.0"),
            ("2023-12-12", "9999-12-31", "2023-11-01", "208.5"),
            ("2024-01-11", "2024-02-12", "2023-12-01", "209.0"),
            ("2024-02-13", "9999-12-31", "2023-12-01", "210.0"),
        ],
    },
    "SYNGAP": {
        "title": "Synthetic output gap (SYNTHETIC)",
        "units": "Percent of potential output",
        "frequency": "Quarterly",
        "rows": [
            ("2023-04-27", "9999-12-31", "2022-10-01", "-0.8"),
            ("2023-04-27", "9999-12-31", "2023-01-01", "-0.5"),
            ("2023-07-27", "9999-12-31", "2023-04-01", "."),
        ],
    },
}


def _dump(data: Any) -> bytes:
    return (json.dumps(data, indent=1) + "\n").encode("utf-8")


def public_files() -> tuple[dict[str, bytes], dict[str, Any]]:
    files: dict[str, bytes] = {}
    responses: list[dict[str, Any]] = []

    def add(rel: str, body: bytes, url: str, content_type: str, **params: str) -> None:
        files[rel] = body
        responses.append(
            {"url": url, "params": params, "status": 200, "file": rel, "content_type": content_type}
        )

    for cik in (sec.WIDGETS_CIK, sec.RETAIL_CIK):
        name = f"submissions_CIK{cik}.json"
        add(f"sec/{name}", sec.render(name), submissions_url(cik), "application/json")
        name = f"companyfacts_CIK{cik}.json"
        add(f"sec/{name}", sec.render(name), companyfacts_url(cik), "application/json")
    add(
        "sec/company_tickers.json",
        sec.render("company_tickers.json"),
        COMPANY_TICKERS_URL,
        "application/json",
    )
    for accession, (doc, html) in sorted(WIDGETS_DOCUMENTS.items()):
        add(
            f"sec/filings/{accession}/{doc}",
            html.encode("utf-8"),
            filing_url(sec.WIDGETS_CIK, accession, doc),
            "text/html",
        )
    for series_id, spec in FRED_SERIES.items():
        meta = fred.series_payload(
            series_id, title=spec["title"], units=spec["units"], frequency=spec["frequency"]
        )
        add(
            f"fred/{series_id}_series.json",
            _dump(meta),
            f"{FRED_BASE_URL}/series",
            "application/json",
            series_id=series_id,
        )
        add(
            f"fred/{series_id}_observations.json",
            _dump(fred.vintage_observations_payload(spec["rows"])),
            f"{FRED_BASE_URL}/series/observations",
            "application/json",
            series_id=series_id,
        )
    manifest = {
        "synthetic": True,
        "notice": (
            "Recorded PUBLIC-SHAPED responses for offline replay (WI_PUBLIC_REPLAY_DIR). "
            "Issuers, filings, values and macro series are SYNTHETIC; shapes follow SEC EDGAR "
            "and FRED API v1 responses."
        ),
        "responses": responses,
    }
    return files, manifest


def write_public(out: Path) -> None:
    files, manifest = public_files()
    for rel, body in files.items():
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    (out / "manifest.json").write_bytes(_dump(manifest))


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != "README.md"
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if committed files drifted")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args()
    if not args.check:
        generate(DATA_DIR, seed=args.seed)
        write_public(PUBLIC_DIR)
        print(f"wrote {DATA_DIR} and {PUBLIC_DIR}")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        generate(Path(tmp) / "data", seed=args.seed)
        write_public(Path(tmp) / "public")
        for name, committed in (("data", DATA_DIR), ("public", PUBLIC_DIR)):
            if _snapshot(Path(tmp) / name) != _snapshot(committed):
                print(f"demo/{name} drifted: run scripts/generate_demo.py", file=sys.stderr)
                return 1
    print("demo dataset up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
