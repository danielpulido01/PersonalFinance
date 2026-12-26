"""Typed backup/restore/purge errors. Messages are fixed codes: never paths, keys or data."""

from __future__ import annotations


class BackupError(Exception):
    code = "backup_error"

    def __init__(self, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(self.code)


class BackupKeyMissingError(BackupError):
    code = "backup_key_missing"


class BackupKeyInvalidError(BackupError):
    code = "backup_key_invalid"


class BackupKeyUnsafeError(BackupError):
    """The backup key equals the blob key or its file sits inside a backup/blob directory."""

    code = "backup_key_unsafe"


class BackupLocationError(BackupError):
    """The backup directory overlaps the private/public blob directories."""

    code = "backup_location_unsafe"


class BackupNotFoundError(BackupError):
    code = "backup_not_found"


class BackupDecryptionError(BackupError):
    """Wrong key, or the archive was tampered with or truncated."""

    code = "backup_decryption_failed"


class BackupManifestError(BackupError):
    """The decrypted archive is structurally invalid (bad manifest, missing/extra/altered file)."""

    code = "backup_manifest_invalid"


class BackupIncompatibleError(BackupError):
    """The archive's format or schema revision is unknown to this version of the app."""

    code = "backup_incompatible"


class RestoreTargetNotEmptyError(BackupError):
    code = "restore_target_not_empty"


class PgToolError(BackupError):
    """pg_dump/pg_restore is unavailable or failed (its output is never echoed)."""

    code = "pg_tool_failed"
