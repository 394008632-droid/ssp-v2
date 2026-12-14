"""Anthropic (Claude) provider."""

from __future__ import annotations

from typing import Any

from ..errors import ProviderAuthError, ProviderError, ProviderTransient
from .base import MAX_OUTPUT_TOKENS, LLMProvider

DEFAULT_BASE_URL = "https://api.anthropic.com"
JSON_INSTRUCTION = (
    "\n\nRespond with a single JSON object and nothing else. "
    "No markdown fences, no commentary before or after."
)


class AnthropicProvider(LLMProvider):
    """Messages API against Anthropic (or a compatible gateway)."""

    def __init__(self, name: str, cfg: Any, *, timeout_sec: float, retries: int) -> None:
        """Store the logical provider name and apply the default base URL."""
        super().__init__(cfg, timeout_sec=timeout_sec, retries=retries)
        self.name = name
        self.base_url = self.base_url or DEFAULT_BASE_URL

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        """Perform one ``/v1/messages`` call via the official SDK."""
        try:
            import anthropic  # type: ignore[import-not-found]
        except ModuleNotFoundError as exc:  # pragma: no cover - dependency present normally
            raise ProviderError(
                "the 'anthropic' package is not installed; run `pip install -e .`",
                provider=self.name,
            ) from exc

        client = anthropic.Anthropic(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout_sec,
            max_retries=0,  # retries are owned by LLMProvider.chat
        )
        system_prompt = system + JSON_INSTRUCTION if json_mode else system
        try:
            message = client.messages.create(
                model=self.model,
                max_tokens=MAX_OUTPUT_TOKENS,
                system=system_prompt,
                messages=[{"role": "user", "content": user}],
            )
        except anthropic.APITimeoutError as exc:
            raise self._timeout() from exc
        except anthropic.AuthenticationError as exc:
            raise ProviderAuthError(
                f"credentials rejected: {exc}", provider=self.name, status=401
            ) from exc
        except anthropic.RateLimitError as exc:
            raise ProviderTransient(f"rate limited: {exc}", provider=self.name, status=429) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderTransient(f"connection error: {exc}", provider=self.name) from exc
        except anthropic.APIStatusError as exc:
            self._raise_for_status(exc.status_code, str(exc))
            raise ProviderError(str(exc), provider=self.name, status=exc.status_code) from exc
        return "".join(
            block.text for block in message.content if getattr(block, "type", "") == "text"
        )


__all__ = ["AnthropicProvider"]
