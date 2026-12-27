"""Error codes of file imports (bank and broker files, FX and prices).

Two levels, both with fixed machine-readable codes (never echoing file content):

* :class:`ImportFileError` - the whole file is rejected (wrong format, too large, macro content,
  missing mapped columns...). Nothing from it may be staged.
* :class:`RowErrorCode` - one row (or one statement metadata line) is invalid. The adapter keeps
  parsing and reports every row error with its row number and column; nothing is coerced.
"""

from __future__ import annotations

from enum import StrEnum


class FileErrorCode(StrEnum):
    EMPTY_FILE = "empty_file"
    FILE_TOO_LARGE = "file_too_large"
    UNSUPPORTED_EXTENSION = "unsupported_extension"
    UNSUPPORTED_FORMAT = "unsupported_format"
    SIGNATURE_MISMATCH = "signature_mismatch"
    FORMAT_PROFILE_MISMATCH = "format_profile_mismatch"
    MACRO_CONTENT = "macro_content"
    ENCRYPTED_ARCHIVE = "encrypted_archive"
    ARCHIVE_TOO_LARGE = "archive_too_large"
    ARCHIVE_INVALID = "archive_invalid"
    INVALID_ENCODING = "invalid_encoding"
    BINARY_CONTENT = "binary_content"
    MALFORMED_CSV = "malformed_csv"
    SHEET_NOT_FOUND = "sheet_not_found"
    TOO_MANY_ROWS = "too_many_rows"
    TOO_MANY_COLUMNS = "too_many_columns"
    CELL_TOO_LARGE = "cell_too_large"
    MISSING_HEADER = "missing_header"
    MISSING_COLUMNS = "missing_columns"
    DUPLICATE_COLUMNS = "duplicate_columns"
    MALFORMED_XML = "malformed_xml"
    XML_FORBIDDEN_CONSTRUCT = "xml_forbidden_construct"
    TOO_MANY_ELEMENTS = "too_many_elements"
    UNSUPPORTED_REPORT = "unsupported_report"
    MISSING_SECTIONS = "missing_sections"


_FILE_MESSAGES: dict[FileErrorCode, str] = {
    FileErrorCode.EMPTY_FILE: "The file is empty.",
    FileErrorCode.FILE_TOO_LARGE: "The file exceeds the maximum allowed size.",
    FileErrorCode.UNSUPPORTED_EXTENSION: "Only .csv and .xlsx files are supported.",
    FileErrorCode.UNSUPPORTED_FORMAT: "The file format is not supported.",
    FileErrorCode.SIGNATURE_MISMATCH: "The file content does not match its extension.",
    FileErrorCode.FORMAT_PROFILE_MISMATCH: "The file format does not match the import profile.",
    FileErrorCode.MACRO_CONTENT: "Files with macros or embedded code are not accepted.",
    FileErrorCode.ENCRYPTED_ARCHIVE: "Encrypted or password-protected files are not accepted.",
    FileErrorCode.ARCHIVE_TOO_LARGE: "The workbook expands beyond the allowed size.",
    FileErrorCode.ARCHIVE_INVALID: "The workbook is damaged or not a valid XLSX file.",
    FileErrorCode.INVALID_ENCODING: "The file is not valid text in the profile's encoding.",
    FileErrorCode.BINARY_CONTENT: "The file contains binary content.",
    FileErrorCode.MALFORMED_CSV: "The CSV file is malformed.",
    FileErrorCode.SHEET_NOT_FOUND: "The worksheet named by the profile was not found.",
    FileErrorCode.TOO_MANY_ROWS: "The file has more rows than allowed.",
    FileErrorCode.TOO_MANY_COLUMNS: "The file has more columns than allowed.",
    FileErrorCode.CELL_TOO_LARGE: "A cell exceeds the maximum allowed length.",
    FileErrorCode.MISSING_HEADER: "The header row was not found.",
    FileErrorCode.MISSING_COLUMNS: "Columns required by the import profile are missing.",
    FileErrorCode.DUPLICATE_COLUMNS: "A column mapped by the import profile appears twice.",
    FileErrorCode.MALFORMED_XML: "The XML document is malformed.",
    FileErrorCode.XML_FORBIDDEN_CONSTRUCT: (
        "The XML document uses DTDs, entities or external references, which are not accepted."
    ),
    FileErrorCode.TOO_MANY_ELEMENTS: "The XML document has more elements than allowed.",
    FileErrorCode.UNSUPPORTED_REPORT: "The XML document is not an IBKR Activity Flex report.",
    FileErrorCode.MISSING_SECTIONS: "Sections required by the import profile are missing.",
}


def file_error_message(code: FileErrorCode, detail: str | None = None) -> str:
    """User-facing text; ``detail`` (column or section names) is appended when known."""
    message = _FILE_MESSAGES[code]
    return f"{message.removesuffix('.')}: {detail}." if detail else message


class ImportFileError(ValueError):
    """The file cannot be imported at all.

    ``detail`` is safe to show (names of columns or sections only) and is part of ``message``.
    """

    def __init__(
        self, code: FileErrorCode, detail: str | None = None, *, message: str | None = None
    ) -> None:
        super().__init__(code.value)
        self.code = code
        self.message = message or file_error_message(code, detail)
        self.detail = detail


class RowErrorCode(StrEnum):
    MISSING_VALUE = "missing_value"
    INVALID_DATE = "invalid_date"
    AMBIGUOUS_DATE = "ambiguous_date"
    DATE_OUT_OF_RANGE = "date_out_of_range"
    INVALID_DECIMAL = "invalid_decimal"
    TOO_MANY_DECIMAL_PLACES = "too_many_decimal_places"
    DECIMAL_OUT_OF_RANGE = "decimal_out_of_range"
    ZERO_AMOUNT = "zero_amount"
    AMBIGUOUS_DEBIT_CREDIT = "ambiguous_debit_credit"
    NEGATIVE_SPLIT_AMOUNT = "negative_split_amount"
    INVALID_CURRENCY = "invalid_currency"
    UNSUPPORTED_CURRENCY = "unsupported_currency"
    UNEXPECTED_CELL_TYPE = "unexpected_cell_type"
    FORMULA_WITHOUT_CACHED_VALUE = "formula_without_cached_value"
    EXTRA_CELLS = "extra_cells"
    VALUE_TOO_LONG = "value_too_long"
    CONTROL_CHARACTERS = "control_characters"
    UNSUPPORTED_TYPE = "unsupported_type"
    INVALID_VALUE = "invalid_value"
    SIGN_MISMATCH = "sign_mismatch"
    CONFLICTING_DUPLICATE = "conflicting_duplicate"


ROW_ERROR_MESSAGES: dict[RowErrorCode, str] = {
    RowErrorCode.MISSING_VALUE: "A required value is missing.",
    RowErrorCode.INVALID_DATE: "The date does not match the profile's date format.",
    RowErrorCode.AMBIGUOUS_DATE: "The date matches more than one profile format differently.",
    RowErrorCode.DATE_OUT_OF_RANGE: "The date is outside the supported range.",
    RowErrorCode.INVALID_DECIMAL: "The number does not match the profile's number format.",
    RowErrorCode.TOO_MANY_DECIMAL_PLACES: "The amount has more decimal places than supported.",
    RowErrorCode.DECIMAL_OUT_OF_RANGE: "The amount is outside the supported range.",
    RowErrorCode.ZERO_AMOUNT: "The amount is zero.",
    RowErrorCode.AMBIGUOUS_DEBIT_CREDIT: "Both the debit and the credit column have a value.",
    RowErrorCode.NEGATIVE_SPLIT_AMOUNT: "Debit/credit columns must not contain negative values.",
    RowErrorCode.INVALID_CURRENCY: "The currency is not a three-letter ISO code.",
    RowErrorCode.UNSUPPORTED_CURRENCY: "The currency is not supported.",
    RowErrorCode.UNEXPECTED_CELL_TYPE: "The cell has an unexpected type for this column.",
    RowErrorCode.FORMULA_WITHOUT_CACHED_VALUE: "A formula cell has no saved (cached) value.",
    RowErrorCode.EXTRA_CELLS: "The row has more values than the header has columns.",
    RowErrorCode.VALUE_TOO_LONG: "The value is longer than allowed.",
    RowErrorCode.CONTROL_CHARACTERS: "The value contains control characters.",
    RowErrorCode.UNSUPPORTED_TYPE: "The record type is not supported by this importer.",
    RowErrorCode.INVALID_VALUE: "The value is not one of the accepted values.",
    RowErrorCode.SIGN_MISMATCH: "The signs of quantity/amount do not match the record type.",
    RowErrorCode.CONFLICTING_DUPLICATE: (
        "The record repeats the ID of an earlier record with different content."
    ),
}


class CellError(ValueError):
    """Raised by cell parsers; the mapper turns it into a row error with row/column context."""

    def __init__(self, code: RowErrorCode) -> None:
        super().__init__(code.value)
        self.code = code
