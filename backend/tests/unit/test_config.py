import re
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.core.config import Settings


def test_env_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WI_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("WI_DATABASE_URL", "postgresql+psycopg://u:hunter2@db:5432/x")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.log_level == "DEBUG"
    assert settings.database_url.get_secret_value().endswith("@db:5432/x")
    assert "hunter2" not in repr(settings)


def test_unprefixed_env_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.delenv("WI_LOG_LEVEL", raising=False)
    assert Settings(_env_file=None).log_level == "INFO"  # type: ignore[call-arg]


@pytest.mark.parametrize("source", ["environment", "env_file"])
def test_blank_variables_count_as_unset(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``WI_X=`` must not become an empty key, the current directory or an invalid number."""
    names = [f"WI_{name.upper()}" for name in Settings.model_fields]
    env_file = tmp_path / ".env"
    for name in names:
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None)  # type: ignore[call-arg]
    if source == "environment":
        for name in names:
            monkeypatch.setenv(name, "")
    else:
        env_file.write_text("".join(f"{name}=\n" for name in names), encoding="utf-8")
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert settings == defaults
    assert settings.blob_key is None
    assert settings.public_replay_dir is None
    assert settings.ibkr_flex_token_file is None


def test_env_example_with_its_blank_entries_enabled_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(f"WI_{name.upper()}", raising=False)
    example = Path(__file__).resolve().parents[3] / ".env.example"
    text = example.read_text(encoding="utf-8")
    enabled = re.sub(r"(?m)^# (WI_[A-Z_]+=)$", r"\1", text)
    assert "\nWI_BLOB_KEY=\n" in enabled and "\nWI_FRED_API_KEY=\n" in enabled
    env_file = tmp_path / ".env"
    env_file.write_text(enabled, encoding="utf-8")
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert settings.blob_key is None and settings.fred_api_key is None
    assert settings == Settings(_env_file=example)  # type: ignore[call-arg]


def test_repo_root_env_file_is_resolved_independently_of_cwd() -> None:
    from app.core.config import REPO_ROOT_ENV_FILE

    repo_root = Path(__file__).resolve().parents[3]
    assert repo_root / ".env" == REPO_ROOT_ENV_FILE
    assert (repo_root / ".env.example").is_file()
    assert REPO_ROOT_ENV_FILE in Settings.model_config["env_file"]  # type: ignore[operator]


def test_env_file_values_are_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WI_LOG_LEVEL", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("WI_LOG_LEVEL=ERROR\n", encoding="utf-8")
    assert Settings(_env_file=env_file).log_level == "ERROR"  # type: ignore[call-arg]


def test_allowed_origins_from_comma_separated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WI_ALLOWED_ORIGINS", "http://a.test:1/, http://b.test")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.allowed_origins == ["http://a.test:1", "http://b.test"]


def test_secret_settings_not_in_repr() -> None:
    settings = Settings(_env_file=None, blob_key=SecretStr("blob-key-synthetic"))  # type: ignore[call-arg]
    assert "blob-key-synthetic" not in repr(settings)
    assert "blob-key-synthetic" not in str(settings.model_dump())
