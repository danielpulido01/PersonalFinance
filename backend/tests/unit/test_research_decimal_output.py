"""SEC fact values leave the research API as plain decimal strings (synthetic values)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.api.research import AnnualValueRead, FactVersionRead
from app.research.edgar.metrics import FactVersion, ValueStatus


@pytest.mark.parametrize(
    ("value", "expected"),
    [("3.83E+11", "383000000000"), ("1E-7", "0.0000001"), ("1150000000", "1150000000")],
)
def test_values_have_no_exponent(value: str, expected: str) -> None:
    fact = FactVersion(
        value=Decimal(value),
        tag="Revenues",
        accession="0000990001-24-000001",
        form="10-K",
        filed=date(2024, 2, 1),
        fact_id=None,
        source_url=None,
    )
    version = FactVersionRead.model_validate(fact)
    annual = AnnualValueRead(
        period_start=date(2023, 1, 1),
        period_end=date(2023, 12, 31),
        status=ValueStatus.AVAILABLE,
        tag="Revenues",
        value=Decimal(value),
        original=version,
        latest=version,
        restated=False,
        definition_changed=False,
        newer_filing_under_other_tag=False,
        versions=[version],
        reason=None,
    )
    body = annual.model_dump(mode="json")
    assert body["value"] == expected
    assert body["original"]["value"] == expected
    assert body["versions"][0]["value"] == expected
