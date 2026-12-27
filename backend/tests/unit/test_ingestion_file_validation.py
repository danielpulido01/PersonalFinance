"""Adversarial upload fixtures (all generated in memory, synthetic) are rejected."""

from __future__ import annotations

import hashlib
import io
import zipfile
from typing import Any

import openpyxl
import pytest

from app.ingestion.adapters import CsvAdapter, XlsxAdapter
from app.ingestion.adapters import xlsx_adapter as xlsx_module
from app.ingestion.errors import FileErrorCode, ImportFileError
from app.ingestion.examples import example_ref
from app.ingestion.file_validation import (
    DEFAULT_MAX_FILE_BYTES,
    ArchiveLimits,
    format_from_filename,
    read_bounded,
    validate_upload,
)
from app.ingestion.profiles import ProfileFormat
from tests.support import ingestion_fixtures as fx
from tests.support.api import make_settings

CRC_XLSX = example_ref("Synthetic CRC checking (XLSX)")
CARD = example_ref("Synthetic USD credit card (CSV)")


def _reject(code: FileErrorCode, data: bytes, filename: str, **kw: Any) -> None:
    with pytest.raises(ImportFileError) as info:
        validate_upload(io.BytesIO(data), filename, **kw)
    assert info.value.code == code


def test_default_size_cap_is_15_mb_and_configurable() -> None:
    assert DEFAULT_MAX_FILE_BYTES == 15 * 1024 * 1024
    settings = make_settings(import_max_file_bytes=1024)
    assert settings.import_max_file_bytes == 1024
    assert make_settings().import_max_file_bytes == DEFAULT_MAX_FILE_BYTES


def test_valid_uploads_pass_with_digest() -> None:
    data = fx.crc_checking_csv()
    validated = validate_upload(io.BytesIO(data), "statement.CSV")
    assert validated.format == "csv"
    assert validated.sha256 == hashlib.sha256(data).hexdigest()
    xlsx = fx.crc_checking_xlsx()
    assert validate_upload(io.BytesIO(xlsx), "statement.xlsx").format == "xlsx"


def test_size_cap() -> None:
    _reject(FileErrorCode.FILE_TOO_LARGE, b"a" * 1025, "big.csv", max_bytes=1024)
    assert read_bounded(io.BytesIO(b"a" * 1024), 1024)[0] == b"a" * 1024
    _reject(FileErrorCode.EMPTY_FILE, b"", "empty.csv")
    with pytest.raises(ImportFileError) as info:
        CsvAdapter(max_bytes=10).parse(io.BytesIO(b"x" * 11), CARD)
    assert info.value.code == FileErrorCode.FILE_TOO_LARGE


@pytest.mark.parametrize(
    ("filename", "code"),
    [
        ("statement.xlsm", FileErrorCode.MACRO_CONTENT),
        ("statement.XLSB", FileErrorCode.MACRO_CONTENT),
        ("statement.xltm", FileErrorCode.MACRO_CONTENT),
        ("statement.xls", FileErrorCode.UNSUPPORTED_FORMAT),
        ("statement.ods", FileErrorCode.UNSUPPORTED_FORMAT),
        ("statement.pdf", FileErrorCode.UNSUPPORTED_EXTENSION),
        ("statement.csv.exe", FileErrorCode.UNSUPPORTED_EXTENSION),
        ("statement", FileErrorCode.UNSUPPORTED_EXTENSION),
        ("statement.txt", FileErrorCode.UNSUPPORTED_EXTENSION),
    ],
)
def test_extension_allow_list(filename: str, code: FileErrorCode) -> None:
    with pytest.raises(ImportFileError) as info:
        format_from_filename(filename)
    assert info.value.code == code


def test_expected_format_must_match() -> None:
    _reject(FileErrorCode.FORMAT_PROFILE_MISMATCH, b"a,b\n", "x.csv", expected_format="xlsx")


@pytest.mark.parametrize(
    ("data", "filename", "code"),
    [
        (b"%PDF-1.7 synthetic", "renamed.csv", FileErrorCode.SIGNATURE_MISMATCH),
        (b"MZ\x90\x00synthetic", "renamed.csv", FileErrorCode.SIGNATURE_MISMATCH),
        (b"PK\x03\x04synthetic", "renamed.csv", FileErrorCode.SIGNATURE_MISMATCH),
        (b"a,b\n1,\x002\n", "nul.csv", FileErrorCode.BINARY_CONTENT),
        (b"Date,Amount\n01/01/2026,1.00\n", "text.xlsx", FileErrorCode.SIGNATURE_MISMATCH),
        (
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64,
            "legacy.xlsx",
            FileErrorCode.UNSUPPORTED_FORMAT,
        ),
        (b"PK\x03\x04not really a zip", "broken.xlsx", FileErrorCode.ARCHIVE_INVALID),
    ],
)
def test_signature_checks(data: bytes, filename: str, code: FileErrorCode) -> None:
    _reject(code, data, filename)


def _zip(members: dict[str, bytes], *, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return out.getvalue()


def test_macro_workbook_renamed_to_xlsx_is_rejected() -> None:
    base = fx.crc_checking_xlsx()
    with_vba = fx.rewrite_zip(base, {}, {"xl/vbaProject.bin": b"synthetic-not-real-vba"})
    _reject(FileErrorCode.MACRO_CONTENT, with_vba, "innocent.xlsx")
    types = zipfile.ZipFile(io.BytesIO(base)).read("[Content_Types].xml")
    macro_types = types.replace(
        b"spreadsheetml.sheet.main+xml", b"ms-excel.sheet.macroEnabled.main+xml"
    )
    _reject(
        FileErrorCode.MACRO_CONTENT,
        fx.rewrite_zip(base, {"[Content_Types].xml": macro_types}),
        "innocent.xlsx",
    )
    for part in ("xl/macrosheets/sheet1.xml", "xl/activeX/activeX1.xml", "xl/embeddings/o.bin"):
        _reject(FileErrorCode.MACRO_CONTENT, fx.rewrite_zip(base, {}, {part: b"x"}), "a.xlsx")


def test_printer_settings_bin_is_allowed() -> None:
    data = fx.rewrite_zip(
        fx.crc_checking_xlsx(), {}, {"xl/printerSettings/printerSettings1.bin": b"\x00\x01"}
    )
    assert validate_upload(io.BytesIO(data), "a.xlsx").format == "xlsx"


def test_zip_bomb_is_rejected_before_parsing() -> None:
    bomb = fx.rewrite_zip(
        fx.crc_checking_xlsx(), {}, {"xl/media/padding.xml": b"0" * (20 * 1024 * 1024)}
    )
    assert len(bomb) < 1024 * 1024  # tiny on disk, 20 MB expanded (ratio ~1000x)
    _reject(FileErrorCode.ARCHIVE_TOO_LARGE, bomb, "bomb.xlsx")
    with pytest.raises(ImportFileError) as info:
        XlsxAdapter().parse(io.BytesIO(bomb), CRC_XLSX)
    assert info.value.code == FileErrorCode.ARCHIVE_TOO_LARGE


def test_archive_total_size_and_member_count_limits() -> None:
    base = fx.crc_checking_xlsx()
    _reject(
        FileErrorCode.ARCHIVE_TOO_LARGE,
        base,
        "a.xlsx",
        archive_limits=ArchiveLimits(max_total_uncompressed=1000),
    )
    _reject(
        FileErrorCode.ARCHIVE_TOO_LARGE, base, "a.xlsx", archive_limits=ArchiveLimits(max_members=3)
    )


def test_archive_structure_and_encryption() -> None:
    _reject(FileErrorCode.ARCHIVE_INVALID, _zip({"hello.txt": b"synthetic"}), "a.xlsx")
    base = bytearray(fx.crc_checking_xlsx())
    # Set the "encrypted" general-purpose flag on every local and central directory header.
    for sig, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while (pos := base.find(sig, start)) != -1:
            base[pos + offset] |= 0x1
            start = pos + 4
    _reject(FileErrorCode.ENCRYPTED_ARCHIVE, bytes(base), "a.xlsx")


def test_hostile_xml_entities_are_rejected() -> None:
    base = fx.crc_checking_xlsx()
    sheet = "xl/worksheets/sheet1.xml"
    xml = zipfile.ZipFile(io.BytesIO(base)).read(sheet)
    lol = (
        b'<!DOCTYPE worksheet [<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
    )
    assert not xml.startswith(b"<?xml")
    hostile = lol + xml.replace(b"Cuenta", b"&lol2;")
    data = fx.rewrite_zip(base, {sheet: hostile})
    with pytest.raises(ImportFileError) as info:
        XlsxAdapter().parse(io.BytesIO(data), CRC_XLSX)
    assert info.value.code == FileErrorCode.ARCHIVE_INVALID


def test_forged_dimension_and_far_rows_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    base = fx.crc_checking_xlsx()
    sheet = "xl/worksheets/sheet1.xml"
    xml = zipfile.ZipFile(io.BytesIO(base)).read(sheet)
    forged = xml.replace(b'<dimension ref="A1:F14"', b'<dimension ref="A1:XFD1048576"')
    assert forged != xml
    result = XlsxAdapter().parse(io.BytesIO(fx.rewrite_zip(base, {sheet: forged})), CRC_XLSX)
    assert result.is_clean and len(result.typed_events) == 7
    # A row placed at the sheet's last row would expand to a million padding rows.
    far = xml.replace(
        b"</sheetData>",
        b'<row r="1048576"><c r="A1048576" t="inlineStr"><is><t>x</t></is></c></row></sheetData>',
    )
    monkeypatch.setattr(xlsx_module, "MAX_DATA_ROWS", 100)
    with pytest.raises(ImportFileError) as info:
        XlsxAdapter().parse(io.BytesIO(fx.rewrite_zip(base, {sheet: far})), CRC_XLSX)
    assert info.value.code == FileErrorCode.TOO_MANY_ROWS


def test_too_many_columns_and_oversized_cells() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Movimientos"
    ws.cell(row=1, column=300, value="far")
    out = io.BytesIO()
    wb.save(out)
    with pytest.raises(ImportFileError) as info:
        XlsxAdapter().parse(io.BytesIO(out.getvalue()), CRC_XLSX)
    assert info.value.code == FileErrorCode.TOO_MANY_COLUMNS
    with pytest.raises(ImportFileError) as info:
        CsvAdapter().parse(io.BytesIO((",".join(["a"] * 300) + "\n").encode()), CARD)
    assert info.value.code == FileErrorCode.TOO_MANY_COLUMNS
    with pytest.raises(ImportFileError) as info:
        CsvAdapter().parse(io.BytesIO(("a" * 10_001 + "\n").encode()), CARD)
    assert info.value.code == FileErrorCode.CELL_TOO_LARGE


def test_csv_row_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ingestion.adapters import csv_adapter

    monkeypatch.setattr(csv_adapter, "MAX_DATA_ROWS", 3)
    body = ",".join(fx.USD_CARD_HEADER) + "\n" + "04/01/2026,04/01/2026,A,1.00,USD,T\n" * 10
    with pytest.raises(ImportFileError) as info:
        CsvAdapter().parse(io.BytesIO(body.encode()), CARD)
    assert info.value.code == FileErrorCode.TOO_MANY_ROWS


def test_unsupported_extension_names_what_the_import_accepts() -> None:
    def message(expected: ProfileFormat | None) -> str:
        with pytest.raises(ImportFileError) as caught:
            validate_upload(io.BytesIO(b"x"), "statement.txt", expected_format=expected)
        assert caught.value.code is FileErrorCode.UNSUPPORTED_EXTENSION
        return caught.value.message

    assert message("ibkr_flex_xml") == "This import only accepts .xml files."
    assert message("csv") == "This import only accepts .csv files."
    assert message(None) == "Only .csv and .xlsx files are supported."


def test_error_message_names_the_columns_when_known() -> None:
    named = ImportFileError(FileErrorCode.MISSING_COLUMNS, "Amount, Currency")
    assert named.message == (
        "Columns required by the import profile are missing: Amount, Currency."
    )
    plain = ImportFileError(FileErrorCode.MISSING_COLUMNS)
    assert plain.message == "Columns required by the import profile are missing."
