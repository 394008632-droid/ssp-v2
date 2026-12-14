"""Provider contract: retries, timeouts, auth failures and the chat() boundary."""

from __future__ import annotations

import pytest

from soccer_signal_pipeline.config import ProviderCfg
from soccer_signal_pipeline.errors import ProviderAuthError, ProviderError, ProviderTimeout, ProviderTransient
from soccer_signal_pipeline.providers.base import LLMProvider
from soccer_signal_pipeline.providers.factory import FixtureProvider, build_provider


class _Flaky(LLMProvider):
    """Provider whose first ``failures`` calls raise ``error``."""

    name = "flaky"

    def __init__(self, error: BaseException, failures: int, *, retries: int = 3) -> None:
        cfg = ProviderCfg(api_key_env="FLAKY_KEY", model="m", base_url=None)
        super().__init__(cfg, timeout_sec=5, retries=retries)
        self.api_key = "test"
        self.error = error
        self.failures = failures
        self.calls = 0

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return '{"ok": true}'


def test_transient_error_is_retried_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retryable failure is retried and the successful answer is returned."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    provider = _Flaky(ProviderTransient("boom", provider="flaky"), failures=2, retries=3)
    assert provider.chat("s", "u") == '{"ok": true}'
    assert provider.calls == 3


def test_retries_are_bounded_by_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exhausting ``runtime.retries`` attempts raises the underlying error."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    provider = _Flaky(ProviderTimeout("slow", provider="flaky"), failures=99, retries=2)
    with pytest.raises(ProviderTimeout):
        provider.chat("s", "u")
    assert provider.calls == 2


def test_auth_error_is_not_retried() -> None:
    """Bad credentials fail immediately - retrying cannot help."""
    provider = _Flaky(ProviderAuthError("bad", provider="flaky"), failures=99, retries=3)
    with pytest.raises(ProviderAuthError):
        provider.chat("s", "u")
    assert provider.calls == 1


def test_missing_key_raises_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an API key no request is attempted."""
    monkeypatch.delenv("FLAKY_KEY", raising=False)
    provider = _Flaky(ProviderTransient("x", provider="flaky"), failures=0)
    provider.api_key = None
    with pytest.raises(ProviderAuthError):
        provider.chat("s", "u")
    assert provider.calls == 0


def test_empty_answer_is_an_error() -> None:
    """An empty completion is rejected rather than parsed downstream."""
    provider = _Flaky(ProviderTransient("x", provider="flaky"), failures=0)
    provider._raw_chat = lambda *a, **k: "   "  # type: ignore[method-assign]
    with pytest.raises(ProviderError):
        provider.chat("s", "u")


def test_unexpected_error_is_wrapped() -> None:
    """SDK errors outside the known hierarchy become ProviderError."""
    provider = _Flaky(ValueError("weird"), failures=99, retries=1)
    with pytest.raises(ProviderError):
        provider.chat("s", "u")


def test_status_mapping() -> None:
    """HTTP statuses map onto the right exception classes."""
    provider = _Flaky(ProviderTransient("x", provider="flaky"), failures=0)
    with pytest.raises(ProviderAuthError):
        provider._raise_for_status(401, "nope")
    with pytest.raises(ProviderTransient):
        provider._raise_for_status(503, "down")
    with pytest.raises(ProviderTransient):
        provider._raise_for_status(429, "slow down")
    with pytest.raises(ProviderError):
        provider._raise_for_status(404, "missing")


def test_fixture_provider_repeats_last_response() -> None:
    """Dry-run fixtures advance through responses and then repeat the last."""
    provider = FixtureProvider("gemini", ['{"a": 1}', '{"a": 2}'])
    assert provider.chat("s", "u") == '{"a": 1}'
    assert provider.chat("s", "u") == '{"a": 2}'
    assert provider.chat("s", "u") == '{"a": 2}'


def test_build_provider_unknown_name(settings) -> None:  # type: ignore[no-untyped-def]
    """Unknown provider names are a configuration error."""
    from soccer_signal_pipeline.errors import ConfigError

    with pytest.raises(ConfigError):
        build_provider("nope", settings)


def test_build_provider_returns_expected_classes(settings) -> None:  # type: ignore[no-untyped-def]
    """Each configured name builds the matching implementation."""
    from soccer_signal_pipeline.providers.anthropic_provider import AnthropicProvider
    from soccer_signal_pipeline.providers.gemini_provider import GeminiProvider
    from soccer_signal_pipeline.providers.openai_compat import OpenAICompatProvider

    assert isinstance(build_provider("gemini", settings), GeminiProvider)
    assert isinstance(build_provider("claude", settings), AnthropicProvider)
    assert isinstance(build_provider("deepseek", settings), OpenAICompatProvider)
    assert build_provider("grok", settings).base_url == "https://api.x.ai/v1"
