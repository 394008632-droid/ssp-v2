"""OpenRouter provider and --simulate wiring."""

from __future__ import annotations

import pytest

from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.errors import ConfigError, ProviderTransient
from soccer_signal_pipeline.pipeline import build_mode_providers
from soccer_signal_pipeline.providers.factory import build_provider, build_simulate_providers
from soccer_signal_pipeline.providers.openrouter_provider import (
    DEFAULT_BASE_URL,
    OpenRouterModelRouter,
    OpenRouterProvider,
    is_free_model,
)


def test_openrouter_is_openai_compatible(settings: Settings) -> None:
    """The provider exposes the OpenRouter base URL and model from config."""
    provider = build_provider("openrouter", settings)
    assert isinstance(provider, OpenRouterProvider)
    assert provider.base_url == DEFAULT_BASE_URL
    assert provider.model == settings.providers["openrouter"].model
    assert provider.cfg.extra_headers.get("X-Title") == "soccer-signal-pipeline"


def test_free_model_detection() -> None:
    """The ``:free`` suffix marks a zero-cost route."""
    assert is_free_model("meta-llama/llama-3.3-70b-instruct:free")
    assert not is_free_model("anthropic/claude-sonnet-4.5")


def test_config_without_openrouter_still_valid(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """OpenRouter is optional: a config that omits it stays valid."""
    from soccer_signal_pipeline.config import load_settings

    settings = load_settings(load_env_file=False)
    payload = settings.model_dump()
    payload["providers"].pop("openrouter")
    relaxed = Settings.model_validate(payload)
    assert "openrouter" not in relaxed.providers
    with pytest.raises(ConfigError):
        relaxed.require("openrouter")


def test_simulate_requires_the_gateway_key(settings: Settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Without a key the simulate builder refuses with a clear message."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="OPENROUTER_API_KEY"):
        build_simulate_providers(settings)


def test_simulate_builds_one_model_per_role(settings: Settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Each analyst role gets its own provider instance and model id."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    providers = build_simulate_providers(settings)
    for agent in ("stats", "injury", "tactics", "verify"):
        provider = providers[agent]
        assert isinstance(provider, OpenRouterProvider)
        assert provider.model == settings.simulate.model_for(agent, "fallback")
    assert providers["stats"] is not providers["tactics"]
    assert providers["stats"].api_key == "sk-or-v1-test"


def test_simulate_models_fall_back_to_provider_default(settings: Settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """An empty or missing per-agent entry uses the provider's configured model."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    trimmed = settings.model_copy(
        update={"simulate": settings.simulate.model_copy(update={"models": {"stats": ""}})}
    )
    providers = build_simulate_providers(trimmed)
    assert providers["stats"].model == settings.providers["openrouter"].model


def test_mode_providers_routing(settings: Settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Each run mode builds the right provider set."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    dry = build_mode_providers(settings, "dry_run")
    assert dry["gemini"].name == "gemini"
    sim = build_mode_providers(settings, "simulate")
    assert isinstance(sim["tactics"], OpenRouterProvider)
    live = build_mode_providers(settings, "live")
    assert "gemini" in live and "openrouter" in live


def test_simulate_ignores_other_provider_keys(settings: Settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Simulate works with only the gateway key present."""
    for var in ("GEMINI_API_KEY", "XAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    providers = build_simulate_providers(settings)
    assert set(providers) >= {"stats", "injury", "tactics", "verify"}


class _FakeTransport(OpenRouterProvider):
    """OpenRouter provider whose HTTP layer fails for every model but the fallback.

    ``_complete`` is what the real class calls for one HTTP attempt, so overriding
    it exercises the genuine ``_raw_chat`` fallback logic without any network.
    """

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self.seen_models: list[str] = []

    def _attempt(self, system: str, user: str, json_mode: bool) -> str:
        """Record the attempted model and fail unless it is the fallback."""
        self.seen_models.append(self.model)
        if self.model != self.fallback_model:
            raise ProviderTransient("model unavailable", provider=self.name, status=503)
        return '{"ok": true}'


def test_fallback_model_is_tried_on_transient_failure(settings: Settings) -> None:
    """A dead primary model is retried once on ``fallback_model``."""
    cfg = settings.providers["openrouter"].model_copy(
        update={"model": "primary/model", "fallback_model": "backup/model"}
    )
    provider = _FakeTransport("openrouter", cfg, timeout_sec=5, retries=1, fallback_model="backup/model")
    provider.api_key = "sk-or-v1-test"
    assert provider.chat("s", "u") == '{"ok": true}'
    assert provider.seen_models == ["primary/model", "backup/model"]
    assert provider.model == "primary/model"


def test_no_fallback_reraises(settings: Settings) -> None:
    """Without a fallback model the transient error propagates."""
    cfg = settings.providers["openrouter"].model_copy(
        update={"model": "primary/model", "fallback_model": None}
    )
    provider = _FakeTransport("openrouter", cfg, timeout_sec=5, retries=1, fallback_model=None)
    provider.api_key = "sk-or-v1-test"
    with pytest.raises(ProviderTransient):
        provider.chat("s", "u")


def test_model_router_overrides_models(settings: Settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The router rewrites model ids on already-built providers."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    providers = build_simulate_providers(settings)
    OpenRouterModelRouter({"stats": "cheap/model"}).apply(providers)
    assert providers["stats"].model == "cheap/model"
    assert providers["tactics"].model != "cheap/model"
