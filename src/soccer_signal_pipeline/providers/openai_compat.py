"""OpenAI-compatible provider: DeepSeek, Grok (xAI) and ChatGPT all speak this API."""

from __future__ import annotations

from typing import Any

from .._compat import logger
from ..errors import (
    ProviderAuthError,
    ProviderError,
    ProviderGeoBlocked,
    ProviderTransient,
    ProviderUnreachable,
)
from .base import LLMProvider

DEFAULT_BASE_URLS: dict[str, str] = {
    "deepseek": "https://api.deepseek.com",
    "grok": "https://api.x.ai/v1",
    "chatgpt": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}


class OpenAICompatProvider(LLMProvider):
    """Chat completions against any OpenAI-compatible endpoint."""

    # OpenRouter only: always send the reasoning switch, even when disabled.
    # Subclasses that talk to a gateway whose default is thinking-on set this.
    send_reasoning_always: bool = False

    def __init__(
        self,
        name: str,
        cfg: Any,
        *,
        timeout_sec: float,
        retries: int,
    ) -> None:
        """Store the logical provider name and its default base URL."""
        super().__init__(cfg, timeout_sec=timeout_sec, retries=retries)
        self.name = name
        self.base_url = self.base_url or DEFAULT_BASE_URLS.get(name)
        if not self.base_url:
            raise ProviderError(
                "base_url is required for an OpenAI-compatible provider", provider=name
            )

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        """Perform one ``/chat/completions`` call via the official SDK."""
        try:
            from openai import OpenAI  # type: ignore[import-not-found]
        except ModuleNotFoundError as exc:  # pragma: no cover - dependency present normally
            raise ProviderError(
                "the 'openai' package is not installed; run `pip install -e .`",
                provider=self.name,
            ) from exc

        client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout_sec,
            max_retries=0,  # retries are owned by LLMProvider.chat
            default_headers=dict(self.cfg.extra_headers) or None,
        )
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if self.cfg.max_tokens:
            payload["max_tokens"] = self.cfg.max_tokens
        if self.cfg.reasoning.enabled or self.send_reasoning_always:
            # The OpenAI SDK rejects unknown top-level kwargs; gateways such as
            # OpenRouter read extra fields from ``extra_body``. When the switch is
            # off we still send it on gateways that default to thinking-on:
            # omitting it left the default in force, and for
            # deepseek-v4.1-flash-1017 that default ate the stats agent's whole
            # 2048-token budget in hidden reasoning and returned an empty answer.
            payload["extra_body"] = {"reasoning": self.cfg.reasoning.as_request_field()}
        return _complete(client, payload, self)

    def _retry_without_json_mode(self, client: Any, payload: dict[str, Any]) -> str:
        """Some gateways reject ``response_format``; retry once without it."""
        logger.bind(provider=self.name).debug("json mode unsupported, retrying without it")
        return _complete(client, {k: v for k, v in payload.items() if k != "response_format"}, self)

def _openai_exceptions() -> Any:
    """Import the SDK exception classes once per call (it is a hard dependency)."""
    try:
        import openai  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:  # pragma: no cover - dependency present normally
        raise ProviderError(
            "the 'openai' package is not installed; run `pip install -e .`",
            provider="openai",
        ) from exc
    return openai


def _complete(client: Any, payload: dict[str, Any], provider: LLMProvider) -> str:
    """Call the endpoint once and map SDK exceptions onto the project's hierarchy."""
    sdk = _openai_exceptions()
    try:
        completion = client.chat.completions.create(**payload)
    except sdk.APITimeoutError as exc:
        raise provider._timeout() from exc
    except sdk.AuthenticationError as exc:
        raise ProviderAuthError(
            f"credentials rejected: {exc}", provider=provider.name, status=401
        ) from exc
    except sdk.RateLimitError as exc:
        raise ProviderTransient(f"rate limited: {exc}", provider=provider.name, status=429) from exc
    except sdk.APIConnectionError as exc:
        # A refused connection is a dead route, not a slow one: raise it as fatal
        # for this model so a gateway fallback triggers at once instead of burning
        # the full timeout again on every retry.
        raise ProviderUnreachable(f"connection error: {exc}", provider=provider.name) from exc
    except sdk.BadRequestError as exc:
        if "response_format" in str(exc) and "response_format" in payload:
            assert isinstance(provider, OpenAICompatProvider)
            return provider._retry_without_json_mode(client, payload)
        raise ProviderError(f"bad request: {exc}", provider=provider.name, status=400) from exc
    except Exception as exc:  # PermissionDeniedError and other status-narrowed errors
        status = getattr(exc, "status_code", None)
        if status is not None:
            provider._raise_for_status(int(status), str(exc))
        raise ProviderError(f"request failed: {exc}", provider=provider.name) from exc
    choice = completion.choices[0] if completion.choices else None
    return (choice.message.content or "") if choice else ""


__all__ = ["DEFAULT_BASE_URLS", "OpenAICompatProvider"]
