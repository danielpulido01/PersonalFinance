"""Application settings loaded from environment variables prefixed with ``WI_``."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "ci", "demo"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    """Runtime configuration.

    Every field maps to ``WI_<FIELD_NAME>`` (case-insensitive). A local ``.env`` file is read
    if present; it must never be committed (see ``.env.example``).
    """

    model_config = SettingsConfigDict(
        env_prefix="WI_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    env: Environment = "local"
    log_level: LogLevel = "INFO"
    log_json: bool = True

    # SQLAlchemy URL (psycopg 3 driver). The secret is kept out of reprs and logs.
    database_url: SecretStr = SecretStr(
        "postgresql+psycopg://wi:wi@localhost:5432/wealth_intelligence"
    )

    # Serve interactive API docs (local development only; disable for demos if desired).
    docs_enabled: bool = True

    # Worker polling interval in seconds.
    worker_poll_interval_seconds: float = Field(default=2.0, gt=0, le=300)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings (cached). Tests should construct ``Settings`` directly."""
    return Settings()
