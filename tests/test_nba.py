"""NBA half of the pipeline: basketball schema, NBA prompts, sport threading.

No live LLM calls: every agent run here is served by a fixture provider.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from soccer_signal_pipeline.agents import (
    run_injury,
    run_stats,
    run_tactics,
    run_verify,
)
from soccer_signal_pipeline.agents._common import (
    NBA_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    load_prompt,
    render_prompt,
    stats_block,
)
from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.consensus import build_consensus, diff_by_side
from soccer_signal_pipeline.decision import compute_edge
from soccer_signal_pipeline.models import (
    BasketballStatsResult,
    InjuryResult,
    MarketSnapshot,
    MatchRequest,
    ProbTriple,
    StatsResult,
)
from soccer_signal_pipeline.pipeline import run_pipeline_full
from soccer_signal_pipeline.polymarket import PolymarketClient
from soccer_signal_pipeline.providers.factory import FixtureProvider

from .conftest import PROJECT_ROOT, make_market, make_tactics, make_verify

REQ = MatchRequest(home_team="Lakers", away_team="Celtics", polymarket_slug="lakers-vs-celtics")

NBA_STATS = {
    "recent10": {
        "matches": 10, "wins": 7, "losses": 3,
        "points_for": 114.2, "points_against": 108.5,
    },
    "off_rating": 116.3,
    "def_rating": 109.8,
    "net_rating": 6.5,
    "pace": 99.4,
    "home_away": {"home_win_pct": 0.72, "away_win_pct": 0.41},
    "h2h": "4W-2L in last 6, last met 2025-11",
    "sources": ["Basketball-Reference"],
    "collected_at": "2026-12-07T00:00:00Z",
    "key_points": [
        "Off rating 116.3, 4th in the league",
        "Pace 99.4, top 10 in the league",
        "Home win rate 0.72 over the last 10 home games",
    ],
}

NBA_INJURY = {
    "out": [
        {"player": "John Star", "position": "PG", "importance": "high",
         "note": "ankle, out 2 weeks"},
    ],
    "predicted_xi": [
        "LeBron James", "Anthony Davis", "Austin Reaves", "D'Angelo Russell",
        "Rui Hachimura", "Jayson Tatum", "Jaylen Brown", "Jrue Holiday",
        "Derrick White", "Kristaps Porzingis",
    ],
    "overall_trend": "worse",
    "summary": "Lakers lose their starting point guard John Star to an ankle injury.",
}

NBA_TACTICS = {
    "tactics_summary": "Lakers push pace and attack the rim; Celtics switch everything",
    "win_prob_adjustment": 0.05,
    "initial_probs": {"home": 0.62, "draw": 0.0, "away": 0.38},
}

NBA_VERIFY = {
    "probs": {"home": 0.58, "draw": 0.0, "away": 0.42},
    "method": "normal points model",
    "assumption": "exp_pts_home=114.1, exp_pts_away=109.6, sd=11.0",
}


class CapturingProvider(FixtureProvider):
    """Fixture provider that records the system + user prompt of each call."""

    def __init__(self, name: str, responses: list[str]) -> None:
        super().__init__(name, responses)
        self.systems: list[str] = []
        self.users: list[str] = []

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        self.systems.append(system)
        self.users.append(user)
        return super()._raw_chat(system, user, json_mode)


class NbaBookClient(PolymarketClient):
    """Market client returning a two-sided (home/away) book, no draw market."""

    def get_market_snapshots(self, request: MatchRequest) -> dict[str, MarketSnapshot]:
        """Return one book per tradable side at the given mids."""
        return {"home": make_market(0.50), "away": make_market(0.50)}


def _nba_providers() -> dict[str, FixtureProvider]:
    """Fixture providers serving the NBA payloads for every agent role."""
    return {
        "gemini": FixtureProvider("gemini", [json.dumps(NBA_STATS)]),
        "grok": FixtureProvider("grok", [json.dumps(NBA_INJURY)]),
        "claude": FixtureProvider("claude", [json.dumps(NBA_TACTICS)]),
        "deepseek": FixtureProvider("deepseek", [json.dumps(NBA_VERIFY)]),
        "chatgpt": FixtureProvider("chatgpt", [json.dumps(NBA_STATS)]),
    }


def _nba_settings(settings: Settings) -> Settings:
    """Soccer defaults retuned for NBA: sport flag + home/away-only sides."""
    return settings.model_copy(
        update={
            "sport": "nba",
            "decision": settings.decision.model_copy(
                update={"allow_sides": ["home", "away"]}
            ),
        }
    )


# ---------------------------------------------------------------- settings


def test_settings_sport_defaults_to_soccer(settings: Settings) -> None:
    """The existing config keeps driving soccer unless the flag is set."""
    assert settings.sport == "soccer"


def test_settings_sport_accepts_nba(settings: Settings) -> None:
    """``sport="nba"`` validates and survives a copy."""
    assert _nba_settings(settings).sport == "nba"


def test_settings_sport_rejects_unknown_sport(settings: Settings) -> None:
    """Anything outside soccer/nba fails validation loudly."""
    # model_copy(update=...) skips validation, so re-validate from dumped data.
    with pytest.raises(ValidationError):
        Settings.model_validate({**settings.model_dump(), "sport": "mlb"})


# ---------------------------------------------------------------- schema


def test_basketball_stats_schema_validates() -> None:
    """The dedicated basketball schema accepts a full NBA stats payload."""
    result = BasketballStatsResult.model_validate(NBA_STATS)
    assert result.off_rating == 116.3
    assert result.net_rating == 6.5
    assert result.recent10.wins == 7
    assert result.recent10.losses == 3
    assert result.home_away.home_win_pct == 0.72
    assert len(result.key_points) == 3


def test_basketball_stats_schema_rejects_wrong_key_point_count() -> None:
    """Exactly three key points, like the soccer schema."""
    bad = dict(NBA_STATS, key_points=["only one"])
    with pytest.raises(ValidationError):
        BasketballStatsResult.model_validate(bad)


def test_basketball_stats_schema_has_no_soccer_fields() -> None:
    """xG / goals / draws are not part of the basketball schema at all."""
    bad = dict(NBA_STATS, xg_for=1.5)
    with pytest.raises(ValidationError):
        BasketballStatsResult.model_validate(bad)


def test_soccer_stats_schema_untouched() -> None:
    """The soccer schema still validates its own fixture shape."""
    payload = {
        "recent10": {"matches": 10, "wins": 5, "draws": 3, "losses": 2,
                     "goals_for": 1.8, "goals_against": 1.1, "over25_rate": 0.5},
        "xg_for": 1.7, "xg_against": 1.0, "att_eff": 1.05, "def_eff": 0.95,
        "home_away": {"home": 2.1, "away": 1.4},
        "h2h": "3W-1D-2L in last 6",
        "sources": ["FBref"],
        "collected_at": "2026-12-07T00:00:00Z",
        "key_points": ["a", "b", "c"],
    }
    assert StatsResult.model_validate(payload).xg_for == 1.7


# ---------------------------------------------------------------- prompts


@pytest.mark.parametrize("name", ["stats", "tactics", "injury", "verify"])
def test_nba_prompt_files_exist_and_state_no_draw(name: str) -> None:
    """Every NBA prompt says basketball has no draws."""
    text = load_prompt(name, sport="nba")
    assert any(
        phrase in text.lower() for phrase in ("no draw", "cannot end in a draw")
    )


def test_nba_stats_prompt_asks_for_ratings_not_xg() -> None:
    """The NBA stats prompt asks for ratings/pace, never xG or goals."""
    text = load_prompt("stats", sport="nba")
    assert "off_rating" in text
    assert "pace" in text
    assert "xG" not in text


def test_nba_verify_prompt_is_points_based() -> None:
    """The NBA verify prompt models points, not goals."""
    text = load_prompt("verify", sport="nba")
    assert "points" in text
    assert "exp_pts_home" in text
    assert "Poisson" not in text  # goals-based model does not apply to points


def test_nba_tactics_prompt_overrides_soccer_draw_guidance() -> None:
    """The NBA tactics prompt explicitly overrides the football draw range."""
    text = load_prompt("tactics", sport="nba")
    assert "exactly 0.0" in text
    assert "0.20 and 0.32" not in text  # the football draw range is not reused


def test_nba_injury_prompt_uses_basketball_positions_and_starting_five() -> None:
    """Positions are PG/SG/SF/PF/C and the line-up is a starting five."""
    text = load_prompt("injury", sport="nba")
    assert "PG | SG | SF | PF | C" in text
    assert "STARTING FIVE" in text
    assert "up to 10 names" in text
    assert "GK" not in text


def test_soccer_prompts_still_loaded_by_default() -> None:
    """Without a sport, the original football prompts are served unchanged."""
    assert "xG" in load_prompt("stats")
    assert "0.20 and 0.32" in load_prompt("tactics")
    assert "bivariate-Poisson" in load_prompt("verify")


def test_render_prompt_resolves_by_sport() -> None:
    """Rendering the same name picks the NBA file only when sport is nba."""
    context = {
        "home_team": "Lakers", "away_team": "Celtics",
        "competition": "NBA", "today": "2026-12-07",
        "stats_block": "x", "injury_block": "y", "counterpart_block": "",
    }
    nba = render_prompt("verify", context, sport="nba")
    soccer = render_prompt("verify", context)
    assert "points" in nba
    assert "goals" in soccer
    assert "exactly 0.0" in nba
    assert "0.20..0.32" in soccer


# ---------------------------------------------------------------- blocks


def test_stats_block_renders_basketball_schema() -> None:
    """The stats block dispatches on type: ratings/pace/W-L for basketball."""
    stats = BasketballStatsResult.model_validate(NBA_STATS)
    block = stats_block(stats)
    assert "7W-3L" in block
    assert "Off rating 116.3" in block
    assert "net rating +6.5" in block
    assert "pace 99.4" in block
    assert "xG" not in block
    assert "goals" not in block


def test_stats_block_renders_soccer_schema_unchanged() -> None:
    """Soccer stats still render the xG/goals block exactly as before."""
    stats = StatsResult.model_validate({
        "recent10": {"matches": 10, "wins": 5, "draws": 3, "losses": 2,
                     "goals_for": 1.8, "goals_against": 1.1, "over25_rate": 0.5},
        "xg_for": 1.7, "xg_against": 1.0, "att_eff": 1.05, "def_eff": 0.95,
        "home_away": {"home": 2.1, "away": 1.4},
        "h2h": "3W-1D-2L in last 6",
        "sources": ["FBref"],
        "collected_at": "2026-12-07T00:00:00Z",
        "key_points": ["a", "b", "c"],
    })
    block = stats_block(stats)
    assert "xG for 1.70" in block
    assert "5W-3D-2L" in block


def test_stats_block_none_unchanged() -> None:
    """A missing stats report still renders the same fallback line."""
    assert stats_block(None) == "No statistics report available."


# ---------------------------------------------------------------- agents


def test_stats_agent_runs_nba_prompt_and_schema() -> None:
    """Stats with sport=nba loads the NBA prompt and validates NBA JSON."""
    provider = CapturingProvider("gemini", [json.dumps(NBA_STATS)])
    result = run_stats(provider, REQ, sport="nba")
    assert isinstance(result, BasketballStatsResult)
    assert result.off_rating == 116.3
    assert "off_rating" in provider.users[0]
    assert "xG" not in provider.users[0]
    assert provider.systems[0] == NBA_SYSTEM_PROMPT


def test_stats_agent_defaults_to_soccer_prompt() -> None:
    """Stats without a sport still uses the football prompt and system prompt."""
    stats = json.loads(
        (PROJECT_ROOT / "fixtures" / "gemini_stats.json").read_text(encoding="utf-8")
    )
    provider = CapturingProvider("gemini", [json.dumps(stats)])
    result = run_stats(provider, REQ)
    assert isinstance(result, StatsResult)
    assert "xG" in provider.users[0]
    assert provider.systems[0] == SYSTEM_PROMPT


def test_injury_agent_runs_nba_prompt() -> None:
    """Injury with sport=nba loads the NBA prompt and its starting five."""
    provider = CapturingProvider("grok", [json.dumps(NBA_INJURY)])
    stats = BasketballStatsResult.model_validate(NBA_STATS)
    result = run_injury(provider, REQ, stats, sport="nba")
    assert isinstance(result, InjuryResult)
    assert len(result.predicted_xi) == 10
    assert result.out[0].position == "PG"
    assert "PG | SG | SF | PF | C" in provider.users[0]
    assert "7W-3L" in provider.users[0]  # basketball form line, no draws
    assert provider.systems[0] == NBA_SYSTEM_PROMPT


def test_tactics_agent_runs_nba_prompt_with_draw_zero() -> None:
    """Tactics with sport=nba returns a draw-0.0 triple from the NBA prompt."""
    provider = CapturingProvider("claude", [json.dumps(NBA_TACTICS)])
    stats = BasketballStatsResult.model_validate(NBA_STATS)
    result = run_tactics(provider, REQ, (stats, None), sport="nba")
    assert result.initial_probs.draw == 0.0
    assert result.initial_probs.home + result.initial_probs.away == 1.0
    assert "exactly 0.0" in provider.users[0]
    assert provider.systems[0] == NBA_SYSTEM_PROMPT


def test_verify_agent_runs_nba_prompt_with_points_model() -> None:
    """Verify with sport=nba returns a draw-0.0 triple and a points method."""
    provider = CapturingProvider("deepseek", [json.dumps(NBA_VERIFY)])
    stats = BasketballStatsResult.model_validate(NBA_STATS)
    result = run_verify(provider, REQ, (stats, None), sport="nba")
    assert result.probs.draw == 0.0
    assert result.method == "normal points model"
    assert "exp_pts_home" in result.assumption
    assert "exactly 0.0" in provider.users[0]
    assert provider.systems[0] == NBA_SYSTEM_PROMPT


# ------------------------------------------------- consensus / decision (no change)


def test_consensus_draw_gap_is_zero_for_nba(settings: Settings) -> None:
    """With draw fixed at 0.0 on both sides, consensus draw is 0.0 and never reconciles."""
    consensus = build_consensus(
        make_tactics(0.62, 0.0, 0.38), make_verify(0.58, 0.0, 0.42), settings
    )
    assert consensus.model_probs.draw == 0.0
    assert consensus.model_probs.home == pytest.approx(0.60)
    assert consensus.divergence["draw"] == 0.0
    assert not consensus.need_reconcile
    assert diff_by_side(
        ProbTriple(home=0.62, draw=0.0, away=0.38),
        ProbTriple(home=0.58, draw=0.0, away=0.42),
    )["draw"] == 0.0


def test_decision_picks_home_or_away_with_two_sided_book(settings: Settings) -> None:
    """Decision needs no change: with home/away books only, draw is informational."""
    nba = _nba_settings(settings)
    consensus = build_consensus(
        make_tactics(0.62, 0.0, 0.38), make_verify(0.58, 0.0, 0.42), nba
    )
    edge = compute_edge(
        consensus, {"home": make_market(0.50), "away": make_market(0.50)}, nba
    )
    assert edge.side == "home"
    assert edge.model_prob == pytest.approx(0.60)
    assert edge.missing_sides == ["draw"]


# ---------------------------------------------------------------- pipeline


def test_pipeline_end_to_end_nba(settings: Settings) -> None:
    """A full NBA run: NBA prompts, basketball stats, draw-0.0 consensus, home pick."""
    nba = _nba_settings(settings)
    signal, diagnostics = run_pipeline_full(
        REQ, nba, dry_run=True,
        providers=_nba_providers(), client=NbaBookClient(nba, dry_run=True),
    )
    assert signal.side == "home"
    assert signal.model_prob == pytest.approx(0.60)
    assert "xG" not in signal.reason
    assert "goals" not in signal.reason
    assert "stats off 116.3 def 109.8 net +6.5 pace 99.4 form 7W3L" in signal.reason
    assert "consensus 0.60/0.00/0.40" in signal.reason
    assert diagnostics.consensus.model_probs.draw == 0.0
    assert diagnostics.key_reasons[0].startswith("net rating +6.5")
    assert diagnostics.signal.side == "home"


# ---------------------------------------------------------------- auto discovery


def test_auto_request_threads_nba_tags_and_sport(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """--auto under an NBA config discovers NBA games, not soccer ones.

    Regression: ``_auto_request`` used to call ``find_upcoming`` with no tags
    and no sport, so ``run --auto --config config/nba.yaml`` would silently
    pick a soccer match. The same threading covers ``_auto_kickoff`` so the
    recorded NBA prediction gets its kick-off time.
    """
    from datetime import UTC, datetime

    from soccer_signal_pipeline import cli
    from soccer_signal_pipeline.discover import UpcomingMatch

    nba = _nba_settings(settings).model_copy(
        update={"runtime": settings.runtime.model_copy(update={"discovery_tags": ["nba"]})}
    )
    kickoff = datetime.now(tz=UTC)
    matches = [
        UpcomingMatch("Boston Celtics", "New York Knicks", "nba-game", kickoff, "nba")
    ]
    seen: dict = {}

    def fake_find_upcoming(**kwargs):  # type: ignore[no-untyped-def]
        seen.update(kwargs)
        return matches

    monkeypatch.setattr("soccer_signal_pipeline.cli.find_upcoming", fake_find_upcoming)
    args = type("A", (), {"auto": True, "window": 24.0, "next": None,
                          "allow_started": False, "market": "moneyline"})()
    req = cli._auto_request(args, nba)
    assert req is not None
    assert req.home_team == "Boston Celtics"
    assert req.away_team == "New York Knicks"
    assert req.polymarket_slug == "nba-game"
    assert seen["tags"] == ("nba",)
    assert seen["sport"] == "nba"
    assert cli._auto_kickoff(args, nba) == kickoff
    assert seen["tags"] == ("nba",)
    assert seen["sport"] == "nba"
