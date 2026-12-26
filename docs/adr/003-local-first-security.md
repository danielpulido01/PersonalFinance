# ADR 003: Local-first security

- Status: Accepted (WI-01, WI-03, WI-25, WI-23)
- Date: 2026-12-26

## Context

The data is bank statements, card activity and brokerage history: highly sensitive and useless
to anyone but the owner. The cheapest way to protect it is to never put it on a server.

## Decision

* **Loopback only.** Compose publishes the UI (`127.0.0.1:8080`) and the API
  (`127.0.0.1:8000`) on loopback. PostgreSQL is on an `internal` network with **no host port**.
  The worker has no route to the internet in the base stack.
* **Single local owner.** First-run setup creates one owner once (`/auth/setup`). Passwords are
  hashed with Argon2id. Sessions are server-side, stored only as SHA-256 hashes, with a 30 min
  sliding idle timeout and a 12 h absolute lifetime. The `wi_session` cookie is `HttpOnly`,
  `SameSite=Strict`, `Path=/api`. Login is throttled (HTTP 429 with `Retry-After`).
* **CSRF and Origin.** Every unsafe request must carry an allowed `Origin`/`Referer`, and an
  authenticated unsafe request must also send `X-CSRF-Token` matching the cookie and the hash
  stored with the session.
* **Encrypted raw files.** Uploaded statements are stored as AES-256-GCM blobs with fresh 96-bit
  nonces, the blob id bound as AAD, opaque ids and no original filenames
  (`app/core/storage.py`). The key lives in a file outside the database, blob directory and
  backups (`WI_BLOB_KEY_FILE`).
* **Encrypted backups** with a separate key (`app/backup`, ADR 004 and the runbook).
* **No telemetry.** Logs carry codes, counts, timestamps and opaque ids. `app/core/redaction.py`
  masks tokens, keys, cookies, Authorization values and every secret setting. Error bodies are
  fixed messages with a request id.
* **Least data.** Account labels are owner aliases; raw account numbers are never stored.

## Consequences

* Every route is authenticated (enumerated in `tests/unit/test_route_auth.py`); the release
  security suite (`tests/integration/test_security_release.py`) checks logs, uploads, CSRF/Origin,
  file access and outbound payloads.
* Normalized rows in PostgreSQL are **not** encrypted by the app. The owner should use full-disk
  encryption; backups are encrypted.
* There is no password reset: recovery is a restore or a purge.
* Serving the app beyond loopback (HTTPS, other users) is explicitly unsupported in the MVP. The
  threat model lists what would be needed.
