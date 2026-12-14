"""Google Gemini provider built on the ``google-genai`` SDK."""

from __future__ import annotations

from typing import Any

from ..errors import ProviderAuthError, ProviderError, ProviderTransient
from .base import MAX_OUTPUT_TOKENS, LLMProvider

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"


class GeminiProvider(LLMProvider):
    """Gemini generateContent with system instruction and JSON mime type."""

    def __init__(self, name: str, cfg: Any, *, timeout_sec: float, retries: int) -> None:
        """Store the logical provider name and default base URL."""
        super().__init__(cfg, timeout_sec=timeout_sec, retries=retries)
        self.name = name
        self.base_url = self.base_url or DEFAULT_BASE_URL

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        """Perform one ``generate_content`` call via the official SDK."""
        try:
            from google import genai  # type: ignore[import-not-found]
            from google.genai import errors as genai_errors  # type: ignore[import-not-found]
        except ModuleNotFoundError as exc:  # pragma: no cover - dependency present normally
            raise ProviderError(
                "the 'google-genai' package is not installed; run `pip install -e .`",
                provider=self.name,
            ) from exc

        client = genai.Client(
            api_key=self.api_key,
            http_options={"base_url": self.base_url, "timeout": int(self.timeout_sec * 1000)},
        )
        config: dict[str, Any] = {
            "system_instruction": system,
            "max_output_tokens": MAX_OUTPUT_TOKENS,
        }
        if json_mode:
            config["response_mime_type"] = "application/json"
        try:
            response = client.models.generate_content(
                model=self.model, contents=user, config=config
            )
        except genai_errors.APIError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            if status in {401, 403}:
                raise ProviderAuthError(
                    f"credentials rejected: {exc}", provider=self.name, status=status
                ) from exc
            if status == 0 or status == 429 or status >= 500:
                raise ProviderTransient(str(exc), provider=self.name, status=status or None) from exc
            raise ProviderError(str(exc), provider=self.name, status=status) from exc
        except TimeoutError as exc:
            raise self._timeout() from exc
        return getattr(response, "text", "") or ""


__all__ = ["GeminiProvider"]
