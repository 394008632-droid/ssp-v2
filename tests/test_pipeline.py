"""Pipeline behaviour: reconcile round, provider fallback and degrade mode."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.errors import PipelineAborted, ProviderTransient
from soccer_signal_pipeline.models import MarketSnapshot, MatchRequest
from soccer_signal_pipeline.pipeline import run_pipeline
from soccer_signal_pipeline.polymarket import PolymarketClient
from soccer_signal_pipeline.providers.factory import FixtureProvider

from .conftest import PROJECT_ROOT, make_market

STATS = json.loads((PROJECT_ROOT / "fixtures" / "gemini_stats.json").read_text(encoding="utf-8"))
INJURY = json.loads((PROJECT_ROOT / "fixtures" / "grok_injury.json").read_text(encoding="utf-8"))
VERIFY = json.loads((PROJECT_ROOT / "fixtures" / "deepseek_verify.json").read_text(encoding="utf-8"))
REQ = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")


class StaticClient(PolymarketClient):
    """Market client returning fixed books without touching the network."""

    def get_market_snapshots(self, request: MatchRequest) -> dict[str, MarketSnapshot]:
        """Return one book per side at the given mids."""
        return {
            "home": make_market(0.43),
            "draw": make_market(0.27),
            "away": make_market(0.29),
        }


class FailingProvider(FixtureProvider):
    """Fixture provider that always raises a retryable error."""

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        raise ProviderTransient("upstream down", provider=self.name)


def _providers(tactics: dict, verify: dict | None = None, **extra: object) -> dict[str, FixtureProvider]:
    """Build the five dry-run providers with custom tactics/verify payloads."""
    return {
        "gemini": FixtureProvider("gemini", [json.dumps(STATS)]),
        "grok": FixtureProvider("grok", [json.dumps(INJURY)]),
        "claude": FixtureProvider("claude", [json.dumps(tactics)]),
        "deepseek": FixtureProvider("deepseek", [json.dumps(verify or VERIFY)]),
        "chatgpt": FixtureProvider("chatgpt", [json.dumps(STATS)]),
        **extra,  # type: ignore[dict-item]
    }


def _disagreeing_tactics() -> dict:
    """Tactics numbers that sit far from the verify fixture."""
    return {"tactics_summary": "long ball", "win_prob_adjustment": -0.1,
            "initial_probs": {"home": 0.30, "draw": 0.30, "away": 0.40}}


def test_reconcile_round_runs_and_caps_confidence(settings: Settings) -> None:
    """A disagreement triggers one reconcile round and caps confidence at medium."""
    tactics_fixture = {"tactics_summary": "x", "win_prob_adjustment": 0.0,
                       "initial_probs": {"home": 0.47, "draw": 0.28, "away": 0.25}}
    providers = _providers(_disagreeing_tactics())
    providers["claude"] = FixtureProvider(
        "claude", [json.dumps(_disagreeing_tactics()), json.dumps(tactics_fixture)]
    )
    signal = run_pipeline(REQ, settings, dry_run=True, providers=providers, client=StaticClient(settings, dry_run=True))
    # Reconciled tactics (0.47) and verify (0.46) agree, but confidence is capped at medium.
    assert providers["claude"].calls == 2
    assert signal.confidence in {"medium", "low"}
    assert signal.model_prob == pytest.approx(0.47, abs=0.02)


def test_stats_failure_uses_fallback_provider(settings: Settings) -> None:
    """A dead primary falls back to the configured backup and still produces a signal."""
    providers = _providers(json.loads((PROJECT_ROOT / "fixtures" / "claude_tactics.json").read_text(encoding="utf-8")))
    providers["gemini"] = FailingProvider("gemini", [json.dumps(STATS)])
    signal = run_pipeline(REQ, settings, dry_run=True, providers=providers, client=StaticClient(settings, dry_run=True))
    assert signal.side in {"home", "draw", "away", "none"}
    assert providers["chatgpt"].calls >= 1


def test_fail_fast_aborts_when_both_data_and_fallback_die(settings: Settings) -> None:
    """With fail_fast and no working fallback the run aborts."""
    providers = _providers(json.loads((PROJECT_ROOT / "fixtures" / "claude_tactics.json").read_text(encoding="utf-8")))
    providers["gemini"] = FailingProvider("gemini", [json.dumps(STATS)])
    providers["chatgpt"] = FailingProvider("chatgpt", [json.dumps(STATS)])
    with pytest.raises(PipelineAborted):
        run_pipeline(REQ, settings, dry_run=True, providers=providers, client=StaticClient(settings, dry_run=True))


def test_degrade_mode_survives_stats_failure(settings: Settings) -> None:
    """With fail_fast=False a dead data-layer agent degrades instead of aborting."""
    relaxed = settings.model_copy(
        update={"runtime": settings.runtime.model_copy(update={"fail_fast": False})}
    )
    providers = _providers(json.loads((PROJECT_ROOT / "fixtures" / "claude_tactics.json").read_text(encoding="utf-8")))
    providers["gemini"] = FailingProvider("gemini", [json.dumps(STATS)])
    providers["chatgpt"] = FailingProvider("chatgpt", [json.dumps(STATS)])
    signal = run_pipeline(REQ, relaxed, dry_run=True, providers=providers, client=StaticClient(relaxed, dry_run=True))
    assert signal.side in {"home", "draw", "away", "none"}
    assert "stats" not in signal.reason


def test_degrade_mode_requires_one_analyst(settings: Settings) -> None:
    """Both analysts dead is fatal even in degrade mode."""
    relaxed = settings.model_copy(
        update={"runtime": settings.runtime.model_copy(update={"fail_fast": False})}
    )
    providers = _providers(json.loads((PROJECT_ROOT / "fixtures" / "claude_tactics.json").read_text(encoding="utf-8")))
    providers["claude"] = FailingProvider("claude", [json.dumps(STATS)])
    providers["deepseek"] = FailingProvider("deepseek", [json.dumps(VERIFY)])
    providers["chatgpt"] = FailingProvider("chatgpt", [json.dumps(STATS)])
    providers["gemini"] = FailingProvider("gemini", [json.dumps(VERIFY)])
    with pytest.raises(PipelineAborted):
        run_pipeline(REQ, relaxed, dry_run=True, providers=providers, client=StaticClient(relaxed, dry_run=True))


def test_single_analyst_caps_confidence_at_low(settings: Settings) -> None:
    """When verify dies, a tactics-only consensus is reported as low confidence."""
    relaxed = settings.model_copy(
        update={"runtime": settings.runtime.model_copy(update={"fail_fast": False})}
    )
    tactics = json.loads((PROJECT_ROOT / "fixtures" / "claude_tactics.json").read_text(encoding="utf-8"))
    providers = _providers(tactics)
    providers["deepseek"] = FailingProvider("deepseek", [json.dumps(VERIFY)])
    providers["gemini"] = FailingProvider("gemini", [json.dumps(VERIFY)])
    signal = run_pipeline(REQ, relaxed, dry_run=True, providers=providers, client=StaticClient(relaxed, dry_run=True))
    assert signal.confidence == "low"
    assert signal.model_prob == pytest.approx(tactics["initial_probs"]["home"], abs=1e-3)
