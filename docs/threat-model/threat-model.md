# Wealth Intelligence threat model (MVP, local-first)

This is the basic threat model for the MVP, taken from blueprint section 9. Each mitigation links to the code or test that enforces it. Update this file when a task adds a new asset, trust boundary or mitigation.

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
| Provider tokens (IBKR Flex, FRED) | Local `.env` or secret file, never in git or the frontend (TODO(WI-14/WI-19)) |

## Threats and mitigations

| Threat | Mitigation (implemented unless marked TODO) | Verification |
|---|---|---|
| Raw files exposed via disk or backup | AES-256-GCM with a fresh 96-bit random nonce per blob. The AAD binds each ciphertext to its blob id. Blob ids are opaque random values, and original filenames and paths are never stored. Directories get `0700` and files `0600` (POSIX). The key file is refused if it sits inside the blob dir. A missing, malformed or wrong key raises a typed `StorageError` and never returns plaintext. Encrypted backups: TODO(WI-23) | `tests/unit/test_storage.py` (wrong/absent/malformed key, tampering, AAD swap, path traversal, permissions) |
| Unauthorized local or network access | Loopback-only ports and no DB host port (`compose.yaml`). Single owner created once by first-run setup. Argon2id hashing (argon2-cffi). Server-side sessions with a 30 min sliding idle timeout and a 12 h absolute lifetime. The `wi_session` cookie is `HttpOnly`, `SameSite=Strict`, `Path=/api`, with `Secure` configurable. Login throttling per client plus a global cap (HTTP 429 with `Retry-After`). Logout deletes the server-side session | `tests/unit/test_route_auth.py` enumerates every route and rejects unauthenticated access. `tests/integration/test_auth_flow.py` covers setup-once, expiry, logout replay and rate limiting |
| Cross-site request forgery | Every unsafe method must send an `Origin` (or `Referer`) equal to the API's own origin or `WI_ALLOWED_ORIGINS`. Authenticated unsafe requests also need `X-CSRF-Token` matching both the `wi_csrf` cookie and the hash stored with the session (a synchronizer token delivered as a double-submit cookie). SameSite=Strict adds a further layer | Origin tests in `test_route_auth.py`. CSRF tests in `test_auth_flow.py`, including a forged cookie+header pair |
| Cross-workspace data access | `CurrentWorkspace` is resolved from the session on the server. `WorkspaceContext.scope()` filters private queries. Composite workspace FKs exist in the DB (WI-02). Client-sent workspace ids are ignored | `test_current_workspace_is_server_side`, plus the WI-02 schema constraint tests |
| Secret leakage (logs, errors, git) | `app/core/redaction.py` masks `t=`, `token=`, `api_key=` and similar parameters, `Authorization`/Bearer/Basic values, auth cookies and the literal value of every `SecretStr` setting (including the DB password). It runs as a filter on the only log handler. Access logs record route templates without query strings. Error bodies are fixed messages. `.env` and `secrets/` are git-ignored. CI runs gitleaks over the full history (`.gitleaks.toml`) | `tests/unit/test_redaction.py`, the `secret-scan` CI job and `test_env_example_has_no_real_secrets` |
| Malicious upload | TODO(WI-04): size limits, real file-type checks, archive bounds, safe XML, CSV formula escaping at export. Storage already prevents path traversal (blob ids are validated hex) | — |
| SQL injection | SQLAlchemy parameterized queries only. Statement parameters are hidden from logs. TODO: least-privileged roles and a separate research DB role | Schema and integration tests |
| Research prompt injection and outbound disclosure | TODO(WI-19/WI-21): public-only retrieval, an egress allowlist, and outbound LLM calls disabled by default | — |
| Accidental deletion or corruption | Posted entries are immutable (DB triggers, WI-02). Audit events record setup, login and logout. TODO(WI-23): explicit purge confirmation and a backup/restore drill | WI-02 ledger invariant tests |

## Residual risks and limits

- Blob encryption covers raw source files only. Normalized rows in PostgreSQL are not encrypted by the app, so use OS full-disk encryption and encrypted backups.
- Login throttling is in memory and per process. It resets on restart, which is acceptable for a single local process.
- With `WI_COOKIE_SECURE=false` (the plain-HTTP loopback default), cookies are not marked `Secure`. Set it to `true` whenever the app is served over HTTPS or beyond loopback.
- Anyone with OS-level access to the owner's account can read the key file. Losing the key makes stored blobs unrecoverable, by design.
- There is no password reset flow. Recovery means a privacy purge or a DB reset (TODO(WI-23)).
