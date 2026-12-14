"""OpenRouter provider.

OpenRouter exposes one OpenAI-compatible endpoint that fronts many models, which
makes it the cheapest way to run all four agents from a single credit balance.

Two quirks are handled here:

* a model id is ``vendor/model`` and may carry a ``:free`` suffix;
* when the requested model is unavailable the gateway may answer 4xx/5xx - we
  retry once with ``openrouter.fallback_model`` before giving up.
"""

from __future__ import annotations

from typing import Any

from .._compat import logger
from ..errors import (
    ProviderError,
    ProviderGeoBlocked,
    ProviderTransient,
    ProviderUnreachable,
)
from .openai_compat import OpenAICompatProvider

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
FREE_SUFFIX = ":free"


def is_free_model(model: str) -> bool:
    """True when a model id is one of OpenRouter's free-tier routes."""
    return model.endswith(FREE_SUFFIX)


class OpenRouterProvider(OpenAICompatProvider):
    """Chat completions through OpenRouter, with an optional model fallback."""

    def __init__(
        self,
        name: str,
        cfg: Any,
        *,
        timeout_sec: float,
        retries: int,
        fallback_model: str | None = None,
    ) -> None:
        """Store the logical name, default base URL and the optional fallback model."""
        super().__init__(name, cfg, timeout_sec=timeout_sec, retries=retries)
        self.name = name
        # OpenRouter defaults thinking-on for reasoning-capable models when the
        # field is absent, so "reasoning off" must be stated explicitly.
        self.send_reasoning_always = True
        self.base_url = self.base_url or DEFAULT_BASE_URL
        self.fallback_model = fallback_model
        if is_free_model(self.model):
            logger.bind(provider=name).info(
                "using free-tier model {!r}: expect rate limits and looser JSON compliance",
                self.model,
            )

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        """Call the requested model, falling back once on gateway failure or geo-block.

        A geo-block never clears, so it is not retried. A connection failure may be
        momentary, so the fallback attempt is surfaced as ``ProviderTransient``,
        letting ``LLMProvider.chat`` spend its remaining retries on the backup.
        """
        try:
            return self._attempt(system, user, json_mode)
        except ProviderGeoBlocked as exc:
            return self._handle_geo_block(exc, system, user, json_mode)
        except ProviderUnreachable as exc:
            return self._handle_unreachable(exc, system, user, json_mode)
        except ProviderTransient as exc:
            if not self.fallback_model or self.fallback_model == self.model:
                raise
            return self._switch_and_retry(exc, system, user, json_mode)
        except ProviderError as exc:
            if "bad request" not in str(exc).lower():
                raise
            logger.bind(provider=self.name).error(
                "request rejected by OpenRouter: {} - check the model id in config/default.yaml",
                exc,
            )
            raise

    def _handle_geo_block(
        self, exc: ProviderGeoBlocked, system: str, user: str, json_mode: bool
    ) -> str:
        """Try the fallback model once; a geo-block never clears on its own."""
        if not self.fallback_model or self.fallback_model == self.model:
            raise ProviderGeoBlocked(
                f"{exc}. No usable fallback_model is set either; edit "
                f"simulate.models / providers.openrouter in config/default.yaml",
                provider=self.name,
                status=exc.status,
            ) from None
        return self._switch_and_retry(exc, system, user, json_mode)

    def _handle_unreachable(
        self, exc: ProviderUnreachable, system: str, user: str, json_mode: bool
    ) -> str:
        """Try the fallback; if that is also unreachable, make the error retryable."""
        if not self.fallback_model or self.fallback_model == self.model:
            raise
        try:
            return self._switch_and_retry(exc, system, user, json_mode)
        except ProviderUnreachable as backup_exc:
            raise ProviderTransient(
                f"both {self.model!r} and {self.fallback_model!r} are unreachable "
                f"({backup_exc})",
                provider=self.name,
            ) from backup_exc

    def _switch_and_retry(
        self, cause: ProviderError, system: str, user: str, json_mode: bool
    ) -> str:
        """Retry once on ``fallback_model``, restoring the configured model afterwards."""
        logger.bind(provider=self.name).warning(
            "model {!r} unusable ({}); retrying with {!r}",
            self.model,
            cause,
            self.fallback_model,
        )
        original = self.model
        self.model = str(self.fallback_model)
        try:
            return self._attempt(system, user, json_mode)
        finally:
            self.model = original

    def _attempt(self, system: str, user: str, json_mode: bool) -> str:
        """One HTTP attempt (overridable in tests)."""
        return super()._raw_chat(system, user, json_mode)


class OpenRouterModelRouter:
    """Re-point existing OpenRouter providers at per-agent models.

    ``--simulate`` wants one real model per agent (mirroring Gemini/Grok/Claude/
    DeepSeek) without changing which provider the pipeline talks to.
    """

    def __init__(self, models: dict[str, str]) -> None:
        """Store the ``{provider_name: model_id}`` overrides."""
        self.models = models

    def apply(self, providers: dict[str, Any]) -> dict[str, Any]:
        """Set ``.model`` on every matching provider and return the mapping."""
        for name, model in self.models.items():
            provider = providers.get(name)
            if provider is None:
                continue
            logger.bind(provider=name).info("model override -> {}", model)
            provider.model = model
        return providers


__all__ = [
    "DEFAULT_BASE_URL",
    "OpenRouterModelRouter",
    "OpenRouterProvider",
    "is_free_model",
]
