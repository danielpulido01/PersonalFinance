"""CSV and XLSX adapters on synthetic statements: same typed events, row-specific errors."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from typing import Any

import openpyxl
import pytest

from app.ingestion.adapters import CsvAdapter, IbkrFlexXmlAdapter, XlsxAdapter, adapter_for
from app.ingestion.contracts import ImportAdapter, ImportResult
from app.ingestion.errors import FileErrorCode, ImportFileError, RowErrorCode
from app.ingestion.examples import CRC_CHECKING, USD_CARD, example_ref
from app.ingestion.file_validation import DEFAULT_MAX_FILE_BYTES
from app.ingestion.fingerprint import row_fingerprint
from app.ingestion.profiles import ImportProfileConfig, ImportProfileRef, ProfileFormat
from tests.support import ingestion_fixtures as fx

CRC_CSV = example_ref("Synthetic CRC checking (CSV)")
CRC_XLSX = example_ref("Synthetic CRC checking (XLSX)")
CARD = example_ref("Synthetic USD credit card (CSV)")


def _ref(config: ImportProfileConfig, **updates: Any) -> ImportProfileRef:
    data = config.model_dump(mode="json")
    data.update(updates)
    return ImportProfileRef(
        name="Synthetic test", version=1, configuration=ImportProfileConfig.model_validate(data)
    )


def _csv(text: str, ref: ImportProfileRef) -> ImportResult:
    return CsvAdapter().parse(io.BytesIO(text.encode("utf-8")), ref)


def _xlsx(rows: list[list[Any]], ref: ImportProfileRef, title: str = "Movimientos") -> ImportResult:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = title
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return XlsxAdapter().parse(io.BytesIO(out.getvalue()), ref)


def _codes(result: ImportResult) -> list[tuple[int, str, str | None]]:
    return [(e.row_number, e.code.value, e.column) for e in result.row_errors]


def test_adapters_satisfy_protocol() -> None:
    adapters: list[ImportAdapter] = [CsvAdapter(), XlsxAdapter()]
    assert [a.name for a in adapters] == ["csv", "xlsx"]
    assert isinstance(adapter_for("csv"), CsvAdapter)
    assert isinstance(adapter_for("xlsx"), XlsxAdapter)


def test_committed_csv_fixtures_match_generator() -> None:
    assert fx.CRC_CHECKING_CSV.read_bytes() == fx.crc_checking_csv()
    assert fx.USD_CARD_CSV.read_bytes() == fx.usd_card_csv()
    for path in (fx.CRC_CHECKING_CSV, fx.USD_CARD_CSV):
        assert "SYN" in path.read_text(encoding="utf-8-sig").upper()


def test_crc_checking_csv() -> None:
    result = CsvAdapter().parse(io.BytesIO(fx.CRC_CHECKING_CSV.read_bytes()), CRC_CSV)
    assert result.is_clean
    meta = result.statement_metadata
    assert (meta.period_start, meta.period_end) == fx.CRC_PERIOD
    assert meta.opening_balance == fx.CRC_OPENING
    assert meta.closing_balance == fx.crc_closing()
    assert meta.currency == "CRC"
    events = result.typed_events
    assert len(events) == len(fx.CRC_ROWS) == result.manifest.row_count == 7
    first = events[0]
    assert first.row_number == 8  # 6 preamble rows + header
    assert first.booked_date == date(2026, 3, 2)
    assert first.amount == Decimal("-25430.50")
    assert first.description == "SUPERMERCADO SINTETICO"
    assert first.original_description == "  SUPERMERCADO SINTETICO  "
    assert first.reference == "SYN0001"
    assert events[1].amount == Decimal("950000.00")  # credit = inflow
    # Legitimate repeated identical rows are both kept.
    assert events[2].model_dump(exclude={"row_number"}) == events[3].model_dump(
        exclude={"row_number"}
    )
    # Opening + movements == closing (statement is internally consistent).
    assert fx.CRC_OPENING + sum(e.amount for e in events) == meta.closing_balance
    kinds = [s.kind for s in result.balance_snapshots]
    assert kinds == ["opening"] + ["running"] * 7 + ["closing"]
    assert result.balance_snapshots[0].as_of == fx.CRC_PERIOD[0]
    assert result.balance_snapshots[-1].as_of == fx.CRC_PERIOD[1]
    assert result.balance_snapshots[-2].amount == meta.closing_balance
    manifest = result.manifest
    assert manifest.adapter == "csv"
    assert manifest.source_scope == "csv:Synthetic CRC checking (CSV)@v1"
    assert (manifest.reported_period_start, manifest.reported_period_end) == fx.CRC_PERIOD
    assert manifest.error_row_count == 0


def test_csv_and_xlsx_produce_the_same_typed_events() -> None:
    csv_result = CsvAdapter().parse(io.BytesIO(fx.crc_checking_csv()), CRC_CSV)
    xlsx_result = XlsxAdapter().parse(io.BytesIO(fx.crc_checking_xlsx()), CRC_XLSX)
    assert csv_result.is_clean and xlsx_result.is_clean
    assert xlsx_result.typed_events == csv_result.typed_events
    assert xlsx_result.balance_snapshots == csv_result.balance_snapshots
    # Equal by exact decimal value (a spreadsheet number has no trailing-zero scale).
    assert xlsx_result.statement_metadata.model_copy(update={"sheet_name": None}) == (
        csv_result.statement_metadata
    )
    assert xlsx_result.statement_metadata.sheet_name == "Movimientos"
    assert xlsx_result.manifest.row_count == csv_result.manifest.row_count
    assert xlsx_result.manifest.adapter == "xlsx"
    account = "00000000-0000-4000-8000-0000000000aa"
    fps = [
        [
            row_fingerprint(
                account_id=account,
                booked_date=e.booked_date,
                amount=e.amount,
                currency=e.currency,
                description=e.description,
                reference=e.reference,
            )
            for e in result.typed_events
        ]
        for result in (csv_result, xlsx_result)
    ]
    assert fps[0] == fps[1]
    assert fps[0][2] == fps[0][3]  # identical rows share a fingerprint; occurrence differs


def test_usd_card_csv_signed_amount_positive_is_outflow() -> None:
    result = CsvAdapter().parse(io.BytesIO(fx.USD_CARD_CSV.read_bytes()), CARD)
    assert result.is_clean
    amounts = [e.amount for e in result.typed_events]
    assert amounts == [
        Decimal("-84.17"),
        Decimal("-15.99"),
        Decimal("-1245.60"),
        Decimal("500.00"),
        Decimal("20.00"),
    ]
    first = result.typed_events[0]
    assert first.row_number == 2
    assert first.booked_date == date(2026, 4, 2)
    assert first.value_date == date(2026, 4, 1)
    assert first.external_id == "TXN-SYN-0001"
    assert result.statement_metadata.currency == "USD"
    assert result.statement_metadata.opening_balance is None  # unknown stays unknown
    assert result.balance_snapshots == ()


def test_card_csv_as_xlsx_matches() -> None:
    rows: list[list[Any]] = [list(fx.USD_CARD_HEADER)] + [list(r) for r in fx.USD_CARD_ROWS]
    xlsx = _xlsx(rows, _ref(USD_CARD, format="xlsx"), title="Sheet")
    csv_result = CsvAdapter().parse(io.BytesIO(fx.usd_card_csv()), CARD)
    assert xlsx.typed_events == csv_result.typed_events


CARD_HEADER = ",".join(fx.USD_CARD_HEADER)


def test_invalid_rows_get_row_specific_errors_and_valid_rows_survive() -> None:
    text = "\n".join(
        [
            CARD_HEADER,
            "04/01/2026,04/02/2026,OK ROW,10.00,USD,T1",
            "04/01/2026,2026-04-02,BAD DATE,10.00,USD,T2",
            '04/01/2026,04/02/2026,BAD AMOUNT,"10,00",USD,T3',
            "04/01/2026,04/02/2026,,10.00,USD,T4",
            "04/01/2026,04/02/2026,BAD CURRENCY,10.00,usd,T5",
            "04/01/2026,04/02/2026,EUR ROW,10.00,EUR,T6",
            "04/01/2026,04/02/2026,ZERO,0.00,USD,T7",
            "04/01/2026,04/02/2026,TOO PRECISE,1.123456789,USD,T8",
            "",
            "04/01/2026,04/02/2026,EXTRA,10.00,USD,T9,surprise",
            "04/01/2026,04/02/2026,SHORT ROW",
            "13/01/2026,04/31/2026,TWO ERRORS,abc,USD,T11",
            '04/03/2026,04/03/2026,OK AGAIN,"1,000.00",USD,T12',
        ]
    )
    result = _csv(text, CARD)
    assert [e.description for e in result.typed_events] == ["OK ROW", "OK AGAIN"]
    assert [e.row_number for e in result.typed_events] == [2, 14]
    assert _codes(result) == [
        (3, "invalid_date", "Posted Date"),
        (4, "invalid_decimal", "Amount"),
        (5, "missing_value", "Description"),
        (6, "invalid_currency", "Currency"),
        (7, "unsupported_currency", "Currency"),
        (8, "zero_amount", "Amount"),
        (9, "too_many_decimal_places", "Amount"),
        (11, "extra_cells", None),
        (12, "missing_value", "Currency"),
        (12, "missing_value", "Amount"),
        (13, "invalid_date", "Posted Date"),
        (13, "invalid_date", "Transaction Date"),
        (13, "invalid_decimal", "Amount"),
    ]
    assert result.manifest.row_count == 12  # the blank line is not a data row
    assert result.manifest.event_count == 2
    assert result.manifest.error_row_count == 10
    assert all(e.message and "BAD" not in e.message for e in result.row_errors)


def test_ambiguous_date_profile_flags_rows() -> None:
    ref = _ref(USD_CARD, date_formats=["%m/%d/%Y", "%d/%m/%Y"])
    text = "\n".join(
        [
            CARD_HEADER,
            "04/13/2026,04/13/2026,UNAMBIGUOUS,1.00,USD,T1",
            "04/05/2026,04/13/2026,AMBIGUOUS,1.00,USD,T2",
        ]
    )
    result = _csv(text, ref)
    assert [e.description for e in result.typed_events] == ["UNAMBIGUOUS"]
    assert _codes(result) == [(3, "ambiguous_date", "Transaction Date")]


SPLIT_HEADER = "Fecha;Referencia;Descripción;Débito;Crédito;Saldo"
PREAMBLE = "\n".join(["x;", "y;", "z;", "w;", "v;", "u;"])


def test_debit_credit_rules() -> None:
    text = "\n".join(
        [
            PREAMBLE,
            SPLIT_HEADER,
            "01/03/2026;R1;DEBIT ONLY;100,00;;",
            "01/03/2026;R2;CREDIT ONLY;;50,00;",
            "01/03/2026;R3;ZERO IN OTHER;0,00;7,50;",
            "01/03/2026;R4;BOTH;1,00;2,00;",
            "01/03/2026;R5;NEITHER;;;",
            "01/03/2026;R6;NEGATIVE;-1,00;;",
            "01/03/2026;R7;BOTH ZERO;0,00;0,00;",
            "01/03/2026;R8;BAD BALANCE;1,00;;1.2.3",
        ]
    )
    result = _csv(text, _ref(CRC_CHECKING, statement_labels=None))
    assert [(e.description, e.amount) for e in result.typed_events] == [
        ("DEBIT ONLY", Decimal("-100.00")),
        ("CREDIT ONLY", Decimal("50.00")),
        ("ZERO IN OTHER", Decimal("7.50")),
    ]
    assert _codes(result) == [
        (11, "ambiguous_debit_credit", None),
        (12, "missing_value", "Débito|Crédito"),
        (13, "negative_split_amount", "Débito"),
        (14, "zero_amount", "Crédito"),
        (15, "invalid_decimal", "Saldo"),
    ]


def test_parentheses_and_sign_rule_inflow() -> None:
    ref = _ref(
        USD_CARD,
        sign_rule="positive_is_inflow",
        number_format={
            "decimal_separator": ".",
            "thousands_separator": ",",
            "parentheses_negative": True,
        },
    )
    text = "\n".join([CARD_HEADER, '04/01/2026,04/01/2026,REFUND,"(1,000.00)",USD,T1'])
    assert _csv(text, ref).typed_events[0].amount == Decimal("-1000.00")


def test_statement_preamble_errors_are_row_specific() -> None:
    text = "\n".join(
        [
            "Banco Sintético;",
            "Cuenta;SYNTH",
            "Fecha inicial;2026-03-01",
            "Fecha final;31/03/2026",
            "Saldo inicial;1,250,000.00",
            "Saldo final;10,00",
            SPLIT_HEADER,
            "02/03/2026;R1;ROW;1,00;;",
        ]
    )
    result = _csv(text, CRC_CSV)
    assert _codes(result) == [
        (3, "invalid_date", "statement.period_start"),
        (5, "invalid_decimal", "statement.opening_balance"),
    ]
    meta = result.statement_metadata
    assert meta.period_start is None and meta.opening_balance is None  # unknown, not zero
    assert meta.period_end == date(2026, 3, 31)
    assert meta.closing_balance == Decimal("10.00")
    assert [s.kind for s in result.balance_snapshots] == ["closing"]


def test_footer_rows_skipped() -> None:
    ref = _ref(USD_CARD, footer_skip_rows=1)
    text = "\n".join([CARD_HEADER, "04/01/2026,04/01/2026,A,1.00,USD,T1", "Total,,,1.00,,", ""])
    result = _csv(text, ref)
    assert result.is_clean and len(result.typed_events) == 1


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("Date,Description\n01/01/2026,x\n", FileErrorCode.MISSING_COLUMNS),
        (CARD_HEADER + ",Amount\n", FileErrorCode.DUPLICATE_COLUMNS),
        ("\n\n", FileErrorCode.MISSING_HEADER),
        ('a,"unterminated\n', FileErrorCode.MALFORMED_CSV),
    ],
)
def test_structural_csv_errors(text: str, code: FileErrorCode) -> None:
    with pytest.raises(ImportFileError) as info:
        _csv(text, CARD)
    assert info.value.code == code


def test_missing_columns_detail_names_only_profile_headers() -> None:
    with pytest.raises(ImportFileError) as info:
        _csv("Posted Date,Description\n", CARD)
    assert info.value.detail == "Amount, Currency, Transaction Date, Transaction ID"


def test_csv_encodings_and_crlf() -> None:
    latin = _ref(USD_CARD, encoding="latin-1")
    text = CARD_HEADER + "\r\n04/01/2026,04/01/2026,CAFÉ,1.00,USD,T1\r\n"
    result = CsvAdapter().parse(io.BytesIO(text.encode("latin-1")), latin)
    assert result.typed_events[0].description == "CAFÉ"
    with pytest.raises(ImportFileError) as info:
        CsvAdapter().parse(io.BytesIO(text.encode("latin-1")), CARD)  # utf-8 profile
    assert info.value.code == FileErrorCode.INVALID_ENCODING


def test_profile_format_must_match_adapter() -> None:
    with pytest.raises(ImportFileError) as info:
        CsvAdapter().parse(io.BytesIO(b"a"), CRC_XLSX)
    assert info.value.code == FileErrorCode.FORMAT_PROFILE_MISMATCH
    with pytest.raises(ImportFileError) as info:
        XlsxAdapter().parse(io.BytesIO(b"a"), CRC_CSV)
    assert info.value.code == FileErrorCode.FORMAT_PROFILE_MISMATCH


def test_xlsx_cell_types_are_checked() -> None:
    ref = _ref(USD_CARD, format="xlsx")
    rows: list[list[Any]] = [
        list(fx.USD_CARD_HEADER),
        [date(2026, 4, 1), date(2026, 4, 2), "NATIVE", 12.5, "USD", 1001],
        ["04/01/2026", 46000, "SERIAL DATE", "1.00", "USD", "T2"],
        ["04/01/2026", "04/01/2026", "DATE AMOUNT", date(2026, 1, 1), "USD", "T3"],
        ["04/01/2026", "04/01/2026", "BOOL", True, "USD", "T4"],
    ]
    result = _xlsx(rows, ref, title="Sheet")
    assert len(result.typed_events) == 1
    native = result.typed_events[0]
    assert native.amount == Decimal("-12.5")
    assert native.external_id == "1001"
    assert _codes(result) == [
        (3, "unexpected_cell_type", "Posted Date"),
        (4, "unexpected_cell_type", "Amount"),
        (5, "invalid_decimal", "Amount"),
    ]


def test_xlsx_sheet_selection() -> None:
    rows: list[list[Any]] = [list(fx.USD_CARD_HEADER)]
    with pytest.raises(ImportFileError) as info:
        _xlsx(rows, _ref(USD_CARD, format="xlsx", sheet_name="Missing"), title="Sheet")
    assert info.value.code == FileErrorCode.SHEET_NOT_FOUND
    assert _xlsx(rows, _ref(USD_CARD, format="xlsx"), title="Anything").typed_events == ()


def test_xlsx_formula_without_cached_value_is_a_row_error() -> None:
    rows: list[list[Any]] = [
        list(fx.USD_CARD_HEADER),
        ["04/01/2026", "04/01/2026", "FORMULA", "=2+3", "USD", "T1"],
        ["04/01/2026", "04/01/2026", "VALUE", 5, "USD", "T2"],
    ]
    result = _xlsx(rows, _ref(USD_CARD, format="xlsx"), title="Sheet")
    assert [e.description for e in result.typed_events] == ["VALUE"]
    assert _codes(result) == [(2, RowErrorCode.FORMULA_WITHOUT_CACHED_VALUE.value, "Amount")]


def test_xlsx_formula_with_cached_value_uses_the_cached_value() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(list(fx.USD_CARD_HEADER))
    ws.append(["04/01/2026", "04/01/2026", "FORMULA", "=2+3", "USD", "T1"])
    out = io.BytesIO()
    wb.save(out)
    sheet = "xl/worksheets/sheet1.xml"
    import zipfile

    xml = zipfile.ZipFile(io.BytesIO(out.getvalue())).read(sheet)
    assert b"<f>2+3</f><v />" in xml
    patched = fx.rewrite_zip(out.getvalue(), {sheet: xml.replace(b"<v />", b"<v>5</v>")})
    result = XlsxAdapter().parse(io.BytesIO(patched), _ref(USD_CARD, format="xlsx"))
    assert result.is_clean
    assert result.typed_events[0].amount == Decimal("-5")


@pytest.mark.parametrize("fmt", ["csv", "xlsx", "ibkr_flex_xml"])
def test_adapter_for_uses_the_given_size_limit(fmt: ProfileFormat) -> None:
    adapter = adapter_for(fmt, max_bytes=DEFAULT_MAX_FILE_BYTES + 1)
    assert isinstance(adapter, CsvAdapter | XlsxAdapter | IbkrFlexXmlAdapter)
    assert adapter.max_bytes == DEFAULT_MAX_FILE_BYTES + 1
