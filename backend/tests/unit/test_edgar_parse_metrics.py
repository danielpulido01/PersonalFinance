"""SEC JSON parsing and deterministic annual metric selection on synthetic fixtures."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.research.edgar.cik import (
    InvalidCikError,
    companyfacts_url,
    filing_url,
    normalize_cik,
    submissions_url,
)
from app.research.edgar.metrics import FactInput, MetricSeries, ValueStatus, annual_metrics
from app.research.edgar.parse import (
    CompanyFacts,
    SecPayloadError,
    parse_company_tickers,
    parse_companyfacts,
    parse_submissions,
)
from tests.support import sec_fixtures as fx


def _doc(name: str) -> object:
    return json.loads(fx.load(name), parse_float=Decimal)


def _facts(cik: str) -> CompanyFacts:
    return parse_companyfacts(_doc(f"companyfacts_CIK{cik}.json"))


def _inputs(cik: str) -> list[FactInput]:
    return [
        FactInput(
            taxonomy=f.taxonomy,
            tag=f.tag,
            unit=f.unit,
            start=f.start,
            end=f.end,
            value=f.value,
            accession=f.accession,
            form=f.form,
            filed=f.filed,
            fiscal_year=f.fiscal_year,
            fiscal_period=f.fiscal_period,
        )
        for f in _facts(cik).facts
    ]


def _series(cik: str, **kw: object) -> dict[str, MetricSeries]:
    return {s.metric.key: s for s in annual_metrics(_inputs(cik), **kw)}  # type: ignore[arg-type]


def _by_end(series: MetricSeries) -> dict[date, object]:
    return {v.period_end: v for v in series.values}


# --- fixtures and CIK ----------------------------------------------------------------------


def test_committed_fixtures_match_generator() -> None:
    for name in fx.FIXTURES:
        assert fx.load(name) == fx.render(name), name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("320193", "0000320193"),
        ("0000320193", "0000320193"),
        ("CIK320193", "0000320193"),
        (" cik0000990001 ", "0000990001"),
        (990001, "0000990001"),
    ],
)
def test_cik_is_zero_padded(raw: str | int, expected: str) -> None:
    assert normalize_cik(raw) == expected


@pytest.mark.parametrize("raw", ["", "0", "abc", "12345678901", "-1", "1.5", "CIK"])
def test_invalid_cik(raw: str) -> None:
    with pytest.raises(InvalidCikError):
        normalize_cik(raw)


def test_source_urls() -> None:
    assert submissions_url("990001") == "https://data.sec.gov/submissions/CIK0000990001.json"
    assert (
        companyfacts_url("990001")
        == "https://data.sec.gov/api/xbrl/companyfacts/CIK0000990001.json"
    )
    assert (
        filing_url("0000990001", fx.W_10K_2023, "syn-10k2023.htm")
        == "https://www.sec.gov/Archives/edgar/data/990001/000099000124000010/syn-10k2023.htm"
    )
    assert filing_url("0000990001", fx.W_10K_2023, "../x").endswith(f"/{fx.W_10K_2023}-index.htm")


# --- parsing -------------------------------------------------------------------------------


def test_submissions_keep_only_10k_10q_including_amendments() -> None:
    sub = parse_submissions(_doc(f"submissions_CIK{fx.WIDGETS_CIK}.json"))
    assert sub.cik == fx.WIDGETS_CIK and sub.name == "Synthetic Widgets Corp"
    assert sub.tickers == ("SYNW",)
    assert {f.form for f in sub.filings} == {"10-K", "10-K/A", "10-Q"}
    assert fx.W_8K_2024 not in {f.accession for f in sub.filings}
    amendment = next(f for f in sub.filings if f.form == "10-K/A")
    assert amendment.report_date == date(2023, 12, 31)
    assert amendment.accepted_at is not None and amendment.accepted_at.tzinfo is not None
    assert sub.additional_files == ("CIK0000990001-submissions-001.json",)
    assert sub.metadata["fiscalYearEnd"] == "1231"


def test_companyfacts_dedupes_exact_duplicates_and_drops_other_forms() -> None:
    facts = _facts(fx.WIDGETS_CIK)
    assert facts.exact_duplicates == 1
    assert facts.other_forms == 1  # the 8-K fact
    revenues = [f for f in facts.facts if f.tag == "Revenues"]
    assert len(revenues) == 7
    assert all(isinstance(f.value, Decimal) for f in facts.facts)
    shares = next(f for f in facts.facts if f.taxonomy == "dei")
    assert shares.start is None and shares.unit == "shares"


def test_fact_hash_is_stable_and_ignores_frame() -> None:
    fact = next(f for f in _facts(fx.WIDGETS_CIK).facts if f.frame == "CY2022")
    assert fact.fact_hash(fx.WIDGETS_CIK) == replace(fact, frame=None).fact_hash(fx.WIDGETS_CIK)
    assert fact.fact_hash(fx.WIDGETS_CIK) != replace(fact, accession=fx.W_10KA_2023).fact_hash(
        fx.WIDGETS_CIK
    )
    assert fact.fact_hash(fx.WIDGETS_CIK) == replace(
        fact, value=Decimal("1000000000.00")
    ).fact_hash(fx.WIDGETS_CIK)


def test_malformed_fact_entries_are_skipped() -> None:
    doc = {
        "cik": 990001,
        "entityName": "Synthetic",
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "end": "2023-12-31",
                                "val": 1,
                                "accn": "bad",
                                "form": "10-K",
                                "filed": "2024-01-01",
                                "fp": "FY",
                            },
                            {
                                "start": "2024-01-01",
                                "end": "2023-12-31",
                                "val": 1,
                                "accn": fx.W_10K_2023,
                                "form": "10-K",
                                "filed": "2024-01-01",
                            },
                            {
                                "end": "2023-12-31",
                                "val": "NaN",
                                "accn": fx.W_10K_2023,
                                "form": "10-K",
                                "filed": "2024-01-01",
                            },
                            "garbage",
                        ]
                    }
                }
            }
        },
    }
    parsed = parse_companyfacts(doc)
    assert parsed.facts == () and parsed.skipped == 4


def test_wrong_shapes_raise() -> None:
    with pytest.raises(SecPayloadError):
        parse_submissions({"cik": "1"})
    with pytest.raises(SecPayloadError):
        parse_companyfacts({"cik": "x", "facts": {}})


def test_company_tickers_resolve_to_cik() -> None:
    tickers = parse_company_tickers(_doc("company_tickers.json"))
    assert tickers["SYNW"] == (fx.WIDGETS_CIK, "Synthetic Widgets Corp")


# --- annual comparable metrics -------------------------------------------------------------


def test_restated_value_shows_original_and_latest() -> None:
    revenue = _by_end(_series(fx.WIDGETS_CIK)["revenue"])
    fy23 = revenue[date(2023, 12, 31)]
    assert fy23.status is ValueStatus.AVAILABLE
    assert fy23.value == Decimal("1150000000")
    assert fy23.original.value == Decimal("1200000000") and fy23.original.form == "10-K"
    assert fy23.latest.value == Decimal("1150000000") and fy23.latest.form == "10-K/A"
    assert fy23.restated is True
    assert [v.accession for v in fy23.versions] == [fx.W_10K_2023, fx.W_10KA_2023]


def test_comparative_repeat_is_not_a_restatement() -> None:
    fy22 = _by_end(_series(fx.WIDGETS_CIK)["revenue"])[date(2022, 12, 31)]
    assert fy22.value == Decimal("1000000000")
    assert fy22.restated is False
    assert fy22.original.accession == fx.W_10K_2022
    assert fy22.latest.accession == fx.W_10K_2023


def test_as_of_cutoff_excludes_later_amendment() -> None:
    before_amendment = _series(fx.WIDGETS_CIK, as_of=date(2024, 3, 1))
    fy23 = _by_end(before_amendment["revenue"])[date(2023, 12, 31)]
    assert fy23.value == Decimal("1200000000") and fy23.restated is False
    assert [v.accession for v in fy23.versions] == [fx.W_10K_2023]

    early = _series(fx.WIDGETS_CIK, as_of=date(2023, 3, 1))
    assert set(_by_end(early["revenue"])) == {date(2021, 12, 31), date(2022, 12, 31)}
    nothing = _series(fx.WIDGETS_CIK, as_of=date(2020, 1, 1))
    assert nothing["revenue"].status is ValueStatus.UNAVAILABLE
    assert nothing["revenue"].values == ()


def test_only_fy_duration_facts_count_as_annual() -> None:
    periods = {(v.period_start, v.period_end) for v in _series(fx.WIDGETS_CIK)["revenue"].values}
    assert periods == {
        (date(2021, 1, 1), date(2021, 12, 31)),
        (date(2022, 1, 1), date(2022, 12, 31)),
        (date(2023, 1, 1), date(2023, 12, 31)),
    }  # no 10-Q quarter, no mislabelled 3-month "FY" fact, no 8-K


def test_missing_tags_are_unavailable_never_zero() -> None:
    series = _series(fx.WIDGETS_CIK)
    capex = series["capex"]
    assert capex.status is ValueStatus.UNAVAILABLE
    assert all(v.status is ValueStatus.UNAVAILABLE and v.value is None for v in capex.values)
    ni_2021 = _by_end(series["net_income"])[date(2021, 12, 31)]
    assert ni_2021.status is ValueStatus.UNAVAILABLE and ni_2021.value is None


def test_no_substitution_with_incompatible_tags() -> None:
    ni = _by_end(_series(fx.WIDGETS_CIK)["net_income"])[date(2023, 12, 31)]
    assert ni.tag == "NetIncomeLoss"
    assert ni.value == Decimal("140000000") and ni.original.value == Decimal("150000000")
    only_profit_loss = [f for f in _inputs(fx.WIDGETS_CIK) if f.tag != "NetIncomeLoss"]
    series = {s.metric.key: s for s in annual_metrics(only_profit_loss)}
    assert series["net_income"].status is ValueStatus.UNAVAILABLE


def test_tag_change_is_flagged_and_52_53_week_years_are_annual() -> None:
    revenue = _series(fx.RETAIL_CIK)["revenue"]
    first, second = revenue.values
    assert (first.tag, first.definition_changed) == ("SalesRevenueNet", False)
    assert second.tag == "RevenueFromContractWithCustomerExcludingAssessedTax"
    assert second.definition_changed is True
    assert (first.period_end - first.period_start).days == 370


def test_q4_is_never_inferred_from_ytd() -> None:
    ni = _series(fx.RETAIL_CIK)["net_income"]
    assert [v.period_end for v in ni.values] == [date(2018, 2, 3), date(2019, 2, 2)]
    assert all(v.period_end < date(2019, 6, 1) for v in ni.values)


def test_conflicting_values_within_one_filing_are_not_picked() -> None:
    facts = _inputs(fx.WIDGETS_CIK)
    fy22 = next(f for f in facts if f.tag == "Revenues" and f.end == date(2022, 12, 31))
    conflicted = [*facts, replace(fy22, value=Decimal("999"))]
    value = _by_end({s.metric.key: s for s in annual_metrics(conflicted)}["revenue"])[
        date(2022, 12, 31)
    ]
    assert value.status is ValueStatus.CONFLICT and value.value is None


def test_selection_is_deterministic_under_input_order() -> None:
    facts = _inputs(fx.WIDGETS_CIK)
    assert annual_metrics(facts) == annual_metrics(list(reversed(facts)))


def test_metric_filter() -> None:
    only = annual_metrics(_inputs(fx.WIDGETS_CIK), metrics=["capex"])
    assert [s.metric.key for s in only] == ["capex"]


def _revenue_fact(tag: str, value: str, accession: str, form: str, filed: date) -> FactInput:
    return FactInput(
        taxonomy="us-gaap",
        tag=tag,
        unit="USD",
        start=date(2024, 1, 1),
        end=date(2024, 12, 31),
        value=Decimal(value),
        accession=accession,
        form=form,
        filed=filed,
        fiscal_year=2024,
        fiscal_period="FY",
    )


def test_later_filing_under_lower_priority_tag_is_flagged() -> None:
    original = _revenue_fact("Revenues", "100", "0000990001-25-000001", "10-K", date(2025, 2, 1))
    amended = _revenue_fact(
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "90",
        "0000990001-25-000009",
        "10-K/A",
        date(2025, 6, 1),
    )
    (value,) = annual_metrics([original, amended], metrics=["revenue"])[0].values
    assert value.tag == "Revenues" and value.value == Decimal("100")
    assert value.newer_filing_under_other_tag is True
    # Before the amendment was filed there is nothing newer to flag.
    (early,) = annual_metrics([original, amended], metrics=["revenue"], as_of=date(2025, 3, 1))[
        0
    ].values
    assert early.newer_filing_under_other_tag is False


def test_older_filing_under_lower_priority_tag_is_not_flagged() -> None:
    older = _revenue_fact(
        "SalesRevenueNet", "100", "0000990001-25-000001", "10-K", date(2025, 2, 1)
    )
    newer = _revenue_fact("Revenues", "100", "0000990001-25-000009", "10-K/A", date(2025, 6, 1))
    (value,) = annual_metrics([older, newer], metrics=["revenue"])[0].values
    assert value.tag == "Revenues" and value.newer_filing_under_other_tag is False
