"""Application settings loaded from environment variables prefixed with ``WI_``."""

from __future__ import annotations

import shlex
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["local", "test", "ci", "demo"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# The repo-root ``.env`` (the one the README and Compose use), resolved from this file so host
# dev commands run from ``backend/`` still read it. A ``.env`` in the CWD overrides it.
REPO_ROOT_ENV_FILE = Path(__file__).resolve().parents[2].parent / ".env"


class Settings(BaseSettings):
    """Runtime configuration.

    Every field maps to ``WI_<FIELD_NAME>`` (case-insensitive). The repo-root ``.env`` and a
    ``.env`` in the CWD are read if present (process environment variables win). Neither may
    ever be committed (see ``.env.example``). A blank variable counts as unset, so it does not
    override a value from a file either.
    """

    model_config = SettingsConfigDict(
        env_prefix="WI_",
        env_file=(REPO_ROOT_ENV_FILE, ".env"),
        env_file_encoding="utf-8",
        # ``WI_X=`` means "not set": never an empty secret or, for a path, the current directory.
        env_ignore_empty=True,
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
    # Job lease length; a running job's lease is renewed by heartbeats every lease/3 seconds.
    worker_lease_seconds: float = Field(default=60.0, gt=0, le=3600)

    # Upper bound for one uploaded import file (CSV/XLSX), in bytes. Default 15 MB.
    import_max_file_bytes: int = Field(default=15 * 1024 * 1024, gt=0, le=100 * 1024 * 1024)

    # FX rates older than this many calendar days (as-of minus rate date) are labeled stale.
    fx_stale_after_days: int = Field(default=5, ge=0, le=366)

    # Transfer matching: max business days (Mon-Fri; bank holidays are not excluded in the MVP)
    # between the two legs of a candidate.
    transfer_match_window_business_days: int = Field(default=3, ge=0, le=15)

    # --- Auth (single local owner, server-side sessions) ---
    # Idle timeout (sliding) and absolute lifetime of a login session.
    session_idle_minutes: int = Field(default=30, ge=1, le=24 * 60)
    session_absolute_hours: int = Field(default=12, ge=1, le=7 * 24)
    # Mark auth cookies Secure. Keep false for plain-HTTP loopback; set true behind HTTPS.
    cookie_secure: bool = False
    # Browser origins allowed to send unsafe (state-changing) requests, in addition to the
    # API's own origin. Comma-separated in the environment.
    allowed_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "http://127.0.0.1:8080",
            "http://localhost:8080",
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    )
    # Login throttling: failed attempts allowed per client within the window.
    login_max_failures: int = Field(default=5, ge=1, le=100)
    login_window_seconds: int = Field(default=900, ge=1, le=24 * 3600)

    # --- Encrypted private blob storage (app.core.storage) ---
    # Directory holding encrypted source blobs (created with owner-only permissions).
    blob_dir: Path = Path("data/blobs")
    # 32-byte AES-256 key, base64url. Prefer ``blob_key_file`` (a file outside the database,
    # the blob directory and backups); the env var is a fallback.
    blob_key_file: Path | None = None
    blob_key: SecretStr | None = None

    # --- Backups, purge and raw-source retention (app.backup) ---
    # Owner-selected directory for encrypted backup archives. Keep it outside any web root and
    # off the blob directories (enforced); ideally on another disk.
    backup_dir: Path = Path("data/backups")
    # SEPARATE 32-byte AES-256 backup key, base64url (never the blob key). Prefer the file; it
    # may not live inside the backup or blob directories.
    backup_key_file: Path | None = None
    backup_key: SecretStr | None = None
    # Optional command prefix used to run pg_dump/pg_restore, e.g.
    # "docker compose exec -T postgres" (shell-style quoting). Empty: local client binaries
    # (major version >= the server's), connecting with ``database_url``.
    backup_pg_exec: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Raw source files (encrypted blobs) are deleted this many days after import by the
    # retention job; hashes and normalized records are kept. 0 keeps raw sources forever.
    raw_retention_days: int = Field(default=90, ge=0, le=36500)
    # Private derived data removed by purge (created by later features; may not exist yet).
    private_cache_dir: Path = Path("data/cache")
    model_artifact_dir: Path = Path("data/models")

    @field_validator("backup_pg_exec", mode="before")
    @classmethod
    def _split_pg_exec(cls, value: object) -> object:
        if isinstance(value, str):
            return shlex.split(value, posix=True)
        return value

    # --- Public research document store (app.research.filings.public_store) ---
    # Plain (unencrypted) content-addressed copies of public SEC documents. Kept apart from the
    # private ``blob_dir``: neither directory may contain the other.
    public_blob_dir: Path = Path("data/public")

    # --- Public research: FRED (app.research.fred) ---
    # User-provided FRED API key. Absent/empty disables the macro sync feature cleanly.
    fred_api_key: SecretStr | None = None
    # Retries after HTTP 429/5xx and connection errors. Attempts include the first request. The
    # wait starts at ``backoff`` and is multiplied after each failure, up to ``backoff_max``,
    # which also caps the server's Retry-After.
    fred_max_attempts: int = Field(default=3, ge=1, le=10)
    fred_backoff_seconds: float = Field(default=2.0, gt=0, le=90, allow_inf_nan=False)
    fred_backoff_multiplier: float = Field(default=2.0, ge=1, le=10, allow_inf_nan=False)
    fred_backoff_max_seconds: float = Field(default=30.0, gt=0, le=90, allow_inf_nan=False)
    # No retry starts later than this after the start of a whole macro sync, and its HTTP timeout is
    # cut to the time left. A sync runs inside a web request, which the bundled web server ends
    # after 120 s (frontend/nginx.conf).
    fred_retry_time_limit_seconds: float = Field(default=75.0, gt=0, le=90, allow_inf_nan=False)

    # --- Research assistant (app.research.assistant; WI-22) ---
    # The optional model is used only when BOTH an API key is set AND ``research_llm_enabled``
    # is explicitly true. It receives public evidence only (no tools, no credentials, no
    # private data). Without it, answers are deterministic templates or abstentions.
    research_llm_enabled: bool = False
    anthropic_api_key: SecretStr | None = None
    research_llm_model: str = Field(default="claude-sonnet-5-5", min_length=1, max_length=128)
    research_llm_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    # SDK retries per request (the retry budget); 0 disables retries.
    research_llm_max_retries: int = Field(default=1, ge=0, le=3)
    research_llm_effort: Literal["low", "medium", "high"] = "medium"
    # Per-request caps: estimated input tokens of the evidence packet and max output tokens.
    research_llm_max_input_tokens: int = Field(default=24_000, ge=1_000, le=200_000)
    research_llm_max_output_tokens: int = Field(default=4_000, ge=256, le=32_000)
    # Cost cap: total model tokens (input + output) allowed per UTC day across research runs.
    research_llm_daily_token_budget: int = Field(default=200_000, ge=0, le=10_000_000)

    @field_validator("fred_api_key", "anthropic_api_key", mode="before")
    @classmethod
    def _empty_key_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        if isinstance(value, SecretStr) and not value.get_secret_value().strip():
            return None
        return value

    # --- SEC EDGAR (app.research.edgar; public data, egress to SEC hosts only) ---
    # Descriptive User-Agent with a contact e-mail, required by SEC fair-access rules, e.g.
    # "Wealth Intelligence personal research you@example.com". No default: live SEC requests are
    # refused until it is set.
    sec_user_agent: str | None = None
    # Shared client rate limit (SEC's maximum is 10 req/s; stay well below it).
    sec_requests_per_second: float = Field(default=2.0, gt=0, le=10)
    # Serve a cached SEC response without revalidating it for this long (0 = always revalidate).
    sec_cache_ttl_seconds: int = Field(default=3600, ge=0, le=7 * 24 * 3600)
    # Retries, as for FRED above. The time limit is for one document, not a whole sync; the
    # default only stops a call that would otherwise wait far longer than usual.
    sec_max_attempts: int = Field(default=4, ge=1, le=10)
    sec_backoff_seconds: float = Field(default=1.0, gt=0, le=300, allow_inf_nan=False)
    sec_backoff_multiplier: float = Field(default=2.0, ge=1, le=10, allow_inf_nan=False)
    sec_backoff_max_seconds: float = Field(default=60.0, gt=0, le=300, allow_inf_nan=False)
    sec_retry_time_limit_seconds: float = Field(default=600.0, gt=0, le=3600, allow_inf_nan=False)
    # Offline replay (synthetic demo, E2E and the research benchmark only): when set, SEC and
    # FRED requests are answered from recorded public-shaped files in this directory (see
    # app.research.replay) and the network is never used. Leave unset for live data.
    public_replay_dir: Path | None = None

    # --- IBKR Flex Web Service (app.ingestion.ibkr_flex_client; read-only, opt-in) ---
    # The Flex token is a URL parameter: keep it in a file outside the repo, database and
    # backups (``ibkr_flex_token_file``); the env var is a fallback. Neither is ever stored in
    # the database or logged. Absent token/query id disables live sync (manual XML upload
    # remains available).
    ibkr_flex_token_file: Path | None = None
    ibkr_flex_token: SecretStr | None = None
    ibkr_flex_query_id: SecretStr | None = None
    # Pinned endpoint: the base URL's host must be one of ``ibkr_flex_allowed_hosts``, all of
    # which must be IBKR hosts. Requests never follow redirects.
    ibkr_flex_base_url: str = (
        "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
    )
    ibkr_flex_allowed_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "ndcdyn.interactivebrokers.com",
            "gdcdyn.interactivebrokers.com",
        ]
    )
    # Bounded attempts per step (SendRequest, then GetStatement polling).
    ibkr_flex_max_attempts: int = Field(default=6, ge=1, le=20)
    ibkr_flex_timeout_seconds: float = Field(default=30.0, gt=0, le=300)

    @field_validator("ibkr_flex_token", "ibkr_flex_query_id", mode="before")
    @classmethod
    def _empty_flex_secret_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("ibkr_flex_allowed_hosts", mode="before")
    @classmethod
    def _split_flex_hosts(cls, value: object) -> object:
        if isinstance(value, str):
            value = [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("ibkr_flex_allowed_hosts")
    @classmethod
    def _flex_hosts_are_ibkr(cls, value: list[str]) -> list[str]:
        hosts = [h.lower() for h in value]
        for host in hosts:
            if host != "interactivebrokers.com" and not host.endswith(".interactivebrokers.com"):
                raise ValueError("IBKR Flex hosts must be interactivebrokers.com hosts")
        return hosts

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip().rstrip("/") for part in value.split(",") if part.strip()]
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings (cached). Tests should construct ``Settings`` directly."""
    return Settings()
