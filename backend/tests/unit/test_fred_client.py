"""FRED client against respx mocks (synthetic payloads; no network)."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import httpx2
import pytest
import respx
from pydantic import SecretStr

from app.research.fred.client import (
    FRED_HOST,
    INITIAL_SERIES,
    FredAuthError,
    FredClient,
    FredDisabledError,
    FredNotFoundError,
    FredRateLimitedError,
    FredRequestError,
    FredResponseError,
    FredUnavailableError,
    decode_value,
    normalize_series_id,
    validate_base_url,
)
from tests.support.fred_fixtures import (
    FAKE_KEY,
    FRED,
    bad_key_response,
    not_found_response,
    observations_payload,
    rate_limited_response,
    series_payload,
    vintage_observations_payload,
)

START, END = date(2024, 1, 1), date(2025, 12, 31)


class Sleeps(list[float]):
    def __call__(self, seconds: float) -> None:
        self.append(seconds)


@pytest.fixture
def sleeps() -> Sleeps:
    return Sleeps()


@pytest.fixture
def client(sleeps: Sleeps) -> FredClient:
    return FredClient(SecretStr(FAKE_KEY), sleep=sleeps)


def test_initial_series() -> None:
    assert INITIAL_SERIES == ("CPIAUCSL", "FEDFUNDS", "DGS10")


@pytest.mark.parametrize("key", [None, "", "   ", SecretStr("")])
def test_missing_key_disables_cleanly(key: SecretStr | str | None) -> None:
    with pytest.raises(FredDisabledError) as info:
        FredClient(key)
    assert info.value.status_code == 503


@pytest.mark.parametrize(
    "url",
    [
        "http://api.stlouisfed.org/fred",
        "https://evil.example.com/fred",
        "https://api.stlouisfed.org.evil.example/fred",
        "https://user:pw@api.stlouisfed.org/fred",
        "https://api.stlouisfed.org:8443/fred",
    ],
)
def test_only_allowlisted_host(url: str) -> None:
    with pytest.raises(ValueError, match="fred_host_not_allowed"):
        validate_base_url(url)
    with pytest.raises(ValueError):
        FredClient(FAKE_KEY, base_url=url)


def test_series_id_validation() -> None:
    assert normalize_series_id(" cpiaucsl ") == "CPIAUCSL"
    for bad in ("", "CPI AUCSL", "../x", "A" * 65, "CPI&api_key=x"):
        with pytest.raises(ValueError):
            normalize_series_id(bad)


def test_decode_value_missing_is_none_not_zero() -> None:
    assert decode_value(".") is None
    assert decode_value("") is None
    assert decode_value("0") == Decimal(0)
    assert decode_value("4.33") == Decimal("4.33")
    for bad in ("abc", "NaN", "Infinity"):
        with pytest.raises(FredResponseError):
            decode_value(bad)


@respx.mock
def test_series_metadata_comes_from_response(client: FredClient) -> None:
    route = respx.get(f"{FRED}/series").respond(
        json=series_payload("FEDFUNDS", units="Synthetic Percent", frequency="Monthly")
    )
    meta = client.get_series("fedfunds")
    assert meta.series_id == "FEDFUNDS"
    assert meta.units == "Synthetic Percent"
    assert meta.frequency == "Monthly"
    assert meta.title == "Synthetic Series Title"
    assert meta.source_uri == "https://fred.stlouisfed.org/series/FEDFUNDS"
    central = timezone(timedelta(hours=-6))
    assert meta.last_updated == datetime(2026, 12, 10, 7, 44, 2, tzinfo=central)
    assert meta.last_updated is not None and meta.last_updated.astimezone(UTC).hour == 13
    params = route.calls.last.request.url.params
    assert params["series_id"] == "FEDFUNDS"
    assert params["file_type"] == "json"
    assert params["api_key"] == FAKE_KEY
    assert route.calls.last.request.url.host == FRED_HOST


@respx.mock
def test_series_metadata_is_verified(client: FredClient) -> None:
    respx.get(f"{FRED}/series").respond(json=series_payload("DGS10"))
    with pytest.raises(FredResponseError):
        client.get_series("FEDFUNDS")  # response describes a different series
    respx.get(f"{FRED}/series").respond(json={"seriess": [{"id": "FEDFUNDS", "title": "x"}]})
    with pytest.raises(FredResponseError):
        client.get_series("FEDFUNDS")  # units/frequency missing: never assumed


@respx.mock
def test_observations_explicit_range_and_nulls(client: FredClient) -> None:
    rows = [("2024-01-01", "3.10"), ("2024-02-01", "."), ("2024-03-01", "0")]
    route = respx.get(f"{FRED}/series/observations").respond(json=observations_payload(rows))
    obs = client.get_observations("CPIAUCSL", START, END)
    assert [o.value for o in obs] == [Decimal("3.10"), None, Decimal(0)]
    assert obs[0].observation_date == date(2024, 1, 1)
    assert obs[0].realtime_start == obs[0].realtime_end == date(2026, 12, 20)
    params = route.calls.last.request.url.params
    assert params["observation_start"] == "2024-01-01"
    assert params["observation_end"] == "2025-12-31"
    assert params["series_id"] == "CPIAUCSL"
    assert "realtime_start" not in params


@respx.mock
def test_pagination_with_offset_and_limit(sleeps: Sleeps) -> None:
    client = FredClient(FAKE_KEY, page_limit=2, sleep=sleeps)
    rows = [(f"2024-0{m}-01", str(m)) for m in range(1, 6)]
    pages = [
        httpx2.Response(200, json=observations_payload(rows[i : i + 2], count=5, offset=i, limit=2))
        for i in (0, 2, 4)
    ]
    route = respx.get(f"{FRED}/series/observations").mock(side_effect=pages)
    obs = client.get_observations("DGS10", START, END)
    assert [o.value for o in obs] == [Decimal(m) for m in range(1, 6)]
    assert [c.request.url.params["offset"] for c in route.calls] == ["0", "2", "4"]
    assert all(c.request.url.params["limit"] == "2" for c in route.calls)


@respx.mock
def test_vintage_parameters(client: FredClient) -> None:
    payload = vintage_observations_payload(
        [
            ("2024-02-13", "2024-03-11", "2024-01-01", "3.00"),
            ("2024-03-12", "9999-12-31", "2024-01-01", "3.05"),
        ]
    )
    route = respx.get(f"{FRED}/series/observations").respond(json=payload)
    obs = client.get_observations(
        "CPIAUCSL",
        START,
        END,
        realtime_start=date(1776, 7, 4),
        realtime_end=date(9999, 12, 31),
    )
    assert [(o.realtime_start, o.value) for o in obs] == [
        (date(2024, 2, 13), Decimal("3.00")),
        (date(2024, 3, 12), Decimal("3.05")),
    ]
    params = route.calls.last.request.url.params
    assert params["realtime_start"] == "1776-07-04"
    assert params["realtime_end"] == "9999-12-31"
    with pytest.raises(ValueError):
        client.get_observations("CPIAUCSL", START, END, realtime_start=date(2024, 1, 1))
    with pytest.raises(ValueError):
        client.get_observations("CPIAUCSL", END, START)


@respx.mock
def test_429_is_retried_with_retry_after(client: FredClient, sleeps: Sleeps) -> None:
    respx.get(f"{FRED}/series").mock(
        side_effect=[rate_limited_response("3"), httpx2.Response(200, json=series_payload("DGS10"))]
    )
    assert client.get_series("DGS10").series_id == "DGS10"
    assert sleeps == [3.0]


@respx.mock
def test_persistent_429_raises_rate_limited(client: FredClient, sleeps: Sleeps) -> None:
    route = respx.get(f"{FRED}/series").mock(return_value=rate_limited_response("120"))
    with pytest.raises(FredRateLimitedError) as info:
        client.get_series("DGS10")
    assert info.value.retry_after == 120
    assert route.call_count == 3  # 1 + 2 retries
    assert sleeps == [30.0, 30.0]  # capped


@respx.mock
def test_5xx_retried_then_unavailable(client: FredClient) -> None:
    respx.get(f"{FRED}/series").mock(return_value=httpx2.Response(503))
    with pytest.raises(FredUnavailableError):
        client.get_series("DGS10")


@respx.mock
def test_not_found(client: FredClient) -> None:
    respx.get(f"{FRED}/series").mock(return_value=not_found_response())
    with pytest.raises(FredNotFoundError):
        client.get_series("NOSUCHSERIES")


@respx.mock
def test_bad_key_is_redacted_everywhere(
    client: FredClient, caplog: pytest.LogCaptureFixture
) -> None:
    respx.get(f"{FRED}/series").mock(return_value=bad_key_response())
    with (
        caplog.at_level(logging.DEBUG, logger="app.research.fred"),
        pytest.raises(FredAuthError) as info,
    ):
        client.get_series("CPIAUCSL")
    exc = info.value
    assert FAKE_KEY not in str(exc) and FAKE_KEY not in exc.message
    assert "api_key" not in exc.message  # fixed text, not FRED's message
    assert caplog.records, "requests are logged"
    for record in caplog.records:
        rendered = f"{record.getMessage()} {record.__dict__}"
        assert FAKE_KEY not in rendered
    assert any("api_key=[REDACTED]" in str(r.__dict__.get("url")) for r in caplog.records)


@respx.mock
def test_transport_error_does_not_leak_url(
    client: FredClient, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"connection failed for {request.url}", request=request)

    respx.get(f"{FRED}/series").mock(side_effect=boom)
    with (
        caplog.at_level(logging.DEBUG, logger="app.research.fred"),
        pytest.raises(FredUnavailableError) as info,
    ):
        client.get_series("CPIAUCSL")
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert FAKE_KEY not in str(info.value)
    for record in caplog.records:
        assert FAKE_KEY not in f"{record.getMessage()} {record.__dict__}"


def test_redact_masks_literal_key(client: FredClient) -> None:
    text = f"https://{FRED_HOST}/fred/series?api_key={FAKE_KEY}&x=1 and raw {FAKE_KEY}"
    redacted = client.redact(text)
    assert FAKE_KEY not in redacted
    assert "api_key=[REDACTED]" in redacted


@respx.mock
def test_redirect_is_not_followed(client: FredClient) -> None:
    respx.get(f"{FRED}/series").mock(
        return_value=httpx2.Response(302, headers={"Location": "https://evil.example.com/"})
    )
    with pytest.raises(FredRequestError) as info:
        client.get_series("CPIAUCSL")
    assert FAKE_KEY not in str(info.value)
