"""Model routing, reasoning switches and the diagnostics side-car."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from soccer_signal_pipeline.cli import main
from soccer_signal_pipeline.config import ReasoningCfg, Settings, load_settings
from soccer_signal_pipeline.models import SIGNAL_FIELDS, MatchRequest, SignalDiagnostics
from soccer_signal_pipeline.pipeline import run_pipeline_full
from soccer_signal_pipeline.providers.factory import build_simulate_providers
from soccer_signal_pipeline.signal_writer import (
    DIAGNOSTICS_NAME,
    LATEST_NAME,
    read_diagnostics,
    write_diagnostics,
)

from .conftest import PROJECT_ROOT

CONFIG = str(PROJECT_ROOT / "config" / "default.yaml")


def test_default_models_are_the_three_model_core(settings: Settings) -> None:
    """DeepSeek leads, Qwen cross-checks, Llama covers team news."""
    models = settings.simulate.models
    assert models["tactics"].startswith("deepseek/")
    assert models["stats"].startswith("deepseek/")
    assert models["verify"].startswith("qwen/")
    assert models["injury"].startswith("meta-llama/")


def test_reasoning_is_configured_per_role(settings: Settings) -> None:
    """Thinking is on where it helps and off where it only costs time.

    ``stats`` is pure data collection: reasoning added latency and, live, once
    starved the visible answer of tokens so the whole match failed.
    """
    assert settings.simulate.reasoning_for("tactics").enabled is True
    assert settings.simulate.reasoning_for("stats").enabled is False
    assert settings.simulate.reasoning_for("injury").enabled is False


def test_reasoning_payload_shape() -> None:
    """The request field omits ``effort`` when disabled or unset."""
    assert ReasoningCfg().as_request_field() == {"enabled": False}
    assert ReasoningCfg(enabled=True).as_request_field() == {"enabled": True}
    assert ReasoningCfg(enabled=True, effort="low").as_request_field() == {
        "enabled": True,
        "effort": "low",
    }


def test_unknown_agent_in_reasoning_is_rejected(settings: Settings) -> None:
    """A typo in simulate.reasoning cannot silently do nothing."""
    payload = settings.model_dump()
    payload["simulate"]["reasoning"]["statz"] = {"enabled": True}
    with pytest.raises(ValueError, match="unknown agents"):
        Settings.model_validate(payload)


def test_simulate_providers_carry_model_and_reasoning(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each role's provider carries its own model id and reasoning setting."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    providers = build_simulate_providers(settings)
    tactics = providers["tactics"]
    injury = providers["injury"]
    assert tactics.model == settings.simulate.models["tactics"]
    assert tactics.cfg.reasoning.enabled is True
    assert injury.model == settings.simulate.models["injury"]
    assert injury.cfg.reasoning.enabled is False


def test_reasoning_is_sent_in_the_request_body(settings: Settings) -> None:
    """Reasoning travels in ``extra_body``, which the OpenAI SDK forwards verbatim."""
    from soccer_signal_pipeline.providers.openai_compat import OpenAICompatProvider

    cfg = settings.providers["openrouter"].model_copy(
        update={"reasoning": ReasoningCfg(enabled=True, effort="medium")}
    )
    provider = OpenAICompatProvider("openrouter", cfg, timeout_sec=5, retries=1)
    captured: dict = {}

    def fake_complete(client: object, payload: dict, prov: object) -> str:
        captured.update(payload)
        return "{}"

    import soccer_signal_pipeline.providers.openai_compat as module

    original = module._complete
    module._complete = fake_complete
    try:
        provider.api_key = "sk-or-v1-test"
        provider._raw_chat("s", "u", False)
    finally:
        module._complete = original
    # The SDK rejects unknown top-level kwargs, so it must NOT be a top-level key.
    assert "reasoning" not in captured
    assert captured["extra_body"] == {"reasoning": {"enabled": True, "effort": "medium"}}


def test_no_reasoning_field_when_disabled(settings: Settings) -> None:
    """A direct-API role with reasoning off sends no extra_body at all."""
    from soccer_signal_pipeline.providers.openai_compat import OpenAICompatProvider

    cfg = settings.providers["openrouter"].model_copy(
        update={"reasoning": ReasoningCfg(enabled=False)}
    )
    provider = OpenAICompatProvider("openrouter", cfg, timeout_sec=5, retries=1)
    captured: dict = {}

    import soccer_signal_pipeline.providers.openai_compat as module

    original = module._complete
    module._complete = lambda c, p, prov: (captured.update(p), "{}")[1]
    try:
        provider.api_key = "sk-or-v1-test"
        provider._raw_chat("s", "u", False)
    finally:
        module._complete = original
    assert "extra_body" not in captured


def test_openrouter_sends_reasoning_explicitly_when_disabled(
    settings: Settings,
) -> None:
    """On OpenRouter, reasoning-off is sent as {enabled: false}, not omitted.

    Omitting the field left the gateway default in force, and for
    deepseek-v4.1-flash-1017 that default is thinking-on: live, the stats
    agent's answer was repeatedly eaten by hidden reasoning inside a
    2048-token budget and came back empty (~131 fallbacks to Llama in three
    days of loop logs). Stating it explicitly is what "off" means on the wire.
    """
    from soccer_signal_pipeline.providers.openrouter_provider import (
        OpenRouterProvider,
    )

    cfg = settings.providers["openrouter"].model_copy(
        update={"reasoning": ReasoningCfg(enabled=False)}
    )
    provider = OpenRouterProvider(
        "openrouter",
        cfg,
        timeout_sec=5,
        retries=1,
        fallback_model="meta-llama/llama-3.3-70b-instruct",
    )
    captured: dict = {}

    import soccer_signal_pipeline.providers.openai_compat as module

    original = module._complete
    module._complete = lambda c, p, prov: (captured.update(p), "{}")[1]
    try:
        provider.api_key = "sk-or-v1-test"
        provider._raw_chat("s", "u", False)
    finally:
        module._complete = original
    assert captured["extra_body"] == {"reasoning": {"enabled": False}}


def test_stats_token_budget_leaves_room_for_thinking(settings: Settings) -> None:
    """stats max_tokens is 8192, not 2048.

    The 2048 cap starved the visible answer whenever the gateway thought
    anyway; 8192 matches tactics, which runs the same model with reasoning on
    and does not go empty.
    """
    assert settings.simulate.max_tokens_for("stats") == 8192


def test_diagnostics_are_written_next_to_the_signal(tmp_path: Path) -> None:
    """The side-car lands beside latest.json and parses back."""
    code = main(["--config", CONFIG, "run", "--home", "USA", "--away", "Mexico",
                 "--slug", "usa-vs-mexico", "--dry-run", "--out", str(tmp_path)])
    assert code == 0
    assert (tmp_path / LATEST_NAME).is_file()
    assert (tmp_path / DIAGNOSTICS_NAME).is_file()
    diagnostics = read_diagnostics(tmp_path)
    assert diagnostics.mode == "dry_run"
    assert [a.agent for a in diagnostics.agents] == ["stats", "injury", "tactics", "verify"]
    assert diagnostics.key_reasons


def test_signal_file_stays_exactly_nine_fields(tmp_path: Path) -> None:
    """The rich data lives only in the side-car; the contract is untouched."""
    main(["--config", CONFIG, "run", "--home", "USA", "--away", "Mexico",
          "--slug", "usa-vs-mexico", "--dry-run", "--out", str(tmp_path)])
    payload = json.loads((tmp_path / LATEST_NAME).read_text(encoding="utf-8"))
    assert list(payload) == list(SIGNAL_FIELDS)
    side_car = json.loads((tmp_path / DIAGNOSTICS_NAME).read_text(encoding="utf-8"))
    assert "model_name" not in payload
    assert side_car["agents"][0]["model"]


def test_diagnostics_name_the_serving_model(settings: Settings) -> None:
    """Each trace names the provider and model that actually answered."""
    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    _, diagnostics = run_pipeline_full(req, settings, dry_run=True)
    stats_trace = next(a for a in diagnostics.agents if a.agent == "stats")
    assert stats_trace.provider == "gemini"
    assert "fixture" in stats_trace.model
    tactics_trace = next(a for a in diagnostics.agents if a.agent == "tactics")
    assert tactics_trace.probs is not None
    assert tactics_trace.probs.home == pytest.approx(0.48)


def test_diagnostics_roundtrip(tmp_path: Path) -> None:
    """write_diagnostics -> read_diagnostics preserves the payload."""
    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    _, diagnostics = run_pipeline_full(req, settings, dry_run=True)
    path = write_diagnostics(diagnostics, tmp_path)
    assert path.name == DIAGNOSTICS_NAME
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    again = SignalDiagnostics.model_validate_json(path.read_text(encoding="utf-8"))
    assert again.signal == diagnostics.signal
