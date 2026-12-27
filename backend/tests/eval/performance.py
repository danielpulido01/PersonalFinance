"""Performance measurements on SYNTHETIC data (blueprint section 10 "Performance").

* **1k-row CSV staging**: upload of a generated 1,000-row card CSV (``POST /imports``) plus its
  worker parse job until the batch is ready for review - excluding network, as in the
  blueprint's provisional goal (< 5 s).
* **Common read queries**: p50/p95 over repeated in-process requests on the loaded demo
  (provisional goal < 500 ms).

Used by ``scripts/perf_benchmark.py`` (writes ``docs/evaluation/performance.md``) and by a
small integration smoke test. Numbers depend on the machine; the report records where they
were measured. Nothing is tuned here - measure first.
"""

from __future__ import annotations

import csv
import io
import platform
import random
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx2

V1 = "/api/v1"
STAGING_GOAL_SECONDS = 5.0
QUERY_GOAL_MS = 500.0

#: (label, path) of common read queries on the demo workspace.
COMMON_QUERIES: tuple[tuple[str, str], ...] = (
    ("accounts", "/accounts"),
    ("import history", "/imports"),
    ("transactions (page)", "/transactions"),
    ("transaction review (page)", "/transactions/review"),
    ("cash flow Q1 (USD)", "/finance/cash-flow?start=2026-01-01&end=2026-03-31&currency=USD"),
    ("net worth (CRC)", "/finance/net-worth?as_of=2026-03-31&currency=CRC"),
    ("holdings (USD)", "/portfolio/holdings?as_of=2026-03-31&currency=USD"),
    ("performance Q1", "/portfolio/performance?start=2025-12-31&end=2026-03-31&currency=USD"),
    ("FX series", "/market-data/fx?pair=USD/CRC&start=2026-01-01&end=2026-03-31"),
)


def synthetic_card_csv(rows: int = 1000, seed: int = 1000) -> bytes:
    """A SYNTHETIC card export (demo card layout) with ``rows`` unique transactions."""
    rng = random.Random(seed)  # noqa: S311 - synthetic data
    merchants = ("SYNTHETIC GROCERY", "DEMO CAFE", "FICTIONAL BOOKSTORE", "DEMO FUEL")
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(
        ["Transaction Date", "Posted Date", "Description", "Amount", "Currency", "Transaction ID"]
    )
    start = date(2025, 1, 1)
    for i in range(rows):
        day = start + timedelta(days=i % 330)
        amount = Decimal(rng.randint(100, 25000)) / 100
        writer.writerow(
            [
                day.strftime("%m/%d/%Y"),
                (day + timedelta(days=1)).strftime("%m/%d/%Y"),
                merchants[rng.randrange(len(merchants))],
                f"{amount:.2f}",
                "USD",
                f"TXN-PERF-{seed}-{i:05d}",
            ]
        )
    return out.getvalue().encode("utf-8")


def percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


@dataclass
class StagingResult:
    rows: int
    upload_ms: float
    parse_ms: float
    status: str

    @property
    def total_s(self) -> float:
        return (self.upload_ms + self.parse_ms) / 1000


@dataclass
class QueryResult:
    label: str
    path: str
    samples: int
    p50_ms: float
    p95_ms: float
    max_ms: float
    status: int


def measure_staging(
    client: httpx2.Client,
    *,
    account_id: str,
    profile_id: str,
    run_jobs: Callable[[], object],
    rows: int = 1000,
    seed: int = 1000,
) -> StagingResult:
    data = synthetic_card_csv(rows, seed)
    started = time.perf_counter()
    response = client.post(
        f"{V1}/imports",
        files={"file": (f"perf-{seed}.csv", data, "text/csv")},
        data={"account_id": account_id, "profile_id": profile_id},
    )
    upload_ms = (time.perf_counter() - started) * 1000
    if response.status_code != 201:
        raise RuntimeError(f"perf upload failed: HTTP {response.status_code}")
    import_id = response.json()["id"]
    started = time.perf_counter()
    status = "uploaded"
    while status == "uploaded":
        run_jobs()
        status = client.get(f"{V1}/imports/{import_id}").json()["status"]
    parse_ms = (time.perf_counter() - started) * 1000
    return StagingResult(rows, upload_ms, parse_ms, status)


def measure_queries(
    client: httpx2.Client, *, repeats: int = 30, warmup: int = 2
) -> list[QueryResult]:
    results = []
    for label, path in COMMON_QUERIES:
        status = 0
        for _ in range(warmup):
            client.get(V1 + path)
        samples = []
        for _ in range(repeats):
            started = time.perf_counter()
            response = client.get(V1 + path)
            samples.append((time.perf_counter() - started) * 1000)
            status = response.status_code
        results.append(
            QueryResult(
                label=label,
                path=path,
                samples=repeats,
                p50_ms=statistics.median(samples),
                p95_ms=percentile(samples, 0.95),
                max_ms=max(samples),
                status=status,
            )
        )
    return results


def render_markdown(
    staging: Sequence[StagingResult], queries: Sequence[QueryResult], meta: dict[str, Any]
) -> str:
    env = {
        "Python": platform.python_version(),
        "Platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        **meta,
    }
    totals = [s.total_s for s in staging]
    lines = [
        "# Performance measurements (synthetic data)",
        "",
        "Generated by `backend/scripts/perf_benchmark.py`; do not edit by hand. All data is "
        "SYNTHETIC (generated card rows and the demo dataset). Requests run in-process "
        "(FastAPI TestClient, no network or reverse proxy) against PostgreSQL 17 in a local "
        "container, so numbers are indicative for this machine only. Nothing has been tuned "
        "yet: the blueprint says to measure first.",
        "",
        "## Environment",
        "",
        *[f"- {k}: {v}" for k, v in env.items()],
        "",
        f"## 1k-row CSV staging (goal < {STAGING_GOAL_SECONDS:.0f} s, excluding network)",
        "",
        "| Run | Rows | Upload + validation + encrypted store | Parse job (worker) | Total | "
        "Result |",
        "|---|---|---|---|---|---|",
    ]
    for i, s in enumerate(staging, start=1):
        lines.append(
            f"| {i} | {s.rows} | {s.upload_ms:.0f} ms | {s.parse_ms:.0f} ms | "
            f"{s.total_s:.2f} s | {s.status} |"
        )
    if totals:
        verdict = "met" if max(totals) < STAGING_GOAL_SECONDS else "**not met**"
        lines += [
            "",
            f"Median {statistics.median(totals):.2f} s, worst {max(totals):.2f} s: goal {verdict}.",
        ]
    lines += [
        "",
        f"## Common read queries (goal p95 < {QUERY_GOAL_MS:.0f} ms)",
        "",
        "| Query | Samples | p50 | p95 | max | HTTP | Goal |",
        "|---|---|---|---|---|---|---|",
    ]
    for q in queries:
        goal = "met" if q.p95_ms < QUERY_GOAL_MS and q.status == 200 else "**not met**"
        lines.append(
            f"| {q.label} (`{q.path}`) | {q.samples} | {q.p50_ms:.1f} ms | {q.p95_ms:.1f} ms | "
            f"{q.max_ms:.1f} ms | {q.status} | {goal} |"
        )
    return "\n".join(lines) + "\n"
