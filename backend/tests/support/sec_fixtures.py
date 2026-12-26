"""Generators for SYNTHETIC SEC EDGAR responses (fictional issuers, CIKs and amounts).

The JSON is shaped exactly like ``data.sec.gov`` submissions / companyfacts and
``www.sec.gov/files/company_tickers.json`` responses, but every company, accession number and
value is invented. ``python -m uv run python -m tests.support.sec_fixtures`` rewrites the
committed files under ``tests/fixtures/sec/``; a unit test fails if they drift.

Scenarios (issuer ``0000990001`` "Synthetic Widgets Corp", calendar fiscal year):

* FY2023 10-K followed by a 10-K/A that restates revenue and net income (amendment).
* FY2022 revenue repeated as a comparative in the FY2023 10-K, and an exact duplicate entry.
* A 3-month Q4 fact tagged ``fp=FY`` inside the 10-K (period mismatch, must be ignored).
* No capex tag at all and no FY2021 net income (missing tags -> unavailable).
* ``ProfitLoss`` present (incompatible definition, never substituted for net income).
* An 8-K fact and a 10-Q quarter (not annual).

Issuer ``0000990002`` "Synthetic Retail Holdings" (52/53-week fiscal years ending ~Feb 1):

* Revenue tag change ``SalesRevenueNet`` -> ``RevenueFromContractWithCustomer...`` (flagged).
* FY2019 net income only as Q1-Q3 quarters + 9-month YTD: Q4/annual never inferred.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "sec"

WIDGETS_CIK = "0000990001"
RETAIL_CIK = "0000990002"
WIDGETS_TICKER = "SYNW"
RETAIL_TICKER = "SYNR"

# Accession numbers (synthetic).
W_10K_2022 = "0000990001-23-000010"
W_10Q_2023Q1 = "0000990001-23-000020"
W_10K_2023 = "0000990001-24-000010"
W_10KA_2023 = "0000990001-24-000030"
W_8K_2024 = "0000990001-24-000040"
R_10K_2018 = "0000990002-18-000005"
R_10K_2019 = "0000990002-19-000005"
R_10Q_2019Q3 = "0000990002-19-000030"


def _fact(
    start: str | None,
    end: str,
    val: int,
    accn: str,
    fy: int,
    fp: str,
    form: str,
    filed: str,
    frame: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {}
    if start is not None:
        entry["start"] = start
    entry.update(
        {"end": end, "val": val, "accn": accn, "fy": fy, "fp": fp, "form": form, "filed": filed}
    )
    if frame is not None:
        entry["frame"] = frame
    return entry


def _concept(label: str, unit: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {"label": label, "description": f"Synthetic {label}.", "units": {unit: entries}}


def _recent(rows: list[dict[str, Any]]) -> dict[str, list[Any]]:
    keys = [
        "accessionNumber",
        "filingDate",
        "reportDate",
        "acceptanceDateTime",
        "act",
        "form",
        "fileNumber",
        "filmNumber",
        "items",
        "core_type",
        "size",
        "isXBRL",
        "isInlineXBRL",
        "primaryDocument",
        "primaryDocDescription",
    ]
    return {key: [row.get(key, "") for row in rows] for key in keys}


def _filing(
    accn: str, filed: str, report: str, form: str, doc: str, accepted: str
) -> dict[str, Any]:
    return {
        "accessionNumber": accn,
        "filingDate": filed,
        "reportDate": report,
        "acceptanceDateTime": accepted,
        "act": "34",
        "form": form,
        "fileNumber": "001-99999",
        "filmNumber": "99999999",
        "items": "",
        "core_type": form,
        "size": 1234567,
        "isXBRL": 1,
        "isInlineXBRL": 1,
        "primaryDocument": doc,
        "primaryDocDescription": form,
    }


def _submissions(
    cik: str, name: str, ticker: str, fye: str, filings: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "cik": str(int(cik)),
        "entityType": "operating",
        "sic": "9999",
        "sicDescription": "SYNTHETIC TEST INDUSTRY",
        "ownerOrg": "99 Synthetic",
        "insiderTransactionForOwnerExists": 0,
        "insiderTransactionForIssuerExists": 0,
        "name": name,
        "tickers": [ticker],
        "exchanges": ["Nasdaq"],
        "ein": "000000000",
        "lei": None,
        "description": "",
        "website": "",
        "investorWebsite": "",
        "category": "Large accelerated filer",
        "fiscalYearEnd": fye,
        "stateOfIncorporation": "DE",
        "stateOfIncorporationDescription": "DE",
        "addresses": {
            "mailing": {
                "street1": "1 SYNTHETIC WAY",
                "street2": None,
                "city": "NOWHERE",
                "stateOrCountry": "DE",
                "zipCode": "00000",
                "stateOrCountryDescription": "DE",
            }
        },
        "phone": "000-000-0000",
        "flags": "",
        "formerNames": [],
        "filings": {
            "recent": _recent(filings),
            "files": [
                {
                    "name": f"CIK{cik}-submissions-001.json",
                    "filingCount": 12,
                    "filingFrom": "2001-01-01",
                    "filingTo": "2015-12-31",
                }
            ],
        },
    }


def widgets_submissions() -> dict[str, Any]:
    return _submissions(
        WIDGETS_CIK,
        "Synthetic Widgets Corp",
        WIDGETS_TICKER,
        "1231",
        [
            _filing(
                W_8K_2024,
                "2024-07-01",
                "2024-07-01",
                "8-K",
                "syn-8k.htm",
                "2024-07-01T16:05:00.000Z",
            ),
            _filing(
                W_10KA_2023,
                "2024-06-10",
                "2023-12-31",
                "10-K/A",
                "syn-10ka2023.htm",
                "2024-06-10T17:30:00.000Z",
            ),
            _filing(
                W_10K_2023,
                "2024-02-14",
                "2023-12-31",
                "10-K",
                "syn-10k2023.htm",
                "2024-02-14T16:01:02.000Z",
            ),
            _filing(
                W_10Q_2023Q1,
                "2023-05-05",
                "2023-03-31",
                "10-Q",
                "syn-10q2023q1.htm",
                "2023-05-05T16:00:00.000Z",
            ),
            _filing(
                W_10K_2022,
                "2023-02-15",
                "2022-12-31",
                "10-K",
                "syn-10k2022.htm",
                "2023-02-15T16:00:00.000Z",
            ),
        ],
    )


def widgets_companyfacts() -> dict[str, Any]:
    fy22 = ("2022-01-01", "2022-12-31")
    fy23 = ("2023-01-01", "2023-12-31")
    k22 = (W_10K_2022, 2022, "FY", "10-K", "2023-02-15")
    k23 = (W_10K_2023, 2023, "FY", "10-K", "2024-02-14")
    ka23 = (W_10KA_2023, 2023, "FY", "10-K/A", "2024-06-10")
    revenues = [
        _fact("2021-01-01", "2021-12-31", 900_000_000, *k22, frame="CY2021"),
        _fact(*fy22, 1_000_000_000, *k22, frame="CY2022"),
        _fact(*fy22, 1_000_000_000, *k22),  # exact duplicate (no frame): deduplicated
        _fact(
            "2023-01-01",
            "2023-03-31",
            280_000_000,
            W_10Q_2023Q1,
            2023,
            "Q1",
            "10-Q",
            "2023-05-05",
            frame="CY2023Q1",
        ),
        _fact(*fy22, 1_000_000_000, *k23),  # comparative in the FY2023 10-K
        _fact(*fy23, 1_200_000_000, *k23),
        # Period mismatch: a 3-month Q4 figure tagged fp=FY inside the 10-K.
        _fact("2023-10-01", "2023-12-31", 330_000_000, *k23, frame="CY2023Q4"),
        _fact(*fy23, 1_150_000_000, *ka23, frame="CY2023"),  # restated by the 10-K/A
        _fact("2024-04-01", "2024-06-30", 310_000_000, W_8K_2024, 2024, "Q2", "8-K", "2024-07-01"),
    ]
    net_income = [
        _fact(*fy22, 120_000_000, *k22, frame="CY2022"),
        _fact(*fy22, 120_000_000, *k23),
        _fact(*fy23, 150_000_000, *k23),
        _fact(*fy23, 140_000_000, *ka23, frame="CY2023"),
    ]
    profit_loss = [_fact(*fy23, 160_000_000, *k23, frame="CY2023")]
    ocf = [
        _fact(*fy22, 200_000_000, *k22, frame="CY2022"),
        _fact(*fy23, 230_000_000, *k23, frame="CY2023"),
    ]
    shares = [
        _fact(None, "2024-01-31", 50_000_000, *k23, frame="CY2023Q4I"),
    ]
    return {
        "cik": int(WIDGETS_CIK),
        "entityName": "Synthetic Widgets Corp",
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": _concept(
                    "Entity Common Stock, Shares Outstanding", "shares", shares
                )
            },
            "us-gaap": {
                "Revenues": _concept("Revenues", "USD", revenues),
                "NetIncomeLoss": _concept("Net Income (Loss)", "USD", net_income),
                "ProfitLoss": _concept("Profit Loss", "USD", profit_loss),
                "NetCashProvidedByUsedInOperatingActivities": _concept(
                    "Net Cash Provided by (Used in) Operating Activities", "USD", ocf
                ),
            },
        },
    }


def retail_submissions() -> dict[str, Any]:
    return _submissions(
        RETAIL_CIK,
        "Synthetic Retail Holdings",
        RETAIL_TICKER,
        "0202",
        [
            _filing(
                R_10Q_2019Q3,
                "2019-12-05",
                "2019-11-02",
                "10-Q",
                "syn-r10q.htm",
                "2019-12-05T16:00:00.000Z",
            ),
            _filing(
                R_10K_2019,
                "2019-03-20",
                "2019-02-02",
                "10-K",
                "syn-r10k2019.htm",
                "2019-03-20T16:00:00.000Z",
            ),
            _filing(
                R_10K_2018,
                "2018-03-21",
                "2018-02-03",
                "10-K",
                "syn-r10k2018.htm",
                "2018-03-21T16:00:00.000Z",
            ),
        ],
    )


def retail_companyfacts() -> dict[str, Any]:
    fy17 = ("2017-01-29", "2018-02-03")  # 53-week year
    fy18 = ("2018-02-04", "2019-02-02")  # 52-week year
    k18 = (R_10K_2018, 2017, "FY", "10-K", "2018-03-21")
    k19 = (R_10K_2019, 2018, "FY", "10-K", "2019-03-20")
    q3 = (R_10Q_2019Q3, 2019, "Q3", "10-Q", "2019-12-05")
    return {
        "cik": int(RETAIL_CIK),
        "entityName": "Synthetic Retail Holdings",
        "facts": {
            "us-gaap": {
                "SalesRevenueNet": _concept(
                    "Sales Revenue, Net", "USD", [_fact(*fy17, 5_000_000_000, *k18)]
                ),
                "RevenueFromContractWithCustomerExcludingAssessedTax": _concept(
                    "Revenue from Contract with Customer, Excluding Assessed Tax",
                    "USD",
                    [_fact(*fy18, 5_400_000_000, *k19, frame="CY2018")],
                ),
                "NetIncomeLoss": _concept(
                    "Net Income (Loss)",
                    "USD",
                    [
                        _fact(*fy17, 250_000_000, *k18),
                        _fact(*fy18, 270_000_000, *k19),
                        _fact("2019-02-03", "2019-05-04", 60_000_000, *q3),
                        _fact("2019-05-05", "2019-08-03", 65_000_000, *q3),
                        _fact("2019-08-04", "2019-11-02", 70_000_000, *q3),
                        _fact("2019-02-03", "2019-11-02", 195_000_000, *q3),  # 9-month YTD
                    ],
                ),
            }
        },
    }


def company_tickers() -> dict[str, Any]:
    return {
        "0": {
            "cik_str": int(WIDGETS_CIK),
            "ticker": WIDGETS_TICKER,
            "title": "Synthetic Widgets Corp",
        },
        "1": {
            "cik_str": int(RETAIL_CIK),
            "ticker": RETAIL_TICKER,
            "title": "Synthetic Retail Holdings",
        },
    }


FIXTURES: dict[str, Any] = {
    f"submissions_CIK{WIDGETS_CIK}.json": widgets_submissions,
    f"companyfacts_CIK{WIDGETS_CIK}.json": widgets_companyfacts,
    f"submissions_CIK{RETAIL_CIK}.json": retail_submissions,
    f"companyfacts_CIK{RETAIL_CIK}.json": retail_companyfacts,
    "company_tickers.json": company_tickers,
}


def render(name: str) -> bytes:
    return (json.dumps(FIXTURES[name](), indent=1) + "\n").encode()


def load(name: str) -> bytes:
    return (FIXTURE_DIR / name).read_bytes()


def write_all() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    for name in FIXTURES:
        (FIXTURE_DIR / name).write_bytes(render(name))


if __name__ == "__main__":
    write_all()
