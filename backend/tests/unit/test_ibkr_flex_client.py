"""IBKR Flex Web Service client against respx mocks (synthetic responses; no network)."""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.core.config import Settings
from app.core.logging import configure_logging
from app.ingestion.ibkr_flex_client import (
    FlexAttemptsExhaustedError,
    FlexConfigError,
    FlexNotConfiguredError,
    FlexPermanentError,
    FlexRateLimiter,
    FlexResponseError,
    FlexTokenError,
    IbkrFlexClient,
    backoff_delay,
    build_flex_client,
    load_flex_credentials,
)
from tests.support import ibkr_fixtures as statements
from tests.support.ibkr_flex_ws_fixtures import (
    BASE_URL,
    CREDENTIALS,
    FAKE_QUERY_ID,
    FAKE_TOKEN,
    GET_URL,
    HOSTS,
    MALFORMED,
    REFERENCE_CODE,
    SEND_URL,
    pending,
    query_invalid,
    rate_limited,
    send_success,
    token_expired,
    token_invalid,
)

FROM, TO = date(2026, 4, 1), date(2026, 4, 30)


class FakeTime:
    """Deterministic clock + sleep: sleeping advances the clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_time() -> FakeTime:
    return FakeTime()


@pytest.fixture
def client(fake_time: FakeTime) -> Iterator[IbkrFlexClient]:
    limiter = FlexRateLimiter(clock=fake_time.clock, sleep=fake_time.sleep)
    with IbkrFlexClient(
        CREDENTIALS,
        base_url=BASE_URL,
        allowed_hosts=HOSTS,
        max_attempts=4,
        limiter=limiter,
        sleep=fake_time.sleep,
    ) as c:
        yield c


def xml(body: bytes, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body, headers={"Content-Type": "text/xml"})


# --------------------------------------------------------------------------- happy paths


@respx.mock
def test_success_two_steps_sends_documented_parameters(client: IbkrFlexClient) -> None:
    send = respx.get(SEND_URL).mock(return_value=xml(send_success()))
    body = statements.success()
    get = respx.get(GET_URL).mock(return_value=xml(body))

    statement = client.fetch_statement(from_date=FROM, to_date=TO)

    assert statement.data == body  # exact bytes, unchanged
    assert statement.sha256 == hashlib.sha256(body).hexdigest()
    assert (statement.period_start, statement.period_end) == (FROM, TO)
    send_params = send.calls.last.request.url.params
    assert dict(send_params) == {
        "t": FAKE_TOKEN,
        "q": FAKE_QUERY_ID,
        "v": "3",
        "fd": "20260401",
        "td": "20260430",
    }
    get_params = get.calls.last.request.url.params
    assert dict(get_params) == {"t": FAKE_TOKEN, "q": REFERENCE_CODE, "v": "3"}
    # The <Url> in the SendRequest response points elsewhere and is ignored (pinned host).
    assert get.calls.last.request.url.host == "ndcdyn.interactivebrokers.com"


@respx.mock
def test_send_request_without_period(client: IbkrFlexClient) -> None:
    send = respx.get(SEND_URL).mock(return_value=xml(send_success()))
    assert client.send_request() == REFERENCE_CODE
    assert "fd" not in send.calls.last.request.url.params


@respx.mock
def test_pending_then_success_backs_off(client: IbkrFlexClient, fake_time: FakeTime) -> None:
    respx.get(SEND_URL).mock(return_value=xml(send_success()))
    get = respx.get(GET_URL).mock(
        side_effect=[xml(pending()), xml(pending()), xml(statements.success())]
    )
    statement = client.fetch_statement(from_date=FROM, to_date=TO)
    assert statement.period_end == TO
    assert get.call_count == 3
    # Exponential backoff between polls (2 s, 4 s), plus rate-limiter waits (>= 1 s spacing).
    assert backoff_delay(1, base=2, cap=60) in fake_time.sleeps
    assert backoff_delay(2, base=2, cap=60) in fake_time.sleeps


@respx.mock
def test_transient_http_errors_are_retried(client: IbkrFlexClient) -> None:
    respx.get(SEND_URL).mock(
        side_effect=[
            httpx.Response(503),
            httpx.ConnectError("synthetic connect failure"),
            xml(send_success()),
        ]
    )
    assert client.send_request() == REFERENCE_CODE


# --------------------------------------------------------------------------- failures


@respx.mock
def test_too_many_attempts_is_capped(client: IbkrFlexClient) -> None:
    respx.get(SEND_URL).mock(return_value=xml(send_success()))
    get = respx.get(GET_URL).mock(return_value=xml(pending()))
    with pytest.raises(FlexAttemptsExhaustedError) as info:
        client.fetch_statement(from_date=FROM, to_date=TO)
    assert get.call_count == 4  # max_attempts, never more
    assert info.value.code == "ibkr_flex_attempts_exhausted"
    assert info.value.ibkr_code == "1019"
    assert info.value.retryable


@respx.mock
def test_rate_limited_response_retries_then_exhausts(client: IbkrFlexClient) -> None:
    send = respx.get(SEND_URL).mock(
        side_effect=[
            xml(rate_limited()),
            httpx.Response(429),
            xml(rate_limited()),
            xml(rate_limited()),
        ]
    )
    with pytest.raises(FlexAttemptsExhaustedError) as info:
        client.send_request()
    assert send.call_count == 4
    assert info.value.ibkr_code == "1018"


@respx.mock
def test_rate_limit_code_then_success(client: IbkrFlexClient) -> None:
    respx.get(SEND_URL).mock(side_effect=[xml(rate_limited()), xml(send_success())])
    assert client.send_request() == REFERENCE_CODE


@respx.mock
@pytest.mark.parametrize(
    ("body", "code"),
    [(token_expired(), "ibkr_token_expired"), (token_invalid(), "ibkr_token_invalid")],
)
def test_expired_or_invalid_token_is_not_retried(
    client: IbkrFlexClient, body: bytes, code: str
) -> None:
    send = respx.get(SEND_URL).mock(return_value=xml(body))
    with pytest.raises(FlexTokenError) as info:
        client.send_request(from_date=FROM, to_date=TO)
    assert info.value.code == code
    assert not info.value.retryable
    assert send.call_count == 1


@respx.mock
def test_token_expired_during_get_statement(client: IbkrFlexClient) -> None:
    respx.get(SEND_URL).mock(return_value=xml(send_success()))
    respx.get(GET_URL).mock(side_effect=[xml(pending()), xml(token_expired())])
    with pytest.raises(FlexTokenError):
        client.fetch_statement(from_date=FROM, to_date=TO)


@respx.mock
def test_permanent_fault(client: IbkrFlexClient) -> None:
    send = respx.get(SEND_URL).mock(return_value=xml(query_invalid()))
    with pytest.raises(FlexPermanentError) as info:
        client.send_request()
    assert info.value.code == "ibkr_flex_query_invalid"
    assert send.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    ("body", "code"),
    [
        (MALFORMED, "ibkr_flex_malformed_response"),
        (b"<html><body>Login</body></html>", "ibkr_flex_unexpected_response"),
        (
            b'<!DOCTYPE x [<!ENTITY e "boom">]><FlexStatementResponse>&e;</FlexStatementResponse>',
            "ibkr_flex_forbidden_xml",
        ),
    ],
)
def test_malformed_or_unsafe_xml(client: IbkrFlexClient, body: bytes, code: str) -> None:
    respx.get(SEND_URL).mock(return_value=xml(body))
    with pytest.raises(FlexResponseError) as info:
        client.send_request()
    assert info.value.code == code


@respx.mock
def test_malformed_statement_xml(client: IbkrFlexClient) -> None:
    respx.get(SEND_URL).mock(return_value=xml(send_success()))
    respx.get(GET_URL).mock(return_value=xml(statements.malformed()))
    with pytest.raises(FlexResponseError) as info:
        client.fetch_statement(from_date=FROM, to_date=TO)
    assert info.value.code == "ibkr_flex_malformed_response"


@respx.mock
def test_redirect_is_refused(client: IbkrFlexClient) -> None:
    respx.get(SEND_URL).mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example.com/x"})
    )
    evil = respx.get("https://evil.example.com/x").mock(return_value=xml(send_success()))
    with pytest.raises(FlexPermanentError) as info:
        client.send_request()
    assert info.value.code == "ibkr_flex_redirect_refused"
    assert not evil.called


@respx.mock
def test_response_size_limit(fake_time: FakeTime) -> None:
    limiter = FlexRateLimiter(clock=fake_time.clock, sleep=fake_time.sleep)
    with IbkrFlexClient(
        CREDENTIALS, base_url=BASE_URL, allowed_hosts=HOSTS, max_bytes=100, limiter=limiter
    ) as small:
        respx.get(SEND_URL).mock(return_value=xml(send_success() + b" " * 200))
        with pytest.raises(FlexResponseError) as info:
            small.send_request()
    assert info.value.code == "ibkr_flex_response_too_large"


@pytest.mark.parametrize(
    "url",
    [
        "http://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
        "https://evil.example.com/AccountManagement/FlexWebService",
        "https://ndcdyn.interactivebrokers.com.evil.example.com/x",
        "https://ndcdyn.interactivebrokers.com/x?t=1",
    ],
)
def test_unpinned_base_url_is_rejected(url: str) -> None:
    with pytest.raises(FlexConfigError):
        IbkrFlexClient(CREDENTIALS, base_url=url, allowed_hosts=HOSTS)


def test_settings_reject_non_ibkr_hosts() -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, ibkr_flex_allowed_hosts="evil.example.com")  # type: ignore[call-arg]


# --------------------------------------------------------------------------- rate limiter


def test_rate_limiter_one_per_second_ten_per_minute(fake_time: FakeTime) -> None:
    limiter = FlexRateLimiter(clock=fake_time.clock, sleep=fake_time.sleep)
    stamps: list[float] = []
    for _ in range(12):
        limiter.acquire()
        stamps.append(fake_time.now)
    gaps = [b - a for a, b in itertools.pairwise(stamps)]
    assert all(g >= 1.0 for g in gaps)
    for i in range(len(stamps) - 10):
        assert stamps[i + 10] - stamps[i] >= 60.0  # never 11 in a rolling minute


# --------------------------------------------------------------------------- credentials


def _settings(**kwargs: object) -> Settings:
    return Settings(_env_file=None, env="test", **kwargs)  # type: ignore[arg-type,call-arg]


def test_credentials_from_file_preferred(tmp_path: Path) -> None:
    token_file = tmp_path / "flex.token"
    token_file.write_text(f"  {FAKE_TOKEN}\n", encoding="utf-8")
    creds = load_flex_credentials(
        _settings(
            ibkr_flex_token_file=token_file,
            ibkr_flex_token=SecretStr("OTHERSYNTHETICTOKEN"),
            ibkr_flex_query_id=SecretStr(FAKE_QUERY_ID),
        )
    )
    assert creds.token.get_secret_value() == FAKE_TOKEN
    assert FAKE_TOKEN not in repr(creds)


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"ibkr_flex_token": SecretStr(FAKE_TOKEN)},
        {"ibkr_flex_query_id": SecretStr(FAKE_QUERY_ID)},
        {"ibkr_flex_token": "", "ibkr_flex_query_id": FAKE_QUERY_ID},
        {"ibkr_flex_token_file": Path("does/not/exist.token"), "ibkr_flex_query_id": "1"},
    ],
)
def test_not_configured(kwargs: dict[str, object]) -> None:
    with pytest.raises(FlexNotConfiguredError):
        load_flex_credentials(_settings(**kwargs))


# --------------------------------------------------------------------------- redaction


def _run_all_scenarios(client: IbkrFlexClient) -> list[str]:
    messages: list[str] = []
    scenarios: list[tuple[list[httpx.Response | Exception], list[httpx.Response]]] = [
        ([xml(send_success())], [xml(pending()), xml(statements.success())]),
        ([xml(token_expired())], []),
        ([xml(MALFORMED)], []),
        ([httpx.ConnectError(f"connect to {SEND_URL}?t={FAKE_TOKEN}")] * 4, []),
        ([xml(send_success())], [xml(pending())] * 4),
        ([httpx.Response(302, headers={"Location": "https://evil.example.com"})], []),
    ]
    for send_side, get_side in scenarios:
        with respx.mock:
            respx.get(SEND_URL).mock(side_effect=send_side)
            respx.get(GET_URL).mock(side_effect=get_side or [xml(pending())])
            try:
                client.fetch_statement(from_date=FROM, to_date=TO)
            except Exception as exc:
                messages += [str(exc), repr(exc), repr(exc.__cause__), repr(exc.__context__)]
    return messages


def test_no_token_in_captured_logs_or_errors(
    client: IbkrFlexClient, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging("DEBUG", json_output=True)
    caplog.set_level(logging.DEBUG)
    try:
        messages = _run_all_scenarios(client)
    finally:
        configure_logging("WARNING", json_output=True)
    out = capsys.readouterr().out
    assert caplog.records, "expected the client/httpx to log"
    assert any(r.name == "httpx" for r in caplog.records)  # httpx logs full URLs...
    captured = caplog.text + "\n".join(json.dumps(r.__dict__, default=str) for r in caplog.records)
    for secret in (FAKE_TOKEN, FAKE_QUERY_ID, REFERENCE_CODE):
        assert secret not in captured  # ...but the query values are masked
        assert secret not in out
        assert all(secret not in m for m in messages)
    assert "t=[REDACTED]" in caplog.text
    assert repr(client) == "IbkrFlexClient(host='ndcdyn.interactivebrokers.com')"


def test_build_from_settings(tmp_path: Path) -> None:
    settings = _settings(
        ibkr_flex_token=SecretStr(FAKE_TOKEN), ibkr_flex_query_id=SecretStr(FAKE_QUERY_ID)
    )
    with build_flex_client(settings) as built:
        assert built.max_attempts == settings.ibkr_flex_max_attempts
    with pytest.raises(FlexNotConfiguredError):
        build_flex_client(_settings())
