"""Static guardrails on compose.yaml and .env.example (no Docker needed).

The live check (``docker compose up`` + curl health) is ``scripts/compose_smoke.sh``, run in CI.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "compose.yaml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return data


def test_expected_services(compose: dict[str, Any]) -> None:
    assert set(compose["services"]) >= {"postgres", "api", "worker", "frontend"}


def test_postgres_has_no_host_port_and_internal_network(compose: dict[str, Any]) -> None:
    postgres = compose["services"]["postgres"]
    assert "ports" not in postgres
    assert postgres["image"] == "postgres:17-alpine"
    for network in postgres["networks"]:
        assert compose["networks"][network]["internal"] is True
    assert any(v.startswith("pgdata:") for v in postgres["volumes"])
    assert "pgdata" in compose["volumes"]


def test_published_ports_bind_loopback_only(compose: dict[str, Any]) -> None:
    for name, service in compose["services"].items():
        for port in service.get("ports", []):
            assert isinstance(port, str), f"{name}: use the explicit string form"
            assert port.startswith("127.0.0.1:"), f"{name} publishes {port} beyond loopback"


def test_worker_shares_api_image(compose: dict[str, Any]) -> None:
    services = compose["services"]
    assert services["worker"]["image"] == services["api"]["image"]
    assert services["worker"]["command"] == ["python", "-m", "app.jobs.worker"]


def test_env_example_has_no_real_secrets() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assignments = dict(
        line.split("=", 1)
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    assert all(key.startswith("WI_") for key in assignments)
    assert "change-me" in assignments["WI_POSTGRES_PASSWORD"]
    assert not re.search(r"(?i)(sk-[a-z0-9]{10,}|ghp_[a-z0-9]{10,}|AKIA[0-9A-Z]{16})", text)


def test_migrate_runs_before_api_and_worker(compose: dict[str, Any]) -> None:
    services = compose["services"]
    migrate = services["migrate"]
    assert migrate["image"] == services["api"]["image"]
    assert migrate["command"] == ["alembic", "upgrade", "head"]
    for name in ("api", "worker"):
        dep = services[name]["depends_on"]["migrate"]
        assert dep["condition"] == "service_completed_successfully"


def test_ci_runs_secret_scan_and_integration_tests() -> None:
    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    jobs = ci["jobs"]
    scan_steps = " ".join(str(step.get("run", "")) for step in jobs["secret-scan"]["steps"])
    assert "gitleaks git" in scan_steps and "--redact" in scan_steps
    assert jobs["secret-scan"]["steps"][0]["with"]["fetch-depth"] == 0
    backend_runs = [str(step.get("run", "")) for step in jobs["backend"]["steps"]]
    assert "uv run pytest -m integration" in backend_runs
    assert (REPO_ROOT / ".gitleaks.toml").is_file()


def test_env_example_documents_auth_and_storage_settings() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    for name in (
        "WI_COOKIE_SECURE",
        "WI_ALLOWED_ORIGINS",
        "WI_SESSION_IDLE_MINUTES",
        "WI_BLOB_DIR",
    ):
        assert f"{name}=" in text
    # The key itself is never given a value in the example.
    assert "\nWI_BLOB_KEY=" not in text


def test_secret_paths_are_git_ignored() -> None:
    ignored = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in (".env", "secrets/", "*.key", "data/"):
        assert pattern in ignored
