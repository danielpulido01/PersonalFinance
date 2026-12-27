"""Release security suite over the SYNTHETIC demo stack (blueprint section 10 "Security").

Runs against the real app with real auth (first-run setup, session cookie, CSRF), the real
worker pipeline and the offline public replay:

* no secrets (passwords, session/CSRF tokens, blob key, provider keys) in captured logs;
* upload attacks are rejected (executable disguised as CSV, XXE, oversized, traversal names)
  and stored blobs are encrypted;
* CSRF and Origin checks reject state-changing requests;
* private files and rows are unreachable without a session or from another workspace;
* outbound payloads (SEC/FRED requests and the optional model call) carry no private data.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.core.redaction import RedactionFilter
from app.core.workspaces import create_workspace
from app.demo.ingest import CSRF_HEADER, ensure_session, ingest_demo
from app.research.assistant.provider import ProviderResponse
from app.research.replay import ReplayTransport
from tests.support.api import api_client
from tests.support.demo import (
    DEMO_DATA,
    DEMO_PUBLIC,
    FAKE_FRED_KEY,
    ORIGIN,
    PASSWORD,
    demo_client,
    demo_settings,
    wipe_owner,
    wipe_research,
)
from tests.support.imports import BLOB_KEY, drain

pytestmark = pytest.mark.integration

V1 = "/api/v1"
FAKE_ANTHROPIC_KEY = "sk-ant-synthetic-release-key-000000"
MANIFEST: dict[str, Any] = json.loads((DEMO_DATA / "manifest.json").read_text("utf-8"))
PRIVATE_MARKERS = (
    "Demo colon checking",
    "Demo dollar checking",
    "Demo dollar card",
    "SYNTH0042",
    "NOMINA EMPRESA FICTICIA",
    "SUPERMERCADO",
    "TXN-DEMO-",
    MANIFEST["expected"]["usd_checking_closing"],
    MANIFEST["expected"]["crc_checking_closing"],
)


class RecordingProvider:
    """Stands in for the optional model: records the outbound payload, answers nothing."""

    model_id = "recording-fake"
    max_output_tokens = 500

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def generate(
        self, *, system: str, user_content: str, output_model: type[BaseModel]
    ) -> ProviderResponse:
        self.calls.append({"system": system, "user": user_content})
        body = json.dumps({"claims": [], "limitations": [], "as_of_date": "2024-12-31"})
        return ProviderResponse(body, "end_turn", self.model_id, 10, 5)


@dataclass
class Stack:
    client: TestClient
    settings: Settings
    recorder: ReplayTransport
    provider: RecordingProvider
    logs: io.StringIO


@pytest.fixture
def stack(
    demo_postgres_url: str,
    tmp_path: Path,
    demo_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Stack]:
    """Demo loaded per test; outbound SEC/FRED requests and model payloads are recorded, and
    the app's own log handlers (with their redaction filters) write into a buffer."""
    settings = demo_settings(
        demo_postgres_url,
        tmp_path,
        log_level="DEBUG",
        log_json=True,
        research_llm_enabled=True,
        anthropic_api_key=FAKE_ANTHROPIC_KEY,
    )
    recorder = ReplayTransport(DEMO_PUBLIC)
    monkeypatch.setattr("app.research.edgar.client.replay_transport", lambda _d: recorder)
    monkeypatch.setattr("app.research.fred.client.replay_transport", lambda _d: recorder)
    wipe_owner(demo_session_factory)
    wipe_research(demo_session_factory)
    provider = RecordingProvider()
    logs = io.StringIO()
    with demo_client(settings) as client:
        client.app.state.research_llm_provider = provider  # type: ignore[attr-defined]
        handlers = [  # the app's own handlers (not pytest's capture handler)
            h
            for h in logging.getLogger().handlers
            if isinstance(h, logging.StreamHandler)
            and any(isinstance(f, RedactionFilter) for f in h.filters)
        ]
        assert handlers, "configure_logging installed no redacting handler"
        previous = [h.setStream(logs) for h in handlers]  # keep the originals to restore them
        try:
            ensure_session(
                client, username="demo", password=PASSWORD, workspace_name="Synthetic demo"
            )
            ingest_demo(client, DEMO_DATA, run_jobs=lambda: drain(demo_session_factory, settings))
            yield Stack(client, settings, recorder, provider, logs)
        finally:
            for handler, stream in zip(handlers, previous, strict=True):
                if stream is not None:
                    handler.setStream(stream)
    wipe_owner(demo_session_factory)
    wipe_research(demo_session_factory)


def _secrets(client: TestClient) -> list[str]:
    return [
        PASSWORD,
        BLOB_KEY,
        FAKE_FRED_KEY,
        FAKE_ANTHROPIC_KEY,
        client.cookies.get("wi_session") or "missing-session-cookie",
        client.cookies.get("wi_csrf") or "missing-csrf-cookie",
    ]


def test_no_secrets_in_captured_logs(stack: Stack) -> None:
    client = stack.client
    # Exercise failing paths too: bad login, bad CSRF, a question with a key-like value.
    anonymous = TestClient(client.app, raise_server_exceptions=False, headers={"Origin": ORIGIN})
    anonymous.post(f"{V1}/auth/login", json={"username": "demo", "password": PASSWORD + "x"})
    client.post(f"{V1}/accounts", json={}, headers={CSRF_HEADER: "forged"})
    client.post(f"{V1}/research/ask", json={"question": f"SYNW revenue 2023 {FAKE_FRED_KEY}"})
    logs = stack.logs.getvalue()
    assert "sec_fetch" in logs  # the app's handlers really wrote here (DEBUG level)
    for secret in _secrets(client):
        assert secret not in logs, "a secret reached the logs"
    for marker in ("NOMINA EMPRESA FICTICIA", "TXN-DEMO-0001", "Demo dollar checking"):
        assert marker not in logs, "private statement content reached the logs"


def _rejected(stack: Stack, response: Any) -> bool:
    """Refused at upload (4xx), or stored but failed validation in the worker (never parsed)."""
    if 400 <= response.status_code < 500:
        return True
    batch_id = response.json()["id"]
    drain(stack.client.app.state.session_factory, stack.settings)  # type: ignore[attr-defined]
    batch = stack.client.get(f"{V1}/imports/{batch_id}").json()
    rows = stack.client.get(f"{V1}/imports/{batch_id}/rows").json()["items"]
    return bool(batch["status"] == "failed" and batch["file_error"] and not rows)


def test_upload_attacks_are_rejected_and_blobs_are_encrypted(stack: Stack) -> None:
    client, settings = stack.client, stack.settings
    accounts = {a["label"]: a["id"] for a in client.get(f"{V1}/accounts").json()}
    profiles = client.get(f"{V1}/import-profiles").json()
    card_profile = next(p["id"] for p in profiles if p["name"] == "Demo USD credit card (CSV)")
    form = {"account_id": accounts["Demo dollar card"], "profile_id": card_profile}

    def upload(name: str, data: bytes) -> Any:
        return client.post(f"{V1}/imports", files={"file": (name, data, "text/csv")}, data=form)

    executable = b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 64
    assert _rejected(stack, upload("statement.csv", executable))
    assert _rejected(stack, upload("statement.exe", b"date,amount\n"))
    xxe = (
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        b'<FlexQueryResponse><FlexStatements count="1"><FlexStatement accountId="&x;"/>'
        b"</FlexStatements></FlexQueryResponse>"
    )
    response = client.post(
        f"{V1}/imports/ibkr-flex", files={"file": ("x.xml", xxe, "application/xml")}
    )
    assert _rejected(stack, response)
    too_big = b"a,b\n" * (settings.import_max_file_bytes // 4 + 10)
    assert upload("big.csv", too_big).status_code == 413

    # A traversal-looking name is only metadata: the stored blob lives under blob_dir.
    original = (DEMO_DATA / "card_usd_2026q1_part1.csv").read_bytes()
    changed = original.replace(b"PAYMENT", b"PAYMNT")
    assert upload("../../../../outside.csv", changed).status_code in (200, 201)
    blob_root = settings.blob_dir.resolve()
    assert not (blob_root.parent / "outside.csv").exists()
    blobs = [p for p in blob_root.rglob("*") if p.is_file()]
    assert blobs and all(b"SYNTHETIC GROCERY" not in p.read_bytes() for p in blobs)


def test_csrf_and_origin_are_enforced(stack: Stack) -> None:
    client = stack.client
    body = {
        "label": "Csrf probe account",
        "type": "asset",
        "subtype": "checking",
        "currency": "USD",
    }
    token = client.headers.pop(CSRF_HEADER)
    try:
        assert client.post(f"{V1}/accounts", json=body).status_code == 403
        wrong = {CSRF_HEADER: "forged-token"}
        assert client.post(f"{V1}/accounts", json=body, headers=wrong).status_code == 403
        evil = {CSRF_HEADER: token, "Origin": "https://attacker.invalid"}
        assert client.post(f"{V1}/accounts", json=body, headers=evil).status_code == 403
        no_origin = TestClient(client.app, raise_server_exceptions=False)
        no_origin.cookies = client.cookies
        assert (
            no_origin.post(f"{V1}/accounts", json=body, headers={CSRF_HEADER: token}).status_code
            == 403
        )
    finally:
        client.headers[CSRF_HEADER] = token
    labels = {a["label"] for a in client.get(f"{V1}/accounts").json()}
    assert "Csrf probe account" not in labels


def test_private_files_and_rows_need_a_session_and_the_owning_workspace(
    stack: Stack, demo_session_factory: sessionmaker[Session]
) -> None:
    client = stack.client
    import_id = client.get(f"{V1}/imports").json()[0]["id"]
    anonymous = TestClient(client.app, raise_server_exceptions=False, headers={"Origin": ORIGIN})
    for path in (
        f"/imports/{import_id}",
        f"/imports/{import_id}/rows",
        "/imports",
        "/accounts",
        "/transactions",
        "/portfolio/holdings?as_of=2026-03-31&currency=USD",
        "/settings",
    ):
        assert anonymous.get(V1 + path).status_code == 401, path
    # Raw files are never served: no route exposes the blob or backup directories.
    for path in ("/data/blobs", "/blobs", f"{V1}/imports/{import_id}/file", f"{V1}/../data"):
        assert client.get(path).status_code in (404, 405), path

    # Another workspace's import is invisible (404), even with a valid session.
    with transaction(demo_session_factory) as s:
        other = create_workspace(s, name="Synthetic other workspace").id
    with api_client(stack.settings, other) as foreign:
        assert foreign.get(f"{V1}/imports/{import_id}").status_code == 404
        assert foreign.get(f"{V1}/imports/{import_id}/rows").status_code == 404
        assert foreign.get(f"{V1}/imports").json() == []
        assert foreign.get(f"{V1}/accounts").json() == []


def test_outbound_payloads_carry_no_private_data(stack: Stack) -> None:
    client = stack.client
    for question in (
        "How did SYNW net income change from 2022 to 2023?",
        "What does Synthetic Widgets say about tungsten supply?",
        "What is my net worth in Demo dollar checking?",
    ):
        assert client.post(f"{V1}/research/ask", json={"question": question}).status_code == 201
    calls = stack.provider.calls
    assert calls, "the model path was not exercised"
    payload = json.dumps(calls)
    for marker in PRIVATE_MARKERS:
        assert marker not in payload
    assert all("net worth" not in c["user"] for c in calls)  # private questions never go out

    requests = stack.recorder.requests
    assert requests, "no outbound research requests were recorded"
    hosts = {r.url.host for r in requests}
    assert hosts <= {"data.sec.gov", "www.sec.gov", "api.stlouisfed.org"}, hosts
    # Both clients went through the recorder (the fixture patches each of them).
    assert "api.stlouisfed.org" in hosts and hosts & {"data.sec.gov", "www.sec.gov"}, hosts
    for request in requests:
        assert request.method == "GET" and not request.content
        outbound = str(request.url) + json.dumps(dict(request.headers))
        for marker in PRIVATE_MARKERS:
            assert marker not in outbound
