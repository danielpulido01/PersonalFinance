# Wealth Intelligence threat model (MVP, local-first)

This is the threat model for the MVP (release 0.1.0), taken from blueprint section 9. Each mitigation links to the code or test that enforces it. Update this file when a task adds a new asset, trust boundary or mitigation. Design rationale: [ADR 003](../adr/003-local-first-security.md) (local-first security) and [ADR 006](../adr/006-public-only-default-llm.md) (public-only research).

## Scope and assumptions

- **Deployment:** one person on their own computer. Docker Compose binds the UI and API to `127.0.0.1` only. PostgreSQL sits on an internal network with no host port. There is no remote deployment by default.
- **Users:** a single local owner. There are no other accounts, tenants or roles.
- **Trusted:** the host OS, the owner's user account and Docker. **Untrusted:** any other origin open in the browser, uploaded files, provider responses (IBKR, SEC, FRED) and model output.
- **Out of scope for the MVP:** a compromised OS, an unlocked and unattended computer, a malicious local administrator, and hosted or multi-user deployments. A hosted version would first need TLS, per-user tenancy, proper key management, monitoring and a fresh threat review.

## Assets

| Asset | Where it lives |
|---|---|
| Source statements and trade history (raw files) | Encrypted blobs in `WI_BLOB_DIR` (`app/core/storage.py`) |
| Normalized transactions, balances and positions | PostgreSQL `private` schema (protect with disk/volume encryption and encrypted backups) |
| Owner credentials | Argon2id hash in `private.owner_account`. Sessions are stored only as SHA-256 hashes in `private.auth_session` |
| Blob encryption key | A file at `WI_BLOB_KEY_FILE` (outside the DB, the blob directory and backups), with `WI_BLOB_KEY` as a fallback |
| Provider tokens (IBKR Flex token, FRED key, optional model key) | `WI_IBKR_FLEX_TOKEN_FILE` (preferred) or `.env`; never in git, the database, backups or the frontend. Masked in logs as `SecretStr` values and URL parameters |
| Backup archives and the backup key | Encrypted archives in the owner-selected `WI_BACKUP_DIR` (outside web roots and blob dirs, enforced); the separate backup key in `WI_BACKUP_KEY_FILE` |
| Public research data | `research`/`market` schemas and `WI_PUBLIC_BLOB_DIR`; not sensitive, but its integrity matters for answers |

## Threats and mitigations

| Threat | Mitigation (implemented unless marked TODO) | Verification |
|---|---|---|
| Raw files exposed via disk or backup | AES-256-GCM with a fresh 96-bit random nonce per blob. The AAD binds each ciphertext to its blob id. Blob ids are opaque random values, and original filenames and paths are never stored. Directories get `0700` and files `0600` (POSIX). The key file is refused if it sits inside the blob dir. A missing, malformed or wrong key raises a typed `StorageError` and never returns plaintext. Backups (`app/backup`): `pg_dump` + blobs + manifest in a tar encrypted with a **separate** backup key (AES-256-GCM STREAM chunks: wrong key, tampering, truncation and reordering fail); the blob key is never inside; restore verifies everything before touching an empty target | `tests/unit/test_storage.py` (wrong/absent/malformed key, tampering, AAD swap, path traversal, permissions); `tests/unit/test_backup_crypto.py`, `tests/integration/test_backup_restore_purge.py`; the Compose [restore drill](../runbook/backup-restore-drill-log.md) (wrong key, truncated archive, identical restore) |
| Unauthorized local or network access | Loopback-only ports and no DB host port (`compose.yaml`). Single owner created once by first-run setup. Argon2id hashing (argon2-cffi). Server-side sessions with a 30 min sliding idle timeout and a 12 h absolute lifetime. The `wi_session` cookie is `HttpOnly`, `SameSite=Strict`, `Path=/api`, with `Secure` configurable. Login throttling per client plus a global cap (HTTP 429 with `Retry-After`). Logout deletes the server-side session | `tests/unit/test_route_auth.py` enumerates every route and rejects unauthenticated access. `tests/integration/test_auth_flow.py` covers setup-once, expiry, logout replay and rate limiting |
| Cross-site request forgery | Every unsafe method must send an `Origin` (or `Referer`) equal to the API's own origin or `WI_ALLOWED_ORIGINS`. Authenticated unsafe requests also need `X-CSRF-Token` matching both the `wi_csrf` cookie and the hash stored with the session (a synchronizer token delivered as a double-submit cookie). SameSite=Strict adds a further layer | Origin tests in `test_route_auth.py`. CSRF tests in `test_auth_flow.py`, including a forged cookie+header pair |
| Cross-workspace data access | `CurrentWorkspace` is resolved from the session on the server. `WorkspaceContext.scope()` filters private queries. Composite workspace FKs exist in the DB (WI-02). Client-sent workspace ids are ignored | `test_current_workspace_is_server_side`, plus the WI-02 schema constraint tests |
| Secret leakage (logs, errors, git) | `app/core/redaction.py` masks `t=`, `token=`, `api_key=` and similar parameters, `Authorization`/Bearer/Basic values, auth cookies and the literal value of every `SecretStr` setting (including the DB password). It runs as a filter on the only log handler. Access logs record route templates without query strings. Error bodies are fixed messages. `.env` and `secrets/` are git-ignored. CI runs gitleaks over the full history (`.gitleaks.toml`) | `tests/unit/test_redaction.py`, the `secret-scan` CI job and `test_env_example_has_no_real_secrets` |
| Malicious upload | `app/ingestion/file_validation.py` before any parsing: streamed size cap (15 MB default), extension allow-list, magic signature vs extension, XLSX archive inspection (macro/VBA, encrypted members, zip bombs, member count and total size), forged dimensions and row/column/cell bounds, hostile XML (entities/DTD) rejected for Flex XML. Files are never executed. Storage prevents path traversal (blob ids are validated hex). The MVP has no CSV export, so formula escaping at export does not apply yet | `tests/unit/test_ingestion_file_validation.py`, `test_upload_attacks_are_rejected_and_blobs_are_encrypted` in `tests/integration/test_security_release.py` |
| SQL injection | SQLAlchemy parameterized queries only; the few `psql` metadata queries of backup/restore are constants. Statement parameters are hidden from logs. Not done: least-privileged DB roles and a separate research role (residual risk) | Schema and integration tests |
| Research prompt injection | Public-only retrieval; filing HTML stored and rendered as plain text, never executed; instructions inside filings ignored; the deterministic template answers by default; an optional model gets only the evidence packet and its strict JSON claims must cite supplied evidence ids, numbers come from deterministic calculations, model output never triggers commands or URLs | Injection questions I01-I03 in research benchmark v1 (`tests/integration/test_research_benchmark.py`), `tests/unit/test_research_assistant.py`, `tests/unit/test_filing_index.py` |
| Accidental outbound disclosure | Research code cannot import private modules or reference the private schema; outbound model calls are off by default (`WI_RESEARCH_LLM_ENABLED=false`); outbound hosts are SEC, FRED, pinned IBKR hosts and the optional model only; the base Compose worker has no internet route; demo/CI use the offline replay | `tests/unit/test_research_boundary.py`, `test_outbound_payloads_carry_no_private_data` (recording fake provider), research benchmark leakage gate (0 findings) |
| Incorrect or misleading finance output | Reconciliation gates, ledger invariants in DB and code, source lineage, coverage/staleness flags, unknown is never zero, partial results labeled, no AI-generated totals | Golden scenarios and property tests (`tests/unit/test_portfolio_analytics_golden.py`, `test_ledger_domain.py`, `test_fx_conversion.py`), [calculations](../calculations/README.md) |
| Accidental deletion or corruption | Posted entries are immutable (DB triggers, WI-02); corrections are reversal + replacement. Audit events record setup, login, logout and raw-source expiry. Purge needs the exact phrase `DELETE ALL PRIVATE DATA` plus the owner password. Encrypted backups and a scripted restore drill; migrations run in a one-shot service after a backup (runbook) | Ledger invariant tests, `tests/integration/test_backup_restore_purge.py`, [drill log](../runbook/backup-restore-drill-log.md) |

## Residual risks and limits

- Blob encryption covers raw source files only. Normalized rows in PostgreSQL are not encrypted by the app, so use OS full-disk encryption and encrypted backups.
- Login throttling is in memory and per process. It resets on restart, which is acceptable for a single local process.
- With `WI_COOKIE_SECURE=false` (the plain-HTTP loopback default), cookies are not marked `Secure`. Set it to `true` whenever the app is served over HTTPS or beyond loopback.
- Anyone with OS-level access to the owner's account can read the key file. Losing the key makes stored blobs unrecoverable, by design.
- There is no password reset flow. Recovery means restoring a backup, a privacy purge or a full reset ([runbook](../runbook/README.md#3-reset)).
- No least-privileged database roles: the API, worker and research code share one DB role. The research/private boundary is enforced by code structure and tests, not by PostgreSQL permissions.
- Live IBKR sync needs the worker to reach the internet; the base Compose stack gives it no egress, and there is no egress allowlist proxy yet (TODO in `compose.yaml`).
- Backup restore drills are manual (scripted); nothing schedules backups or retention automatically.
- Uploaded statements are encrypted, but the normalized rows and the public research data are not; screenshots and demos must only use the synthetic dataset.
