"""End-to-end dry-run: CLI produces a valid latest.json with no network access."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from soccer_signal_pipeline.cli import main
from soccer_signal_pipeline.config import load_settings
from soccer_signal_pipeline.models import SIGNAL_FIELDS, SignalJSON
from soccer_signal_pipeline.pipeline import run_pipeline
from soccer_signal_pipeline.signal_writer import LATEST_NAME

from .conftest import PROJECT_ROOT

CONFIG = str(PROJECT_ROOT / "config" / "default.yaml")


def _run_cli(argv: list[str]) -> int:
    """Invoke the CLI in-process and return its exit code."""
    return main(["--config", CONFIG, *argv])


def test_cli_dry_run_writes_valid_signal(tmp_path: Path) -> None:
    """One command produces latest.json with exactly the nine contract fields."""
    code = _run_cli(
        ["run", "--home", "USA", "--away", "Mexico", "--slug", "usa-vs-mexico",
         "--dry-run", "--out", str(tmp_path)]
    )
    assert code == 0
    latest = tmp_path / LATEST_NAME
    assert latest.is_file()
    raw = latest.read_text(encoding="utf-8")
    assert raw.count("\n") == 1
    payload = json.loads(raw)
    assert list(payload) == list(SIGNAL_FIELDS)
    assert payload["match"] == "USA vs Mexico"
    assert payload["market"] == "moneyline"
    assert payload["side"] in {"home", "draw", "away", "none"}


def test_cli_dry_run_archives_the_signal(tmp_path: Path) -> None:
    """The archive copy lands next to latest.json."""
    _run_cli(["run", "--home", "USA", "--away", "Mexico", "--slug", "usa-vs-mexico",
              "--dry-run", "--out", str(tmp_path)])
    archived = list((tmp_path / "archive").glob("*.json"))
    assert len(archived) == 1


def test_dry_run_signal_values(tmp_path: Path) -> None:
    """The fixture path yields the expected home-side trade."""
    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    settings = settings.model_copy(
        update={"decision": settings.decision.model_copy(update={"min_edge": 0.0, "model_shrinkage": 1.0})}
    )
    from soccer_signal_pipeline.models import MatchRequest

    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    signal = run_pipeline(req, settings, dry_run=True)
    assert signal.side == "home"
    assert signal.confidence == "high"
    assert signal.model_prob == pytest.approx(0.47, abs=1e-3)
    assert signal.polymarket_mid == pytest.approx(0.43, abs=1e-3)
    assert signal.edge > 0
    assert 0 <= signal.kelly_fraction <= settings.decision.max_kelly
    assert "stats" in signal.reason and "verify" in signal.reason


def test_signal_roundtrips_through_model(tmp_path: Path) -> None:
    """The written file validates against SignalJSON."""
    _run_cli(["run", "--home", "USA", "--away", "Mexico", "--slug", "usa-vs-mexico",
              "--dry-run", "--out", str(tmp_path)])
    raw = (tmp_path / LATEST_NAME).read_text(encoding="utf-8")
    SignalJSON.loads(raw)


def test_cli_requires_a_slug(tmp_path: Path) -> None:
    """Without a slug or condition id the run fails cleanly (exit 1)."""
    code = _run_cli(["run", "--home", "USA", "--away", "Mexico", "--dry-run", "--out", str(tmp_path)])
    assert code == 1
    assert not (tmp_path / LATEST_NAME).exists()


def test_validate_config_reports_missing_keys() -> None:
    """Without keys, validate-config exits non-zero and names every env var."""
    for var in ("GEMINI_API_KEY", "XAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        import os

        os.environ.pop(var, None)
    assert _run_cli(["validate-config"]) == 1


def test_show_latest_reads_back(tmp_path: Path) -> None:
    """show-latest exits 0 once a signal exists."""
    _run_cli(["run", "--home", "USA", "--away", "Mexico", "--slug", "usa-vs-mexico",
              "--dry-run", "--out", str(tmp_path)])
    assert _run_cli(["show-latest", "--out", str(tmp_path)]) == 0


def test_show_latest_without_file(tmp_path: Path) -> None:
    """show-latest on an empty directory is a clean failure."""
    assert _run_cli(["show-latest", "--out", str(tmp_path)]) == 1


def test_negative_market_fixture_yields_no_trade(settings, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """When every book is above the model, the signal says none with zero Kelly."""
    from datetime import UTC, datetime

    from soccer_signal_pipeline.models import MarketSnapshot, MatchRequest
    from soccer_signal_pipeline.polymarket import PolymarketClient

    class ExpensiveClient(PolymarketClient):
        def get_market_snapshots(self, request):  # type: ignore[no-untyped-def]
            return {
                side: MarketSnapshot(
                    mid_price=0.60,
                    best_bid=0.595,
                    best_ask=0.605,
                    spread=0.01,
                    liquidity=9000.0,
                    fetched_at=datetime(2026, 10, 30, tzinfo=UTC),
                )
                for side in ("home", "draw", "away")
            }

    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    signal = run_pipeline(req, settings, dry_run=True, client=ExpensiveClient(settings, dry_run=True))
    assert signal.side == "none"
    assert signal.kelly_fraction == 0.0
    assert "no trade" in signal.reason
