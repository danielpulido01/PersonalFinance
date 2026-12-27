"""Load the SYNTHETIC demo dataset into a running stack through its HTTP API (idempotent).

Usage (from ``backend/``, stack running with a worker)::

    WI_DEMO_PASSWORD='a-long-local-demo-passphrase' \
      python -m uv run python scripts/ingest_demo.py --api http://127.0.0.1:8000

On a fresh install this performs the first-run setup (owner ``demo``, workspace "Synthetic
demo"); otherwise it logs in. Run it as often as you like: a second run changes nothing. For
offline public research data start the API with ``WI_PUBLIC_REPLAY_DIR=<repo>/demo/public``,
``WI_SEC_USER_AGENT`` and a synthetic ``WI_FRED_API_KEY`` (see demo/README.md).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx2

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.demo.ingest import DemoIngestError, ensure_session, ingest_demo  # noqa: E402

DEFAULT_DATA = BACKEND.parent / "demo" / "data"


def main() -> int:
    parser = argparse.ArgumentParser(description="Load the synthetic demo through the API.")
    parser.add_argument("--api", default="http://127.0.0.1:8000", help="API base URL")
    parser.add_argument("--username", default="demo")
    parser.add_argument("--workspace-name", default="Synthetic demo")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--no-research", action="store_true", help="skip SEC/FRED steps")
    parser.add_argument("--timeout", type=float, default=180.0, help="per-import parse timeout")
    args = parser.parse_args()
    password = os.environ.get("WI_DEMO_PASSWORD")
    if not password:
        print("Set WI_DEMO_PASSWORD (min. length enforced by the API).", file=sys.stderr)
        return 2
    base = args.api.rstrip("/")
    with httpx2.Client(base_url=base, headers={"Origin": base}, timeout=60.0) as client:
        try:
            ensure_session(
                client,
                username=args.username,
                password=password,
                workspace_name=args.workspace_name,
            )
            report = ingest_demo(
                client,
                args.data_dir,
                research=not args.no_research,
                timeout_seconds=args.timeout,
            )
        except DemoIngestError as exc:
            print(f"demo ingest failed: {exc}", file=sys.stderr)
            return 1
    print(json.dumps(report.steps, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
