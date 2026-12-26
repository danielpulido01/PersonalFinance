"""Secret redaction helpers and the logging filter (synthetic secrets only)."""

from __future__ import annotations

import json
import logging

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.redaction import (
    REDACTED,
    RedactionFilter,
    redact_headers,
    redact_text,
    redact_url,
    settings_secrets,
)

FAKE_TOKEN = "synthetic-flex-token-123456"


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        (f"https://example.test/flex?t={FAKE_TOKEN}&q=42&v=3", FAKE_TOKEN),
        ("https://api.example.test/series?series_id=X&api_key=abc123synthetic", "abc123synthetic"),
        ("GET /x?token=tok_synthetic_999", "tok_synthetic_999"),
        ("Authorization: Bearer synthetic.jwt.value", "synthetic.jwt.value"),
        ("{'authorization': 'Basic synthetic-basic-cred'}", "synthetic-basic-cred"),
        ("cookie: wi_session=sess_synthetic_abc; wi_csrf=csrf_synth_1", "sess_synthetic_abc"),
        ("password=hunter2-synthetic", "hunter2-synthetic"),
    ],
)
def test_redact_text_masks_secrets(raw: str, secret: str) -> None:
    out = redact_text(raw)
    assert secret not in out
    assert REDACTED in out


def test_redact_text_keeps_innocent_params() -> None:
    text = "https://example.test/flex?q=42&v=3&format=xml&limit=10"
    assert redact_text(text) == text


def test_redact_url() -> None:
    url = redact_url(f"https://user:pw-synthetic@example.test/a?t={FAKE_TOKEN}&q=1")
    assert FAKE_TOKEN not in url and "pw-synthetic" not in url
    assert url.endswith("&q=1")


def test_redact_headers() -> None:
    out = redact_headers(
        {"Authorization": "Bearer x", "Cookie": "a=b", "X-CSRF-Token": "c", "Accept": "json"}
    )
    assert out == {
        "Authorization": REDACTED,
        "Cookie": REDACTED,
        "X-CSRF-Token": REDACTED,
        "Accept": "json",
    }


def test_settings_secrets_collects_secret_fields_and_db_password() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=SecretStr("postgresql+psycopg://wi:db-pass-synthetic@db:5432/x"),
        blob_key=SecretStr("blob-key-synthetic-value"),
    )
    secrets = settings_secrets(settings)
    assert "db-pass-synthetic" in secrets
    assert "blob-key-synthetic-value" in secrets
    assert "db-pass-synthetic" not in repr(settings)


def test_filter_redacts_message_args_and_extras() -> None:
    record = logging.makeLogRecord(
        {
            "msg": "fetch %s",
            "args": (f"https://x.test/?t={FAKE_TOKEN}",),
            "url": f"https://x.test/?api_key={FAKE_TOKEN}",
            "note": "known secret: db-pass-synthetic",
        }
    )
    RedactionFilter({"db-pass-synthetic"}).filter(record)
    assert FAKE_TOKEN not in record.getMessage()
    assert FAKE_TOKEN not in record.url
    assert "db-pass-synthetic" not in record.note


def test_configured_logging_never_emits_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json_output=True, secrets={"db-pass-synthetic"})
    log = logging.getLogger("app.test.redaction")
    log.info("provider call %s", f"https://x.test/?t={FAKE_TOKEN}", extra={"hdr": "Bearer abc.d"})
    log.warning("connect failed using db-pass-synthetic")
    out = capsys.readouterr().out
    assert FAKE_TOKEN not in out and "abc.d" not in out and "db-pass-synthetic" not in out
    lines = [json.loads(line) for line in out.strip().splitlines()]
    assert len(lines) == 2
    assert all(REDACTED in line["message"] or REDACTED in line.get("hdr", "") for line in lines)
