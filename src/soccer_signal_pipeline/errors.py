"""Single exception family so the pipeline can tell a degradable step from a fatal one."""

from __future__ import annotations


class PipelineError(Exception):
    """Base class for every error raised by this package."""


class ConfigError(PipelineError):
    """Invalid configuration: bad YAML, missing thresholds, unknown provider."""


class ProviderError(PipelineError):
    """An LLM provider call failed.

    Attributes:
        provider: Logical provider name (``gemini``, ``claude``, ...).
        status: HTTP status code when one was received, else ``None``.
        attempts: How many attempts were made before giving up.
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        status: int | None = None,
        attempts: int = 1,
    ) -> None:
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.status = status
        self.attempts = attempts


class ProviderTimeout(ProviderError):
    """The provider did not answer within the configured timeout."""


class ProviderTransient(ProviderError):
    """A retryable upstream failure: HTTP 429 or 5xx."""


class ProviderAuthError(ProviderError):
    """Missing or rejected credentials; retrying will not help."""


class ProviderGeoBlocked(ProviderError):
    """The model is not served to this region (HTTP 403); switch to another model id."""


class ProviderUnreachable(ProviderError):
    """The endpoint refused the connection; fail over immediately instead of retrying."""


class AgentOutputError(PipelineError):
    """The agent's answer was not valid JSON for the requested schema."""


class MarketUnavailable(PipelineError):
    """Polymarket has no usable order book for the requested outcome."""


class PipelineAborted(PipelineError):
    """A fatal failure that must not produce a signal file."""
