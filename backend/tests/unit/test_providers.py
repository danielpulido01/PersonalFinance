"""The provider table behind the Settings page (synthetic, fake secrets only)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anthropic
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.providers import PROVIDERS, outbound_provider_names, secret_statuses
from tests.support.api import make_settings

FAKE = "fake-secret-value-synthetic"
#: Enough settings to configure each provider, by table key.
CONFIGURED: dict[str, dict[str, Any]] = {
    "sec_edgar": {"sec_user_agent": f"{FAKE} test@example.com"},
    "fred": {"fred_api_key": FAKE},
    "ibkr_flex": {"ibkr_flex_token": FAKE, "ibkr_flex_query_id": FAKE},
    "anthropic": {"anthropic_api_key": FAKE, "research_llm_enabled": True},
}
ALL_CONFIGURED = {k: v for values in CONFIGURED.values() for k, v in values.items()}
NAMES = {p.key: p.name for p in PROVIDERS}


def test_nothing_is_outbound_without_configuration() -> None:
    settings = make_settings()
    assert outbound_provider_names(settings) == []
    assert not any(s.configured for s in secret_statuses(settings))


@pytest.mark.parametrize("key", sorted(CONFIGURED))
def test_each_provider_is_listed_once_configured(key: str) -> None:
    settings = make_settings(**CONFIGURED[key])
    assert outbound_provider_names(settings) == [NAMES[key]]
    provider = next(p for p in PROVIDERS if p.key == key)
    configured = {s.name for s in secret_statuses(settings) if s.configured}
    assert configured == {s.name for s in provider.secrets}


def test_all_providers_are_listed_when_configured() -> None:
    assert set(CONFIGURED) == set(NAMES)
    assert outbound_provider_names(make_settings(**ALL_CONFIGURED)) == [p.name for p in PROVIDERS]


@pytest.mark.parametrize(
    ("overrides", "secret"),
    [
        ({"anthropic_api_key": FAKE}, "Anthropic API key"),  # the model also needs the opt-in
        ({"ibkr_flex_token": FAKE}, "IBKR Flex token"),
        ({"ibkr_flex_query_id": FAKE}, "IBKR Flex query ID"),
    ],
)
def test_incomplete_provider_shows_its_secret_but_is_not_outbound(
    overrides: dict[str, Any], secret: str
) -> None:
    settings = make_settings(**overrides)
    assert outbound_provider_names(settings) == []
    assert [s.name for s in secret_statuses(settings) if s.configured] == [secret]


def test_flex_token_file_counts_as_configured(tmp_path: Path) -> None:
    token_file = tmp_path / "flex.token"
    token_file.write_text(FAKE, encoding="utf-8")
    settings = make_settings(ibkr_flex_token_file=token_file, ibkr_flex_query_id=FAKE)
    assert outbound_provider_names(settings) == [NAMES["ibkr_flex"]]
    token = next(s for s in secret_statuses(settings) if s.name == "IBKR Flex token")
    assert token.configured
    assert token.env_vars == ["WI_IBKR_FLEX_TOKEN_FILE", "WI_IBKR_FLEX_TOKEN"]


def test_every_secret_setting_is_listed() -> None:
    """A new ``SecretStr`` setting must be added to the page."""
    secret_fields = {
        f"WI_{name.upper()}"
        for name, field in Settings.model_fields.items()
        if "SecretStr" in str(field.annotation)
    }
    listed = {var for s in secret_statuses(make_settings()) for var in s.env_vars}
    # Always set (it has a default), so there is nothing for the owner to configure.
    assert secret_fields - listed == {"WI_DATABASE_URL"}
    assert listed <= {f"WI_{name.upper()}" for name in Settings.model_fields}


def test_secret_values_are_never_returned() -> None:
    settings = make_settings(**ALL_CONFIGURED, blob_key=FAKE, backup_key=FAKE)
    statuses = secret_statuses(settings)
    assert all(s.configured for s in statuses)
    assert FAKE not in "".join(s.model_dump_json() for s in statuses)
    assert FAKE not in "".join(outbound_provider_names(settings))


def test_hosts_match_what_the_clients_contact() -> None:
    settings = make_settings()
    hosts = {p.key: p.hosts(settings) for p in PROVIDERS}
    assert all(hosts.values())
    assert urlsplit(settings.ibkr_flex_base_url).hostname in hosts["ibkr_flex"]
    with anthropic.Anthropic(api_key=SecretStr(FAKE).get_secret_value(), base_url=None) as client:
        assert {client.base_url.host} == hosts["anthropic"]
