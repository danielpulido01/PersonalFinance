"""Load the SYNTHETIC demo dataset through the real HTTP API (idempotent).

:func:`ingest_demo` only talks to the public API surface - the same routes the web UI uses
(first-run setup or login with CSRF, import profiles, accounts, statement uploads, worker
parsing, approval, IBKR Flex upload, FX/price CSV imports, research watchlist/sync). It works
with any ``httpx.Client``: a live stack (``scripts/ingest_demo.py --api http://127.0.0.1:8000``)
or an in-process ``TestClient`` in the integration tests.

Running it again is a no-op: profiles and accounts are looked up by name/label, re-uploads of
identical bytes return the existing import (already approved -> skipped), FX/price re-imports
are ``unchanged`` and research syncs only store new revisions.

Public research data comes from the recorded replay files when the API runs with
``WI_PUBLIC_REPLAY_DIR`` (offline); without SEC/FRED configuration those steps are reported as
``skipped`` and the private demo still loads.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from app.demo.generator import PERIOD_END, PERIOD_START

V1 = "/api/v1"
CSRF_COOKIE = "wi_csrf"
CSRF_HEADER = "X-CSRF-Token"
#: Batch stages after which parsing is finished (``uploaded`` means "still parsing").
PARSED = frozenset(
    {"validated", "review_required", "approved", "posted", "reconciled", "discrepancy", "failed"}
)
APPROVED = frozenset({"approved", "posted", "reconciled", "discrepancy"})

#: Synthetic research watchlist and indexed filings (all invented; see demo/public).
RESEARCH_CIKS = ("0000990001", "0000990002")
RESEARCH_INDEX = {"0000990001": ["0000990001-24-000010", "0000990001-23-000010"]}
#: series -> (observation start, end, realtime start, realtime end)
RESEARCH_SERIES: dict[str, tuple[str, str, str, str]] = {
    "SYNCPI": ("2022-01-01", "2024-12-31", "2023-01-01", "2024-12-31"),
    "SYNGAP": ("2022-01-01", "2024-12-31", "2023-01-01", "2024-12-31"),
}


class DemoIngestError(RuntimeError):
    """A step failed; the message names the step and the HTTP status (never response data)."""


@dataclass
class IngestReport:
    workspace_id: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)

    def add(self, step: str, outcome: str, **detail: Any) -> None:
        self.steps.append({"step": step, "outcome": outcome, **detail})

    def outcomes(self) -> dict[str, str]:
        return {s["step"]: s["outcome"] for s in self.steps}


def _check(response: httpx.Response, step: str, *ok: int) -> Any:
    if response.status_code not in (ok or (200, 201)):
        code = ""
        try:
            code = str(response.json().get("code", ""))
        except (ValueError, AttributeError):
            code = ""
        raise DemoIngestError(f"{step}: HTTP {response.status_code} {code}".strip())
    return response.json() if response.content else None


def ensure_session(
    client: httpx.Client, *, username: str, password: str, workspace_name: str, home: str = "USD"
) -> None:
    """First-run setup (fresh install) or login; then echo the CSRF cookie on unsafe calls."""
    status = _check(client.get(f"{V1}/auth/status"), "auth status")
    if status["setup_required"]:
        body = {
            "username": username,
            "password": password,
            "workspace_name": workspace_name,
            "home_currency": home,
        }
        _check(client.post(f"{V1}/auth/setup", json=body), "setup", 200, 201)
    elif not status["authenticated"]:
        body = {"username": username, "password": password}
        _check(client.post(f"{V1}/auth/login", json=body), "login", 200, 201)
    token = client.cookies.get(CSRF_COOKIE)
    if token:
        client.headers[CSRF_HEADER] = token


class _Ingest:
    def __init__(
        self,
        client: httpx.Client,
        data_dir: Path,
        run_jobs: Callable[[], object] | None,
        timeout_seconds: float,
    ) -> None:
        self.client = client
        self.dir = data_dir
        self.run_jobs = run_jobs
        self.timeout = timeout_seconds
        self.manifest: dict[str, Any] = json.loads(
            (data_dir / "manifest.json").read_text(encoding="utf-8")
        )
        self.report = IngestReport()
        self.workspace_id = ""
        self.profiles: dict[str, str] = {}
        self.accounts: dict[str, dict[str, Any]] = {}

    # -- setup ---------------------------------------------------------------------------

    def workspace(self) -> None:
        ws = _check(self.client.get(f"{V1}/workspace"), "workspace")
        self.workspace_id = str(ws["id"])
        self.report.workspace_id = self.workspace_id

    def ensure_profiles(self) -> None:
        headers = {"X-Workspace-ID": self.workspace_id}
        existing = _check(self.client.get(f"{V1}/import-profiles", headers=headers), "profiles")
        latest: dict[str, str] = {}
        for p in existing:
            latest[p["name"]] = str(p["id"])  # list is ordered; the last version wins
        for name, config in self.manifest["profiles"].items():
            if name in latest:
                self.profiles[name] = latest[name]
                self.report.add(f"profile:{name}", "exists")
                continue
            body = {"name": name, "configuration": config}
            created = _check(
                self.client.post(f"{V1}/import-profiles", json=body, headers=headers),
                f"profile {name}",
            )
            self.profiles[name] = str(created["id"])
            self.report.add(f"profile:{name}", "created")

    def account(self, spec: dict[str, Any]) -> dict[str, Any]:
        label = spec["label"]
        if not self.accounts:
            for a in _check(self.client.get(f"{V1}/accounts"), "accounts"):
                self.accounts[a["label"]] = a
        if label not in self.accounts:
            created = _check(self.client.post(f"{V1}/accounts", json=spec), f"account {label}")
            self.accounts[label] = created
            self.report.add(f"account:{label}", "created")
        return self.accounts[label]

    # -- imports -------------------------------------------------------------------------

    def _wait_parsed(self, import_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout
        while True:
            if self.run_jobs is not None:
                self.run_jobs()
            batch: dict[str, Any] = _check(
                self.client.get(f"{V1}/imports/{import_id}"), "import status"
            )
            if batch["status"] in PARSED:
                return batch
            if time.monotonic() > deadline:
                raise DemoIngestError(f"import {import_id} not parsed in time")
            time.sleep(0.5)

    def _duplicate_candidates(self, import_id: str) -> list[int]:
        rows: list[int] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 500}
            if cursor:
                params["cursor"] = cursor
            page = _check(
                self.client.get(f"{V1}/imports/{import_id}/rows", params=params), "import rows"
            )
            rows += [r["row_number"] for r in page["items"] if r["status"] == "duplicate_candidate"]
            cursor = page.get("next_cursor")
            if not cursor:
                return rows

    def _reference_rate_id(self, end: date) -> str:
        """The USD/CRC reference rate as of ``end``. One rate converts the whole statement and
        may not be dated after any entry (incl. the opening anchor, the day before the period),
        so callers pass the day before the statement period."""
        params = {
            "pair": "USD/CRC",
            "start": (end - timedelta(days=14)).isoformat(),
            "end": end.isoformat(),
        }
        fx = _check(self.client.get(f"{V1}/market-data/fx", params=params), "fx lookup")
        ids = fx["reference_as_of_end"].get("observation_ids") or []
        if not ids:
            raise DemoIngestError("fx lookup: no USD/CRC reference rate (import FX first)")
        return str(ids[0])

    def _approve(self, step: str, batch: dict[str, Any], currency: str | None) -> None:
        if batch["status"] == "failed" or batch.get("file_error"):
            raise DemoIngestError(f"{step}: parse failed ({batch.get('file_error')})")
        if batch["status"] in APPROVED:
            self.report.add(step, "already_approved", import_id=batch["id"])
            return
        decisions = [
            {"row_number": n, "action": "skip"} for n in self._duplicate_candidates(batch["id"])
        ]
        body: dict[str, Any] = {"revision": batch["revision"], "decisions": decisions}
        if currency is not None and currency != "USD":
            start = date.fromisoformat(batch["period_start"] or PERIOD_START.isoformat())
            body["fx_rate_id"] = self._reference_rate_id(start - timedelta(days=1))
        result = _check(
            self.client.post(f"{V1}/imports/{batch['id']}/approve", json=body), f"{step} approve"
        )
        self.report.add(
            step,
            "approved",
            import_id=batch["id"],
            accepted=result["accepted"],
            skipped=result["skipped"],
            rejected=result["rejected"],
        )

    def statement(self, item: dict[str, Any]) -> None:
        name = item["file"]
        account = self.account(item["account"])
        data = (self.dir / name).read_bytes()
        response = self.client.post(
            f"{V1}/imports",
            files={"file": (name, data, "application/octet-stream")},
            data={"account_id": str(account["id"]), "profile_id": self.profiles[item["profile"]]},
        )
        created = _check(response, f"upload {name}", 200, 201)
        batch = self._wait_parsed(str(created["id"]))
        self._approve(f"import:{name}", batch, account.get("currency"))

    def ibkr(self, item: dict[str, Any]) -> None:
        name = item["file"]
        data = (self.dir / name).read_bytes()
        response = self.client.post(
            f"{V1}/imports",
            files={"file": (name, data, "application/xml")},
            data={"profile_id": self.profiles[item["profile"]]},
        )
        created = _check(response, f"upload {name}", 200, 201)
        batch = self._wait_parsed(str(created["id"]))
        self._approve(f"import:{name}", batch, None)

    def market_data(self, item: dict[str, Any], kind: str) -> None:
        name = item["file"]
        form = {"kind": kind}
        if kind == "fx":
            form["layout"] = "long"
        response = self.client.post(
            f"{V1}/market-data/import",
            data=form,
            files={"file": (name, (self.dir / name).read_bytes(), "text/csv")},
        )
        result = _check(response, f"{kind} import {name}")
        if result["status"] != "imported":
            raise DemoIngestError(f"{kind} import {name}: rejected")
        self.report.add(
            f"{kind}:{name}",
            "imported",
            inserted=result["inserted"],
            unchanged=result["unchanged"],
        )

    # -- research (public) ---------------------------------------------------------------

    def research(self) -> None:
        for cik in RESEARCH_CIKS:
            added = self.client.post(f"{V1}/research/watchlist", json={"cik": cik})
            if added.status_code not in (200, 201, 409):
                _check(added, f"watchlist {cik}")
            synced = self.client.post(f"{V1}/research/issuers/{cik}/sync")
            if synced.status_code == 503:
                self.report.add(f"research:sec:{cik}", "skipped", reason="sec_not_configured")
                continue
            _check(synced, f"sec sync {cik}")
            self.report.add(f"research:sec:{cik}", "synced")
            if cik in RESEARCH_INDEX:
                index_body = {"accessions": RESEARCH_INDEX[cik]}
                url = f"{V1}/research/issuers/{cik}/filings/index"
                indexed = self.client.post(url, json=index_body)
                _check(indexed, f"filing index {cik}")
                self.report.add(f"research:filings:{cik}", "indexed")
        for series, (start, end, rt_start, rt_end) in RESEARCH_SERIES.items():
            body = {"start": start, "end": end, "realtime_start": rt_start, "realtime_end": rt_end}
            synced = self.client.post(f"{V1}/research/macro/{series}/sync", json=body)
            if synced.status_code in (503, 502, 404):
                self.report.add(f"research:fred:{series}", "skipped", reason="fred_unavailable")
                continue
            result = _check(synced, f"fred sync {series}")
            self.report.add(
                f"research:fred:{series}",
                "synced",
                inserted=result["inserted"],
                unchanged=result["unchanged"],
            )

    # -- run -----------------------------------------------------------------------------

    def run(self, *, research: bool) -> IngestReport:
        self.workspace()
        self.ensure_profiles()
        for item in self.manifest["load_order"]:
            kind = item["kind"]
            if kind in ("fx", "prices"):
                self.market_data(item, kind)
            elif kind == "statement":
                self.statement(item)
            elif kind == "ibkr":
                self.ibkr(item)
            else:  # pragma: no cover - manifest is generated
                raise DemoIngestError(f"unknown manifest kind {kind!r}")
        if research:
            self.research()
        return self.report


def ingest_demo(
    client: httpx.Client,
    data_dir: Path,
    *,
    run_jobs: Callable[[], object] | None = None,
    research: bool = True,
    timeout_seconds: float = 120.0,
) -> IngestReport:
    """Load every file of ``data_dir/manifest.json`` into the session's workspace.

    ``client`` must already be authenticated (see :func:`ensure_session`). ``run_jobs`` is
    called while waiting for parse jobs (tests drain the queue in-process; a live stack has a
    worker and passes ``None``).
    """
    return _Ingest(client, data_dir, run_jobs, timeout_seconds).run(research=research)


def as_of_end() -> date:
    return PERIOD_END
