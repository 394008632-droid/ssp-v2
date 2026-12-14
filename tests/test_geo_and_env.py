"""Region restrictions (HTTP 403) and dotenv encoding robustness."""

from __future__ import annotations

from pathlib import Path

import pytest

from soccer_signal_pipeline.config import ProviderCfg, Settings, _read_env_text, load_env_files
from soccer_signal_pipeline.errors import ProviderGeoBlocked
from soccer_signal_pipeline.providers.base import LLMProvider
from soccer_signal_pipeline.providers.openrouter_provider import OpenRouterProvider

GEO_BODY = (
    '{"error":{"message":"This model is not available in your region.","code":403,'
    '"metadata":{"failed_routing_step":"Gate Endpoints with Geo Restrictions"}}}'
)


class _Probe(LLMProvider):
    """Provider that only exercises status translation."""

    name = "probe"

    def __init__(self) -> None:
        """Build with a throwaway key so ``chat`` is not involved."""
        super().__init__(ProviderCfg(api_key_env="X", model="vendor/model"), timeout_sec=5, retries=1)
        self.api_key = "x"

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:  # pragma: no cover
        """Never called; status translation is tested directly."""
        return ""


def test_geo_blocked_403_is_its_own_error() -> None:
    """A 403 carrying a region message maps to ProviderGeoBlocked, not auth failure."""
    probe = _Probe()
    with pytest.raises(ProviderGeoBlocked) as info:
        probe._raise_for_status(403, GEO_BODY)
    message = str(info.value)
    assert "blocked in your region" in message
    assert "list-models" in message
    assert info.value.status == 403


def test_plain_403_stays_an_auth_error() -> None:
    """A 403 without a region hint is still treated as a credentials problem."""
    from soccer_signal_pipeline.errors import ProviderAuthError

    probe = _Probe()
    with pytest.raises(ProviderAuthError):
        probe._raise_for_status(403, '{"error":{"message":"forbidden"}}')


class _GeoThenOk(OpenRouterProvider):
    """First model is geo-blocked, the fallback works."""

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self.seen: list[str] = []

    def _attempt(self, system: str, user: str, json_mode: bool) -> str:
        """Record the model, block the primary, serve the fallback."""
        self.seen.append(self.model)
        if self.model != self.fallback_model:
            raise ProviderGeoBlocked("region", provider=self.name, status=403)
        return '{"ok": true}'


def test_openrouter_switches_model_on_geo_block(settings: Settings) -> None:
    """A geo-blocked primary silently moves to fallback_model."""
    cfg = settings.providers["openrouter"].model_copy(
        update={"model": "google/gemini-2.5-flash", "fallback_model": "deepseek/deepseek-chat"}
    )
    provider = _GeoThenOk(
        "openrouter", cfg, timeout_sec=5, retries=1, fallback_model="deepseek/deepseek-chat"
    )
    provider.api_key = "sk-or-v1-test"
    assert provider.chat("s", "u") == '{"ok": true}'
    assert provider.seen == ["google/gemini-2.5-flash", "deepseek/deepseek-chat"]
    assert provider.model == "google/gemini-2.5-flash"


def test_geo_block_without_fallback_is_fatal(settings: Settings) -> None:
    """With no fallback the error explains what to edit."""
    cfg = settings.providers["openrouter"].model_copy(
        update={"model": "google/gemini-2.5-flash", "fallback_model": None}
    )
    provider = _GeoThenOk(
        "openrouter", cfg, timeout_sec=5, retries=1, fallback_model=None
    )
    provider.api_key = "sk-or-v1-test"
    with pytest.raises(ProviderGeoBlocked, match="fallback_model"):
        provider.chat("s", "u")


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8-sig", "utf-8"])
def test_dotenv_survives_any_windows_encoding(tmp_path: Path, encoding: str) -> None:
    """UTF-16 (PowerShell default) and BOM'd UTF-8 files are both readable."""
    env_file = tmp_path / ".env"
    env_file.write_text("OPENROUTER_API_KEY=sk-or-v1-abc123\n", encoding=encoding)
    assert _read_env_text(env_file).strip() == "OPENROUTER_API_KEY=sk-or-v1-abc123"


def test_home_dotenv_is_found_after_project_moves(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A key kept in the user's home .env still loads when the project is elsewhere."""
    home = tmp_path / "home"
    project = tmp_path / "D_drive" / "project"
    home.mkdir(parents=True)
    project.mkdir(parents=True)
    (home / ".env").write_text("OPENROUTER_API_KEY=sk-or-v1-home\n", encoding="utf-8")
    monkeypatch.setattr("soccer_signal_pipeline.config.Path.home", classmethod(lambda cls: home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert load_env_files(project) == [home / ".env"]
    import os

    assert os.environ["OPENROUTER_API_KEY"] == "sk-or-v1-home"
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
