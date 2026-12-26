"""IBKR Activity Flex XML adapter (WI-13). All fixtures are synthetic."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.ingestion.adapters import CsvAdapter, IbkrFlexXmlAdapter, adapter_for, ibkr_xml
from app.ingestion.adapters.ibkr_xml import account_alias
from app.ingestion.contracts import (
    BrokerCashEvent,
    BrokerTradeEvent,
    CorporateActionEvent,
    ImportAdapter,
    ImportResult,
)
from app.ingestion.errors import FileErrorCode, ImportFileError
from app.ingestion.examples import USD_CARD, example_ref, ibkr_flex_ref
from app.ingestion.profiles import IbkrFlexProfileConfig, ImportProfileRef
from tests.support import ibkr_fixtures as fx

ALIAS = account_alias(fx.ACCOUNT_ID)


def _parse(data: bytes, ref: ImportProfileRef | None = None, **kw: object) -> ImportResult:
    adapter = IbkrFlexXmlAdapter(**kw)  # type: ignore[arg-type]
    return adapter.parse(io.BytesIO(data), ref or ibkr_flex_ref())


def _reject(data: bytes, code: FileErrorCode, **kw: object) -> ImportFileError:
    with pytest.raises(ImportFileError) as info:
        _parse(data, **kw)
    assert info.value.code == code
    return info.value


def _trades(result: ImportResult) -> list[BrokerTradeEvent]:
    return [e for e in result.typed_events if isinstance(e, BrokerTradeEvent)]


def _cash(result: ImportResult) -> list[BrokerCashEvent]:
    return [e for e in result.typed_events if isinstance(e, BrokerCashEvent)]


def _codes(result: ImportResult) -> list[tuple[int, str, str | None]]:
    return [(e.row_number, e.code.value, e.column) for e in result.row_errors]


def _one_statement(**kw: object) -> bytes:
    return fx.render([(fx._stmt(), fx.sections(**kw))])  # type: ignore[arg-type]


def test_adapter_satisfies_protocol_and_is_registered() -> None:
    adapter: ImportAdapter = IbkrFlexXmlAdapter()
    assert adapter.name == "ibkr_flex_xml"
    assert isinstance(adapter_for("ibkr_flex_xml"), IbkrFlexXmlAdapter)


def test_committed_fixtures_match_generator() -> None:
    for name, build in fx.FIXTURES.items():
        assert (fx.FIXTURE_DIR / name).read_bytes() == build(), name


def _fixture(name: str) -> bytes:
    return (fx.FIXTURE_DIR / name).read_bytes()


def test_success_trades() -> None:
    result = _parse(_fixture("synthetic_flex_success.xml"))
    assert result.is_clean
    assert result.issues == ()
    trades = _trades(result)
    # The ORDER-level aggregate row is not an execution.
    assert [t.external_id for t in trades] == ["5000001", "5000002", "5000003"]
    buy, sell, etf = trades
    assert (
        buy.side == "buy" and buy.quantity == Decimal("10") and buy.proceeds == Decimal("-1002.5")
    )
    assert buy.price == Decimal("100.25") and buy.commission == Decimal("-1")
    assert buy.commission_currency == "USD" and buy.currency == "USD"
    assert buy.trade_date == date(2026, 4, 6) and buy.settle_date == date(2026, 4, 8)
    assert buy.execution_id == "0000e5000001.01"
    assert buy.instrument_key == "IBKR_CONID:900001" and buy.account_alias == ALIAS
    assert sell.side == "sell" and sell.quantity == Decimal("-4") and sell.proceeds == Decimal(440)
    assert etf.price == Decimal("50.123456") and etf.proceeds == Decimal("-250.61728")
    assert all(isinstance(t.quantity, Decimal) for t in trades)


def test_success_cash_positions_balances_identifiers() -> None:
    result = _parse(_fixture("synthetic_flex_success.xml"))
    cash = _cash(result)
    assert [(c.kind, c.amount) for c in cash] == [
        ("deposit", Decimal("5000")),
        ("withdrawal", Decimal("-200")),
        ("dividend", Decimal("4.00")),  # the SUMMARY repeat is an aggregate, not an event
        ("withholding_tax", Decimal("-0.60")),
        ("interest_received", Decimal("1.23")),
        ("fee", Decimal("-10")),
    ]
    dividend = cash[2]
    assert dividend.instrument_key == "IBKR_CONID:900001" and dividend.external_id == "7000003"
    assert dividend.booked_date == date(2026, 4, 15)

    positions = result.position_snapshots
    assert [(p.instrument_key, p.quantity) for p in positions] == [
        ("IBKR_CONID:900001", Decimal(6)),
        ("IBKR_CONID:900002", Decimal(5)),
    ]
    assert positions[0].reported_price == Decimal("112.5")
    assert positions[0].reported_market_value == Decimal(675)
    assert positions[0].reported_cost_basis == Decimal("601.5")
    assert positions[1].reported_cost_basis is None  # unknown basis is never zero
    assert positions[0].as_of == date(2026, 4, 30)

    balances = [(b.kind, b.as_of, b.amount, b.currency) for b in result.balance_snapshots]
    assert balances == [
        ("opening", date(2026, 4, 1), fx.OPENING_CASH, "USD"),
        ("closing", date(2026, 4, 30), fx.CLOSING_CASH, "USD"),
    ]  # BASE_SUMMARY is skipped

    syna = result.instruments[0]
    assert syna.key == "IBKR_CONID:900001" and syna.symbol == "SYNA"
    assert {(i.namespace, i.identifier) for i in syna.identifiers} == {
        ("IBKR_CONID", "900001"),
        ("ISIN", "US00SYNA0001"),
        ("ticker_exchange", "SYNA:NASDAQ"),
    }
    assert [i.key for i in result.instruments] == ["IBKR_CONID:900001", "IBKR_CONID:900002"]

    assert [(a.alias, a.base_currency, a.account_type) for a in result.accounts] == [
        (ALIAS, "USD", "Individual")
    ]
    meta = result.statement_metadata
    assert (meta.period_start, meta.period_end, meta.currency) == (
        date(2026, 4, 1),
        date(2026, 4, 30),
        "USD",
    )
    manifest = result.manifest
    assert manifest.adapter == "ibkr_flex_xml" and manifest.event_count == 9
    assert manifest.source_scope == "ibkr_flex_xml:IBKR Activity Flex (XML)@v1"
    assert manifest.row_count == 17 and manifest.error_row_count == 0


def test_raw_account_number_never_leaves_the_adapter() -> None:
    result = _parse(_fixture("synthetic_flex_success.xml"))
    dumped = result.model_dump_json()
    assert fx.ACCOUNT_ID not in dumped
    assert "Synthetic Owner" not in dumped  # owner name is never read
    fee = _cash(result)[-1]
    assert fee.description == f"{ALIAS} SYNTHETIC MONTHLY FEE"
    assert ALIAS.startswith("ibkr-") and len(ALIAS) == 21


def test_alias_is_keyed() -> None:
    other = _parse(_fixture("synthetic_flex_success.xml"), alias_key=b"workspace-secret")
    assert other.accounts[0].alias == account_alias(fx.ACCOUNT_ID, b"workspace-secret") != ALIAS


def test_repeated_parse_is_deterministic() -> None:
    data = _fixture("synthetic_flex_corporate_action.xml")
    first, second = _parse(data), _parse(data)
    assert first == second
    assert first.model_dump_json() == second.model_dump_json()
    assert first.manifest.file_sha256 == second.manifest.file_sha256
    # Stable IDs scope repeat imports (WI-05/15 make them no-ops once persisted).
    assert [t.external_id for t in _trades(first)] == ["5000001", "5000002", "5000003"]


def test_duplicated_executions_are_dropped_and_reported() -> None:
    result = _parse(_fixture("synthetic_flex_duplicated_executions.xml"))
    success = _parse(_fixture("synthetic_flex_success.xml"))
    assert [t.external_id for t in _trades(result)] == ["5000001", "5000002", "5000003"]
    assert [e.model_dump(exclude={"row_number"}) for e in _trades(result)] == [
        e.model_dump(exclude={"row_number"}) for e in _trades(success)
    ]
    dupes = [i for i in result.issues if i.code == "duplicate_execution"]
    assert [i.row_numbers for i in dupes] == [(3, 7), (5, 8)]
    assert result.is_clean


def test_conflicting_execution_id_is_a_row_error() -> None:
    changed = fx.trade(
        "5000001", "SYNA", "BUY", "11", "100.25", "-1102.75", "-1", "20260406", "20260408"
    )
    result = _parse(_one_statement(trades=[*fx.TRADES, changed]))
    assert _codes(result) == [(7, "conflicting_duplicate", "tradeID")]
    assert result.row_errors[0].section == "Trades"
    assert len(_trades(result)) == 3


def test_same_trade_id_in_another_account_is_not_a_duplicate() -> None:
    data = fx.render(
        [
            (fx._stmt(), fx.sections()),
            (
                fx._stmt(fx.SECOND_ACCOUNT_ID),
                fx.sections(
                    account=fx.SECOND_ACCOUNT_ID,
                    trades=[
                        fx.trade(
                            *("5000001", "SYNA", "BUY", "10", "100.25", "-1002.5", "-1"),
                            "20260406",
                            "20260408",
                            account=fx.SECOND_ACCOUNT_ID,
                        )
                    ],
                    cash_rows=[],
                    positions=[],
                    report=("CashReport", []),
                ),
            ),
        ]
    )
    result = _parse(data)
    assert result.is_clean
    aliases = [t.account_alias for t in _trades(result)]
    assert aliases.count(account_alias(fx.SECOND_ACCOUNT_ID)) == 1
    assert len({a.alias for a in result.accounts}) == 2
    assert not [i for i in result.issues if i.code == "duplicate_execution"]
    assert fx.SECOND_ACCOUNT_ID not in result.model_dump_json()


def test_deposit_dividend_overlap_is_detected() -> None:
    result = _parse(_fixture("synthetic_flex_deposit_dividend_overlap.xml"))
    dividends = [c for c in _cash(result) if c.kind == "dividend"]
    assert len(dividends) == 1  # the repeated transaction ID was dropped
    codes = {i.code: i for i in result.issues}
    assert codes["duplicate_cash_transaction"].row_numbers == (9, 14)
    overlap = codes["cross_section_overlap"]
    assert overlap.section == "CashReport"
    assert "depositWithdrawals" in overlap.message
    # Both deposits stay visible for review (different IDs): nothing collapsed silently.
    assert [c.external_id for c in _cash(result) if c.kind == "deposit"] == ["7000001", "7000099"]


def test_section_total_mismatch() -> None:
    result = _parse(_one_statement(report=fx.cash_report(deposits="4900")))
    assert [i.code for i in result.issues] == ["section_total_mismatch"]


def test_identical_cash_rows_without_id_are_kept_and_flagged() -> None:
    row = fx.cash(None, "Other Fees", "-1.5", "20260410", "SYNTHETIC DATA FEE")
    result = _parse(_one_statement(cash_rows=[row, row], report=("CashReport", [])))
    assert [c.amount for c in _cash(result)] == [Decimal("-1.5"), Decimal("-1.5")]
    assert [(i.code, i.row_numbers) for i in result.issues] == [("duplicate_candidate", (7, 8))]


def test_missing_sections_rejected_with_section_names_only() -> None:
    error = _reject(_fixture("synthetic_flex_missing_sections.xml"), FileErrorCode.MISSING_SECTIONS)
    assert error.detail == "OpenPositions, CashReport"


def test_required_sections_are_configurable() -> None:
    lenient = ImportProfileRef(
        name="Trades only",
        version=1,
        configuration=IbkrFlexProfileConfig(required_sections=("Trades", "CashTransactions")),
    )
    result = _parse(_fixture("synthetic_flex_missing_sections.xml"), lenient)
    assert result.position_snapshots == () and result.balance_snapshots == ()
    strict = ImportProfileRef(
        name="Needs corporate actions",
        version=1,
        configuration=IbkrFlexProfileConfig(required_sections=("Trades", "CorporateActions")),
    )
    data = _one_statement(corporate_actions=None)
    with pytest.raises(ImportFileError) as info:
        _parse(data, strict)
    assert info.value.detail == "CorporateActions"


def test_missing_corporate_actions_section_is_a_coverage_issue() -> None:
    result = _parse(_one_statement(corporate_actions=None))
    assert [i.code for i in result.issues] == ["section_not_reported"]


def test_no_statements_rejected() -> None:
    data = b'<FlexQueryResponse type="AF"><FlexStatements count="0" /></FlexQueryResponse>'
    _reject(data, FileErrorCode.MISSING_SECTIONS)


def test_corporate_action_flagged_unsupported() -> None:
    result = _parse(_fixture("synthetic_flex_corporate_action.xml"))
    actions = [e for e in result.typed_events if isinstance(e, CorporateActionEvent)]
    assert len(actions) == 1
    action = actions[0]
    assert action.action_type == "FS" and action.instrument_key == "IBKR_CONID:900001"
    assert action.supported is False and action.blocks_derived_metrics is True
    assert action.report_date == date(2026, 4, 28) and action.external_id == "8000001"
    issue = next(i for i in result.issues if i.code == "unsupported_corporate_action")
    assert issue.row_numbers == (action.row_number,)


@pytest.mark.parametrize(
    "name",
    ["synthetic_flex_malformed.xml"],
)
def test_malformed_xml_rejected(name: str) -> None:
    _reject(_fixture(name), FileErrorCode.MALFORMED_XML)


@pytest.mark.parametrize(
    "data",
    [b"not xml at all", b"\xff\xfe\x00garbage", b"<FlexQueryResponse><a></b></FlexQueryResponse>"],
)
def test_garbage_rejected_as_malformed(data: bytes) -> None:
    _reject(data, FileErrorCode.MALFORMED_XML)


def test_other_xml_documents_are_not_flex_reports() -> None:
    _reject(
        b"<FlexStatementResponse><Status>Warn</Status></FlexStatementResponse>",
        FileErrorCode.UNSUPPORTED_REPORT,
    )


def test_xxe_payload_rejected() -> None:
    _reject(_fixture("synthetic_flex_xxe.xml"), FileErrorCode.XML_FORBIDDEN_CONSTRUCT)


@pytest.mark.parametrize(
    "data",
    [
        # billion laughs (internal entity expansion)
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaaaaaaaa">'
        b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><FlexQueryResponse>&b;</FlexQueryResponse>',
        # external DTD fetch
        b'<?xml version="1.0"?><!DOCTYPE FlexQueryResponse SYSTEM "http://example.invalid/x.dtd">'
        b"<FlexQueryResponse />",
        # a bare DTD without entities is refused too
        b'<?xml version="1.0"?><!DOCTYPE FlexQueryResponse []><FlexQueryResponse />',
    ],
)
def test_dtd_and_entities_forbidden(data: bytes) -> None:
    _reject(data, FileErrorCode.XML_FORBIDDEN_CONSTRUCT)


def test_oversized_document_rejected() -> None:
    data = fx.success()
    _reject(data, FileErrorCode.FILE_TOO_LARGE, max_bytes=len(data) - 1)
    assert _parse(data, max_bytes=len(data)).is_clean
    # Default cap (15 MB): pad with whitespace inside the document.
    padded = data.replace(
        b"</FlexQueryResponse>", b" " * (15 * 1024 * 1024) + b"</FlexQueryResponse>"
    )
    _reject(padded, FileErrorCode.FILE_TOO_LARGE)


def test_element_count_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ibkr_xml, "MAX_ELEMENTS", 10)
    _reject(fx.success(), FileErrorCode.TOO_MANY_ELEMENTS)


def test_empty_file_rejected() -> None:
    _reject(b"", FileErrorCode.EMPTY_FILE)


def test_profile_format_must_match_adapter() -> None:
    with pytest.raises(ImportFileError) as info:
        IbkrFlexXmlAdapter().parse(
            io.BytesIO(fx.success()), example_ref("Synthetic USD credit card (CSV)")
        )
    assert info.value.code == FileErrorCode.FORMAT_PROFILE_MISMATCH
    with pytest.raises(ImportFileError) as info:
        CsvAdapter().parse(io.BytesIO(b"a,b\n1,2\n"), ibkr_flex_ref())
    assert info.value.code == FileErrorCode.FORMAT_PROFILE_MISMATCH
    assert USD_CARD.format == "csv"


def test_invalid_records_get_row_errors_and_valid_records_survive() -> None:
    def bad_trade(trade_id: str, **changes: str) -> tuple[str, dict[str, str]]:
        tag, attrs = fx.trade(
            trade_id, "SYNA", "BUY", "1", "100", "-100", "-1", "20260406", "20260408"
        )
        return tag, {**attrs, **changes}

    trades = [
        fx.TRADES[0],
        bad_trade("6000001", assetCategory="OPT"),
        bad_trade("6000002", quantity="-1"),
        bad_trade("6000003", tradeDate="06/04/2026"),
        bad_trade("6000004", tradePrice="1,000"),
        bad_trade("6000005", currency="EUR"),
        bad_trade("6000006", buySell="BUY (Ca.)"),
        bad_trade("6000007", tradeID=""),
        bad_trade("6000008", proceeds="100"),
        bad_trade("6000009", proceeds="1.123456789"),
    ]
    cash_rows = [
        fx.cash("7100001", "Mystery Type", "1", "20260410", "X"),
        fx.cash("7100002", "Dividends", "0", "20260410", "X"),
        fx.cash("7100003", "Broker Interest Paid", "2", "20260410", "X"),
        fx.cash("7100004", "Dividends", "1", "20261340", "X"),
    ]
    result = _parse(_one_statement(trades=trades, cash_rows=cash_rows, report=("CashReport", [])))
    assert _codes(result) == [
        (4, "unsupported_type", "assetCategory"),
        (5, "sign_mismatch", "quantity"),
        (6, "invalid_date", "tradeDate"),
        (7, "invalid_decimal", "tradePrice"),
        (8, "unsupported_currency", "currency"),
        (9, "unsupported_type", "buySell"),
        (10, "missing_value", "tradeID"),
        (11, "sign_mismatch", "proceeds"),
        (12, "too_many_decimal_places", "proceeds"),
        (13, "unsupported_type", "type"),
        (14, "zero_amount", "amount"),
        (15, "sign_mismatch", "amount"),
        (16, "invalid_date", "dateTime"),
        (16, "invalid_date", "settleDate"),
    ]
    assert [t.external_id for t in _trades(result)] == ["5000001"]
    assert _cash(result) == []
    assert result.manifest.error_row_count == 13
    assert all(e.section in {"Trades", "CashTransactions"} for e in result.row_errors)


def test_conflicting_instrument_identifiers_flagged() -> None:
    tag, attrs = fx.TRADES[2]
    renamed = (tag, {**attrs, "symbol": "SYNX", "tradeID": "5000009"})
    result = _parse(_one_statement(trades=[*fx.TRADES, renamed]))
    assert [i.code for i in result.issues] == ["conflicting_instrument_identifiers"]


def test_flex_profile_config_validation_and_discriminator() -> None:
    with pytest.raises(ValidationError):
        IbkrFlexProfileConfig(required_sections=("Trades", "Trades"))
    with pytest.raises(ValidationError):
        IbkrFlexProfileConfig.model_validate({"format": "ibkr_flex_xml", "unknown": 1})
    ref = ImportProfileRef.model_validate(
        {"name": "x", "version": 2, "configuration": {"format": "ibkr_flex_xml"}}
    )
    assert isinstance(ref.configuration, IbkrFlexProfileConfig)
    assert ref.scope == "ibkr_flex_xml:x@v2"
    tabular = ImportProfileRef.model_validate(
        {"name": "y", "version": 1, "configuration": USD_CARD.model_dump(mode="json")}
    )
    assert tabular.configuration == USD_CARD


def test_result_round_trips_through_json() -> None:
    result = _parse(_fixture("synthetic_flex_corporate_action.xml"))
    assert ImportResult.model_validate_json(result.model_dump_json()) == result
