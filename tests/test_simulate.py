"""--simulate mode: real-model wiring, mock books, and CLI guard rails."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from soccer_signal_pipeline.cli import main
from soccer_signal_pipeline.config import Settings, load_settings
from soccer_signal_pipeline.errors import ConfigError
from soccer_signal_pipeline.models import SIGNAL_FIELDS, MatchRequest
from soccer_signal_pipeline.pipeline import run_pipeline
from soccer_signal_pipeline.signal_writer import LATEST_NAME

from .conftest import PROJECT_ROOT

CONFIG = str(PROJECT_ROOT / "config" / "default.yaml")
ROLES = ("stats", "injury", "tactics", "verify")
OTHER_KEYS = ("GEMINI_API_KEY", "XAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY")


class AnswerProvider:
    """Minimal provider that returns one scripted JSON answer, never touching a network."""

    def __init__(self, name: str, answer: dict) -> None:
        """Store the role name and its scripted answer."""
        self.name = name
        self.model = f"stub:{name}"
        self.calls = 0
        self._answer = answer

    def chat(self, system: str, user: str, json_mode: bool = False) -> str:
        """Return the scripted answer and count the call."""
        self.calls += 1
        return json.dumps(self._answer)


def fixture_answers() -> dict[str, dict]:
    """Fixture-shaped answers keyed by agent role."""
    root = PROJECT_ROOT / "fixtures"
    return {
        "stats": json.loads((root / "gemini_stats.json").read_text(encoding="utf-8")),
        "injury": json.loads((root / "grok_injury.json").read_text(encoding="utf-8")),
        "tactics": json.loads((root / "claude_tactics.json").read_text(encoding="utf-8")),
        "verify": json.loads((root / "deepseek_verify.json").read_text(encoding="utf-8")),
    }


def simulate_providers() -> dict[str, AnswerProvider]:
    """The ``{agent: provider}`` mapping that --simulate hands to the pipeline."""
    answers = fixture_answers()
    return {role: AnswerProvider(role, answers[role]) for role in ROLES}


@pytest.fixture()
def settings() -> Settings:
    """Repository config without reading a .env file."""
    return load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)


def test_simulate_runs_full_pipeline_with_stubbed_gateway(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All four agents are invoked and the 9-field signal comes out."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    settings = settings.model_copy(
        update={"decision": settings.decision.model_copy(update={"min_edge": 0.0, "model_shrinkage": 1.0})}
    )
    providers = simulate_providers()
    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    signal = run_pipeline(req, settings, simulate=True, providers=providers)
    assert list(signal.model_dump()) == list(SIGNAL_FIELDS)
    assert signal.side == "home"
    assert signal.edge > 0
    assert all(providers[role].calls == 1 for role in ROLES)


def test_simulate_uses_mock_market_books(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate mode serves the fixture book, never the live CLOB."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    signal = run_pipeline(req, settings, simulate=True, providers=simulate_providers())
    assert signal.polymarket_mid == pytest.approx(0.43)  # (0.425 + 0.435) / 2
    assert signal.match == "USA vs Mexico"


def test_simulate_without_key_fails_clearly(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate without the gateway key raises a ConfigError naming the env var."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    with pytest.raises(ConfigError, match="OPENROUTER_API_KEY"):
        run_pipeline(req, settings, simulate=True)


def test_cli_rejects_dry_run_and_simulate(tmp_path: Path) -> None:
    """The two modes cannot be combined."""
    code = main(["--config", CONFIG, "run", "--home", "A", "--away", "B",
                 "--slug", "s", "--dry-run", "--simulate", "--out", str(tmp_path)])
    assert code == 1
    assert not (tmp_path / LATEST_NAME).exists()


def test_validate_config_simulate_needs_only_gateway_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """validate-config --simulate passes when only the gateway key exists."""
    for var in OTHER_KEYS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    assert main(["--config", CONFIG, "validate-config", "--simulate"]) == 0


def test_validate_config_simulate_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """validate-config --simulate fails when the gateway key is absent."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert main(["--config", CONFIG, "validate-config", "--simulate"]) == 1
