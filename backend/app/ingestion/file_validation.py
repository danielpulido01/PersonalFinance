"""Upload validation before any parsing (blueprint section 4, step 1).

Checks, in order: size cap (streamed, with a SHA-256 digest), extension allow-list, magic
signature vs extension, and for XLSX an archive inspection that rejects macro/VBA content,
encrypted members and excessive decompressed size *before* openpyxl sees the bytes.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from dataclasses import dataclass
from pathlib import PurePath
from typing import BinaryIO, Final

from app.ingestion.errors import FileErrorCode, ImportFileError
from app.ingestion.profiles import ProfileFormat

DEFAULT_MAX_FILE_BYTES: Final = 15 * 1024 * 1024
_CHUNK = 64 * 1024

ZIP_SIGNATURE: Final = b"PK\x03\x04"
OLE_SIGNATURE: Final = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # legacy .xls / encrypted OOXML
_BINARY_SIGNATURES: Final = (
    ZIP_SIGNATURE,
    b"PK\x05\x06",
    OLE_SIGNATURE,
    b"%PDF",
    b"MZ",
    b"\x1f\x8b",
    b"\x7fELF",
    b"\x89PNG",
    b"\xff\xd8\xff",
    b"Rar!",
    b"7z\xbc\xaf",
)
_MACRO_EXTENSIONS: Final = frozenset({".xlsm", ".xltm", ".xlam", ".xlsb", ".xla"})
_UNSUPPORTED_SPREADSHEETS: Final = frozenset({".xls", ".xlt", ".ods", ".numbers"})
_EXTENSIONS: Final[dict[str, ProfileFormat]] = {
    ".csv": "csv",
    ".xlsx": "xlsx",
    ".xml": "ibkr_flex_xml",
}


@dataclass(frozen=True, slots=True)
class ArchiveLimits:
    max_members: int = 1000
    max_total_uncompressed: int = 100 * 1024 * 1024
    max_member_uncompressed: int = 64 * 1024 * 1024
    max_compression_ratio: int = 150
    #: Members smaller than this are exempt from the ratio check (tiny XML compresses well).
    ratio_exempt_below: int = 1024 * 1024


DEFAULT_ARCHIVE_LIMITS: Final = ArchiveLimits()


@dataclass(frozen=True, slots=True)
class ValidatedFile:
    data: bytes
    sha256: str
    format: ProfileFormat


def read_bounded(stream: BinaryIO, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> tuple[bytes, str]:
    """Read at most ``max_bytes`` (streaming digest). Raises ``file_too_large`` beyond that."""
    digest = hashlib.sha256()
    buffer = io.BytesIO()
    total = 0
    while chunk := stream.read(_CHUNK):
        total += len(chunk)
        if total > max_bytes:
            raise ImportFileError(FileErrorCode.FILE_TOO_LARGE)
        digest.update(chunk)
        buffer.write(chunk)
    if total == 0:
        raise ImportFileError(FileErrorCode.EMPTY_FILE)
    return buffer.getvalue(), digest.hexdigest()


def unsupported_extension(expected_format: ProfileFormat | None = None) -> ImportFileError:
    """The error names the extension the chosen import accepts, when that is known."""
    accepted = next((ext for ext, fmt in _EXTENSIONS.items() if fmt == expected_format), None)
    return ImportFileError(
        FileErrorCode.UNSUPPORTED_EXTENSION,
        message=f"This import only accepts {accepted} files." if accepted else None,
    )


def format_from_filename(
    filename: str, *, expected_format: ProfileFormat | None = None
) -> ProfileFormat:
    """Map the (client-supplied) file name's extension to a format; the name is not stored."""
    suffix = PurePath(filename.replace("\\", "/")).suffix.lower()
    if suffix in _MACRO_EXTENSIONS:
        raise ImportFileError(FileErrorCode.MACRO_CONTENT)
    if suffix in _UNSUPPORTED_SPREADSHEETS:
        raise ImportFileError(FileErrorCode.UNSUPPORTED_FORMAT)
    try:
        return _EXTENSIONS[suffix]
    except KeyError:
        raise unsupported_extension(expected_format) from None


def check_signature(data: bytes, fmt: ProfileFormat) -> None:
    """Content must match the claimed format (magic bytes, no binary payload in CSV)."""
    if not data:
        raise ImportFileError(FileErrorCode.EMPTY_FILE)
    if fmt == "xlsx":
        if data.startswith(OLE_SIGNATURE):  # .xls or a password-protected workbook
            raise ImportFileError(FileErrorCode.UNSUPPORTED_FORMAT)
        if not data.startswith(ZIP_SIGNATURE):
            raise ImportFileError(FileErrorCode.SIGNATURE_MISMATCH)
        return
    if any(data.startswith(sig) for sig in _BINARY_SIGNATURES):
        raise ImportFileError(FileErrorCode.SIGNATURE_MISMATCH)
    if b"\x00" in data:
        raise ImportFileError(FileErrorCode.BINARY_CONTENT)


def _is_macro_member(name: str) -> bool:
    lowered = name.lower()
    return (
        "vbaproject" in lowered
        or "vbadata" in lowered
        or lowered.startswith("xl/macrosheets/")
        or lowered.startswith("xl/activex/")
        or lowered.startswith("xl/embeddings/")
        or lowered.endswith((".exe", ".dll", ".vbs", ".js"))
        # Excel stores printer settings as opaque .bin parts; any other binary part is refused.
        or (lowered.endswith(".bin") and not lowered.startswith("xl/printersettings/"))
    )


def inspect_xlsx_archive(data: bytes, limits: ArchiveLimits = DEFAULT_ARCHIVE_LIMITS) -> None:
    """Reject macro-enabled, encrypted, malformed or zip-bomb workbooks.

    Declared member sizes are a hard bound: Python's ``zipfile`` (used by openpyxl) never
    yields more than ``file_size`` bytes per member and fails on CRC mismatch.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise ImportFileError(FileErrorCode.ARCHIVE_INVALID) from exc
    with archive:
        members = archive.infolist()
        if len(members) > limits.max_members:
            raise ImportFileError(FileErrorCode.ARCHIVE_TOO_LARGE)
        names = {m.filename for m in members}
        if "[Content_Types].xml" not in names or "xl/workbook.xml" not in names:
            raise ImportFileError(FileErrorCode.ARCHIVE_INVALID)
        total = 0
        for member in members:
            if member.flag_bits & 0x1:
                raise ImportFileError(FileErrorCode.ENCRYPTED_ARCHIVE)
            if _is_macro_member(member.filename):
                raise ImportFileError(FileErrorCode.MACRO_CONTENT)
            if member.file_size > limits.max_member_uncompressed:
                raise ImportFileError(FileErrorCode.ARCHIVE_TOO_LARGE)
            if (
                member.file_size >= limits.ratio_exempt_below
                and member.file_size > max(member.compress_size, 1) * limits.max_compression_ratio
            ):
                raise ImportFileError(FileErrorCode.ARCHIVE_TOO_LARGE)
            total += member.file_size
            if total > limits.max_total_uncompressed:
                raise ImportFileError(FileErrorCode.ARCHIVE_TOO_LARGE)
        try:
            content_types = archive.read("[Content_Types].xml")
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise ImportFileError(FileErrorCode.ARCHIVE_INVALID) from exc
    lowered = content_types.lower()
    if b"macroenabled" in lowered or b"vbaproject" in lowered or b"activex" in lowered:
        raise ImportFileError(FileErrorCode.MACRO_CONTENT)


def validate_upload(
    stream: BinaryIO,
    filename: str,
    *,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    expected_format: ProfileFormat | None = None,
    archive_limits: ArchiveLimits = DEFAULT_ARCHIVE_LIMITS,
) -> ValidatedFile:
    """Run every upload check; returns the bytes, their SHA-256 and the detected format.

    ``app.ingestion.staging.create_import`` then stores the bytes encrypted under an opaque id.
    """
    fmt = format_from_filename(filename, expected_format=expected_format)
    if expected_format is not None and fmt != expected_format:
        raise ImportFileError(FileErrorCode.FORMAT_PROFILE_MISMATCH)
    data, sha256 = read_bounded(stream, max_bytes)
    check_signature(data, fmt)
    if fmt == "xlsx":
        inspect_xlsx_archive(data, archive_limits)
    return ValidatedFile(data=data, sha256=sha256, format=fmt)
