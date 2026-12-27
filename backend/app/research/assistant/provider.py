"""Optional LLM provider adapter (disabled unless an API key AND explicit opt-in are set).

* :class:`LLMProvider` - the minimal protocol the assistant needs: one structured completion.
* :class:`AnthropicProvider` - Claude via the official ``anthropic`` SDK. One Messages request
  with structured JSON output, no tools, a request timeout, an SDK retry budget and an output
  token cap. The model only ever receives the public evidence packet.
* :func:`build_provider` - returns ``None`` unless ``research_llm_enabled`` is true and an
  ``anthropic_api_key`` is configured.

The SDK is imported lazily so the API starts (and tests run) without loading it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, SecretStr

from app.core.config import Settings

if TYPE_CHECKING:  # pragma: no cover
    import httpx2


class ProviderError(Exception):
    """A provider call failed; ``code`` is safe to show and log (no secrets, no payloads)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ProviderResponse:
    text: str | None
    stop_reason: str | None
    model_id: str
    input_tokens: int
    output_tokens: int


class LLMProvider(Protocol):
    model_id: str
    max_output_tokens: int

    def generate(
        self, *, system: str, user_content: str, output_model: type[BaseModel]
    ) -> ProviderResponse: ...


class AnthropicProvider:
    def __init__(
        self,
        api_key: SecretStr,
        *,
        model_id: str,
        timeout_seconds: float,
        max_retries: int,
        max_output_tokens: int,
        effort: str = "medium",
        http_client: httpx2.Client | None = None,
    ) -> None:
        import anthropic

        self.model_id = model_id
        self.max_output_tokens = max_output_tokens
        self._effort = effort
        self._anthropic = anthropic
        self._client = anthropic.Anthropic(
            api_key=api_key.get_secret_value(),
            timeout=timeout_seconds,
            max_retries=max_retries,
            http_client=http_client,
        )

    def generate(
        self, *, system: str, user_content: str, output_model: type[BaseModel]
    ) -> ProviderResponse:
        anthropic = self._anthropic
        # ``messages.parse`` would validate before the token usage can be read, so a rejected
        # answer would not count toward the daily budget. Only the schema is generated here.
        schema = anthropic.transform_schema(output_model.model_json_schema())
        output_config: Any = {
            "effort": self._effort,
            "format": {"type": "json_schema", "schema": schema},
        }
        try:
            message = self._client.messages.create(
                model=self.model_id,
                max_tokens=self.max_output_tokens,
                system=system,
                messages=[{"role": "user", "content": user_content}],
                output_config=output_config,
            )
        except anthropic.APITimeoutError:
            raise ProviderError("llm_timeout") from None
        except anthropic.AuthenticationError:
            raise ProviderError("llm_auth_failed") from None
        except anthropic.RateLimitError:
            raise ProviderError("llm_rate_limited") from None
        except anthropic.APIStatusError as exc:
            raise ProviderError(f"llm_http_{exc.status_code}") from None
        except anthropic.APIConnectionError:
            raise ProviderError("llm_unreachable") from None
        text = next((b.text for b in reversed(message.content) if b.type == "text"), None)
        return ProviderResponse(
            text=text,
            stop_reason=message.stop_reason,
            model_id=message.model or self.model_id,
            input_tokens=message.usage.input_tokens,
            output_tokens=message.usage.output_tokens,
        )


def llm_configured(settings: Settings) -> bool:
    return settings.research_llm_enabled and settings.anthropic_api_key is not None


def build_provider(settings: Settings) -> LLMProvider | None:
    if not llm_configured(settings) or settings.anthropic_api_key is None:
        return None
    return AnthropicProvider(
        settings.anthropic_api_key,
        model_id=settings.research_llm_model,
        timeout_seconds=settings.research_llm_timeout_seconds,
        max_retries=settings.research_llm_max_retries,
        max_output_tokens=settings.research_llm_max_output_tokens,
        effort=settings.research_llm_effort,
    )
