import pytest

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
