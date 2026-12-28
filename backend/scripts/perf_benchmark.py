"""Measure 1k-row CSV staging time and p95 of common queries on SYNTHETIC data.

Usage (from ``backend/``; Docker required, a throwaway PostgreSQL 17 container is started)::

    python -m uv run python scripts/perf_benchmark.py   # -> docs/evaluation/performance.md
    python -m uv run python scripts/perf_benchmark.py --runs 5 --repeats 100 --out perf.md

The demo dataset is loaded through the API first, then measurements run in-process.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from sqlalchemy import create_engine, select  # noqa: E402

from app.core.db import make_session_factory, transaction  # noqa: E402
from app.core.models import Workspace  # noqa: E402
from app.demo.ingest import ensure_session, ingest_demo  # noqa: E402
from tests.eval.performance import (  # noqa: E402
    DEPOSIT_QUERIES,
    add_deposit_year,
    measure_queries,
    measure_staging,
    render_markdown,
)
from tests.support.db import upgrade_head  # noqa: E402
from tests.support.demo import (  # noqa: E402
    DEMO_DATA,
    PASSWORD,
    demo_client,
    demo_settings,
)
from tests.support.imports import drain  # noqa: E402

DEFAULT_OUT = BACKEND.parent / "docs" / "evaluation" / "performance.md"


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthetic performance measurements.")
    parser.add_argument("--runs", type=int, default=3, help="1k-row staging runs")
    parser.add_argument("--rows", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=50, help="samples per query")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    from testcontainers.community.postgres import PostgresContainer

    with (
        PostgresContainer(
            "postgres:17-alpine",
            username="wi",
            password="wi-perf",  # noqa: S106 - throwaway local container
            dbname="wi_perf",
            driver="psycopg",
        ) as pg,
        tempfile.TemporaryDirectory() as tmp,
    ):
        url = pg.get_connection_url()
        upgrade_head(url)
        engine = create_engine(url, hide_parameters=True)
        factory = make_session_factory(engine)
        settings = demo_settings(url, Path(tmp))
        with demo_client(settings) as client:
            ensure_session(client, username="demo", password=PASSWORD, workspace_name="Perf demo")
            ingest_demo(client, DEMO_DATA, run_jobs=lambda: drain(factory, settings))
            profiles = client.get("/api/v1/import-profiles").json()
            profile = next(p["id"] for p in profiles if p["name"] == "Demo USD credit card (CSV)")
            account = client.post(
                "/api/v1/accounts",
                json={
                    "label": "Perf synthetic card",
                    "type": "liability",
                    "subtype": "credit_card",
                    "currency": "USD",
                },
            ).json()["id"]
            staging = [
                measure_staging(
                    client,
                    account_id=account,
                    profile_id=profile,
                    run_jobs=lambda: drain(factory, settings),
                    rows=args.rows,
                    seed=1000 + i,
                )
                for i in range(args.runs)
            ]
            queries = measure_queries(client, repeats=args.repeats)
            with transaction(factory) as session:
                add_deposit_year(session, session.scalars(select(Workspace.id)).one())
            queries += measure_queries(client, DEPOSIT_QUERIES, repeats=args.repeats)
        engine.dispose()
    meta = {
        "Date (UTC)": datetime.now(UTC).date().isoformat(),
        "Database": "PostgreSQL 17 (postgres:17-alpine, local Docker)",
        "Dataset": "demo/data (synthetic Q1 2026) + generated 1k-row card CSVs, then deposits "
        "on 40 dates of 2026 with daily prices and rates",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render_markdown(staging, queries, meta), encoding="utf-8", newline="\n")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
