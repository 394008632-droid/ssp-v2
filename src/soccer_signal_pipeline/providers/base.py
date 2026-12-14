"""Abstract LLM provider: the only place allowed to talk to a model SDK."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Final

from .._compat import logger, run_with_retry
from ..config import ProviderCfg, resolve_api_key
from ..errors import (
    ProviderAuthError,
    ProviderError,
    ProviderGeoBlocked,
    ProviderTimeout,
    ProviderTransient,
)

# --- constants that bound retry behaviour (not business thresholds) ---------
INITIAL_BACKOFF_SEC: Final[float] = 0.5
MAX_BACKOFF_SEC: Final[float] = 8.0
RETRYABLE_STATUS: Final[frozenset[int]] = frozenset({408, 409, 429})
# Output budget for one agent answer: every agent returns a short JSON document.
MAX_OUTPUT_TOKENS: Final[int] = 4096


def is_retryable_status(status: int) -> bool:
    """Return True for HTTP status codes worth retrying (timeouts, 429, 5xx)."""
    return status in RETRYABLE_STATUS or status >= 500


class LLMProvider(ABC):
    """Base class for every model backend.

    Subclasses implement :meth:`_raw_chat` exactly once. Retries, timeouts and
    error normalisation live in :meth:`chat` so no agent ever re-implements them.
    """

    name: str = "provider"

    def __init__(self, cfg: ProviderCfg, *, timeout_sec: float, retries: int) -> None:
        """Store the provider config, call timeout and max attempts."""
        self.cfg = cfg
        self.timeout_sec = cfg.timeout_sec or timeout_sec
        self.retries = max(1, int(retries))
        self.model = cfg.model
        self.base_url = cfg.base_url
        self.api_key = resolve_api_key(cfg)

    # -- public API ---------------------------------------------------------
    def chat(self, system: str, user: str, json_mode: bool = False) -> str:
        """Send one chat request and return the raw assistant text.

        Args:
            system: System prompt (persona and rules).
            user: User prompt (match facts and requested JSON shape).
            json_mode: Ask the backend for a JSON-only response when supported.

        Returns:
            The assistant message text, stripped of surrounding whitespace.

        Raises:
            ProviderAuthError: Missing or rejected credentials (never retried).
            ProviderTimeout: Every attempt timed out.
            ProviderTransient: Upstream stayed unavailable after retries.
            ProviderError: Any other provider failure.
        """
        if not self.api_key:
            raise ProviderAuthError(
                f"missing API key: set environment variable {self.cfg.api_key_env}",
                provider=self.name,
            )
        try:
            text = run_with_retry(
                lambda: self._raw_chat(system, user, json_mode),
                attempts=self.retries,
                retry_on=(ProviderTimeout, ProviderTransient),
                initial_delay=INITIAL_BACKOFF_SEC,
                max_delay=MAX_BACKOFF_SEC,
            )
        except ProviderError:
            raise
        except Exception as exc:  # SDK-specific, non-retryable
            raise ProviderError(f"unexpected error: {exc}", provider=self.name) from exc
        if not text.strip():
            text = self._retry_without_reasoning(system, user, json_mode)
        if not text.strip():
            text = self._retry_fallback_model(system, user, json_mode)
        if not text.strip():
            raise ProviderError(self._empty_hint(), provider=self.name)
        return text.strip()

    # -- subclass hook ------------------------------------------------------
    @abstractmethod
    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        """Perform exactly one HTTP call and return the assistant text."""

    # -- helpers for subclasses --------------------------------------------
    def _raise_for_status(self, status: int, body: str) -> None:
        """Translate an HTTP status into the project's provider exceptions."""
        if status < 400:
            return
        snippet = body[:300].replace("\n", " ")
        if status == 403 and _is_geo_blocked(body):
            raise ProviderGeoBlocked(
                f"model {self.model!r} is blocked in your region; pick a different model id "
                f"(run `python -m soccer_signal_pipeline list-models` to see reachable ones). "
                f"Upstream said: {snippet}",
                provider=self.name,
                status=status,
            )
        if status in {401, 403}:
            raise ProviderAuthError(
                f"HTTP {status}: credentials rejected ({snippet})",
                provider=self.name,
                status=status,
            )
        if is_retryable_status(status):
            raise ProviderTransient(
                f"HTTP {status}: {snippet}", provider=self.name, status=status, attempts=1
            )
        raise ProviderError(f"HTTP {status}: {snippet}", provider=self.name, status=status)

    def _timeout(self, detail: str = "") -> ProviderTimeout:
        """Build a timeout error carrying the configured limit."""
        suffix = f" ({detail})" if detail else ""
        return ProviderTimeout(
            f"timed out after {self.timeout_sec:.1f}s{suffix}", provider=self.name
        )

    def _retry_without_reasoning(self, system: str, user: str, json_mode: bool) -> str:
        """Retry once with reasoning disabled when the hidden budget ate the answer.

        Observed live: ``deepseek/deepseek-v4.1-flash`` returned an empty completion
        with reasoning on, losing a whole match. Reasoning tokens are billed against
        the output budget, so a chatty model can spend all of it before writing a
        single visible character. Dropping the switch for one call recovers it.
        """
        reasoning = getattr(self.cfg, "reasoning", None)
        if reasoning is None or not reasoning.enabled:
            return ""
        logger.bind(provider=self.name).warning(
            "{} returned no visible content with reasoning on; retrying without it",
            self.model,
        )
        original = self.cfg
        try:
            self.cfg = original.model_copy(
                update={"reasoning": original.reasoning.model_copy(update={"enabled": False})}
            )
            return self._raw_chat(system, user, json_mode)
        except ProviderError:
            return ""
        finally:
            self.cfg = original


    def _retry_fallback_model(self, system: str, user: str, json_mode: bool) -> str:
        """Try ``fallback_model`` once when the primary answered with nothing.

        An empty body is not an exception, so the provider's own fallback path
        (which only catches errors) never fires. Observed live: one match aborted
        because the stats model returned an empty completion.
        """
        backup = getattr(self, "fallback_model", None) or getattr(
            self.cfg, "fallback_model", None
        )
        if not backup or backup == self.model:
            return ""
        logger.bind(provider=self.name).warning(
            "{} returned nothing; retrying with {}", self.model, backup
        )
        original = self.model
        try:
            self.model = str(backup)
            return self._raw_chat(system, user, json_mode)
        except ProviderError:
            return ""
        finally:
            self.model = original

    def _empty_hint(self) -> str:
        """Explain an empty answer, naming the usual cause when reasoning is on.

        Reasoning models spend the token budget on hidden chain-of-thought first;
        if the budget runs out, the visible content is empty. That reads as a
        mysterious failure unless the message says so.
        """
        if getattr(self.cfg, "reasoning", None) is not None and self.cfg.reasoning.enabled:
            return (
                f"empty response from {self.model!r} with reasoning enabled - the token "
                "budget was likely consumed by hidden reasoning. Set simulate.reasoning "
                "for this agent to {enabled: false} or use a non-thinking model id"
            )
        return f"empty response from {self.model!r}"

    def __repr__(self) -> str:
        """Debug representation without leaking the key."""
        return f"{type(self).__name__}(name={self.name!r}, model={self.model!r})"


__all__ = ["LLMProvider", "is_retryable_status"]


def _is_geo_blocked(body: str) -> bool:
    """True when an upstream 403 body indicates a region restriction."""
    lowered = body.lower()
    return "region" in lowered or "geo" in lowered or "country" in lowered

