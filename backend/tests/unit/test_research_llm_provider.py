"""The optional Anthropic provider: disabled by default, strict request shape, mocked HTTP.

No network: the SDK's HTTP client gets an ``httpx2.MockTransport``. The key is synthetic.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from app.research.assistant.provider import (
    AnthropicProvider,
    ProviderError,
    build_provider,
    llm_configured,
)
from app.research.assistant.schemas import MAX_LIMITATION_CHARS, ModelAnswer
from tests.support.api import make_settings

FAKE_KEY = "sk-ant-synthetic-test-key-000000"


def test_provider_disabled_without_key_and_explicit_opt_in() -> None:
    assert build_provider(make_settings()) is None
    assert build_provider(make_settings(anthropic_api_key=SecretStr(FAKE_KEY))) is None
    assert build_provider(make_settings(research_llm_enabled=True)) is None
    assert build_provider(make_settings(research_llm_enabled=True, anthropic_api_key="  ")) is None
    assert not llm_configured(make_settings(research_llm_enabled=True))
    settings = make_settings(research_llm_enabled=True, anthropic_api_key=SecretStr(FAKE_KEY))
    assert llm_configured(settings)
    provider = build_provider(settings)
    assert isinstance(provider, AnthropicProvider)
    assert provider.model_id == "claude-sonnet-5-5"
    assert FAKE_KEY not in repr(settings)


def _message(text: str, stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "id": "msg_synthetic",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 321, "output_tokens": 45},
    }


def _provider(handler: Any, **kw: Any) -> AnthropicProvider:
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    return AnthropicProvider(
        SecretStr(FAKE_KEY),
        model_id=kw.pop("model_id", "claude-sonnet-5-5"),
        timeout_seconds=5,
        max_retries=kw.pop("max_retries", 0),
        max_output_tokens=1234,
        http_client=client,
        **kw,
    )


def test_request_shape_is_one_structured_call_without_tools() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=_message('{"claims": []}'))

    result = _provider(handler).generate(
        system="SYSTEM", user_content="PUBLIC EVIDENCE", output_model=ModelAnswer
    )
    assert (result.text, result.stop_reason) == ('{"claims": []}', "end_turn")
    assert (result.input_tokens, result.output_tokens) == (321, 45)

    (request,) = seen
    assert request.url.host == "api.anthropic.com" and request.url.path == "/v1/messages"
    # The key travels only as a credential header (SDK 2.x: bearer), never in the body.
    auth = request.headers.get("authorization") or request.headers.get("x-api-key", "")
    assert FAKE_KEY in auth
    body = json.loads(request.content)
    assert body["model"] == "claude-sonnet-5-5"
    assert body["max_tokens"] == 1234
    assert body["system"] == "SYSTEM"
    assert body["messages"] == [{"role": "user", "content": "PUBLIC EVIDENCE"}]
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert "tools" not in body and "tool_choice" not in body and "mcp_servers" not in body
    assert FAKE_KEY not in request.content.decode()


def _sent_schema() -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json=_message('{"claims": []}'))

    _provider(handler).generate(system="s", user_content="u", output_model=ModelAnswer)
    schema: dict[str, Any] = seen[0]["output_config"]["format"]["schema"]
    return schema


def test_sent_schema_states_the_limits_validation_enforces() -> None:
    answer = _sent_schema()
    claim = answer["$defs"]["ModelClaim"]
    assert answer["properties"]["claims"]["items"] == {"$ref": "#/$defs/ModelClaim"}

    # Unsupported limits reach the model as text in the descriptions.
    assert "maxItems: 10" in answer["properties"]["claims"]["description"]
    limitations = answer["properties"]["limitations"]
    assert "maxItems: 10" in limitations["description"]
    assert f"maxLength: {MAX_LIMITATION_CHARS}" in limitations["items"]["description"]
    assert "maxLength: 600" in claim["properties"]["text"]["description"]
    assert claim["properties"]["source_ids"]["minItems"] == 1
    assert "maxItems: 8" in claim["properties"]["source_ids"]["description"]
    assert "maxItems: 8" in claim["properties"]["calculation_ids"]["description"]

    as_of = answer["properties"]["as_of_date"]["anyOf"]
    assert as_of == [{"type": "string", "format": "date"}, {"type": "null"}]


def test_sent_schema_requires_every_field_and_forbids_extras() -> None:
    answer = _sent_schema()
    for schema in (answer, answer["$defs"]["ModelClaim"]):
        assert sorted(schema["required"]) == sorted(schema["properties"])
        assert schema["additionalProperties"] is False


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "llm_auth_failed"), (429, "llm_rate_limited"), (500, "llm_http_500")],
)
def test_http_errors_become_safe_codes(status: int, code: str) -> None:
    calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(
            status, json={"type": "error", "error": {"type": "x", "message": "synthetic"}}
        )

    with pytest.raises(ProviderError) as info:
        _provider(handler).generate(system="s", user_content="u", output_model=ModelAnswer)
    assert info.value.code == code
    assert calls == 1  # max_retries=0: no retries beyond the budget


def test_timeout_and_connection_errors() -> None:
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("synthetic timeout", request=request)

    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("synthetic", request=request)

    for handler, code in ((timeout, "llm_timeout"), (unreachable, "llm_unreachable")):
        with pytest.raises(ProviderError) as info:
            _provider(handler).generate(system="s", user_content="u", output_model=ModelAnswer)
        assert info.value.code == code


def test_retry_budget_is_respected() -> None:
    calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx2.Response(529, json={"type": "error", "error": {"type": "overloaded"}})
        return httpx2.Response(200, json=_message('{"claims": []}'))

    provider = _provider(handler, max_retries=1)
    result = provider.generate(system="s", user_content="u", output_model=ModelAnswer)
    assert calls == 2 and result.text == '{"claims": []}'
