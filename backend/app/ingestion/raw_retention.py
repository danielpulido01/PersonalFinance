"""How long an uploaded raw file is kept, and the marker left once it is gone.

Imports set and read these values; :mod:`app.backup.retention` runs the job that deletes files.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.core.config import Settings

#: ``SourceFile.encrypted_blob_ref`` of a file whose raw blob was deleted by retention.
RAW_EXPIRED_REF = "expired"


def retention_until_for(settings: Settings, imported_on: date) -> date | None:
    """The retention date for a file imported on ``imported_on`` (None = keep forever)."""
    if settings.raw_retention_days == 0:
        return None
    return imported_on + timedelta(days=settings.raw_retention_days)
