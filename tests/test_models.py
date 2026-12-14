"""Model contracts: exactly nine signal fields, probability validation, extra fields rejected."""

from __future__ import annotations

import json

import pytest

from soccer_signal_pipeline.config import load_settings
from soccer_signal_pipeline.errors import ConfigError
from soccer_signal_pipeline.models import (
    SIGNAL_FIELDS,
    MatchRequest,
    ProbTriple,
    SignalJSON,
)

from .conftest import PROJECT_ROOT, make_signal


def test_signal_has_exactly_nine_fields() -> None:
    """The contract is nine fields, in the documented order."""
    assert len(SignalJSON.model_fields) == 9
    assert tuple(SignalJSON.model_fields) == SIGNAL_FIELDS


def test_signal_rejects_extra_fields() -> None:
    """An extra key cannot slip into the signal payload."""
    with pytest.raises(ValueError):
        SignalJSON(  # type: ignore[call-arg]
            **{**make_signal().model_dump(), "need_reconcile": True}
        )


def test_signal_dumps_is_compact_json() -> None:
    """``dumps`` is single-line compact JSON with no ASCII escaping."""
    raw = make_signal(reason="测试").dumps()
    assert "\n" not in raw
    assert ": " not in raw.replace("; ", "; ")
    assert "测试" in raw
    assert json.loads(raw)["side"] == "home"


def test_signal_side_enum() -> None:
    """Only home/draw/away/none are legal sides."""
    for side in ("home", "draw", "away", "none"):
        assert make_signal(side=side).side == side
    with pytest.raises(ValueError):
        make_signal(side="yes")


def test_prob_triple_must_sum_to_one() -> None:
    """Probability vectors outside the tolerance are rejected."""
    assert ProbTriple(home=0.5, draw=0.3, away=0.2).away == pytest.approx(0.2)
    with pytest.raises(ValueError):
        ProbTriple(home=0.5, draw=0.5, away=0.5)
    with pytest.raises(ValueError):
        ProbTriple(home=1.5, draw=0.0, away=-0.5)


def test_match_request_needs_an_identifier() -> None:
    """A match must carry a slug or a condition id."""
    with pytest.raises(ValueError):
        MatchRequest(home_team="A", away_team="B")
    req = MatchRequest(home_team="A", away_team="B", condition_id="0xabc")
    assert req.label == "A vs B"
    assert req.slug_key == "a_vs_b"


def test_settings_rejects_unknown_provider() -> None:
    """A fallback pointing at an unknown provider is a config error."""
    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    broken = settings.model_dump()
    broken["fallbacks"]["stats"] = "nope"
    from soccer_signal_pipeline.config import Settings

    with pytest.raises(ValueError):
        Settings.model_validate(broken)


def test_settings_missing_file() -> None:
    """A nonexistent config path raises a clear ConfigError."""
    with pytest.raises(ConfigError):
        load_settings(PROJECT_ROOT / "config" / "does-not-exist.yaml", load_env_file=False)

def test_model_answers_with_noisy_key_prefixes_still_parse() -> None:
    """A punctuation prefix glued to a key must not sink the whole answer.

    Observed live: ``{":recent10": ...}`` aborted two matches, and later the same
    slip appeared as ``{">recent10": {">=matches": 10}}``. All such prefixes are
    noise on an otherwise well-formed answer.
    """
    from soccer_signal_pipeline.models import StatsResult

    raw = {
        ">recent10": {">=matches": 10, ":wins": 3, ":draws": 2, ":losses": 5,
                      ":goals_for": 1.2, ":goals_against": 1.4, ":over25_rate": 0.45},
        ":xg_for": 1.5, ":xg_against": 1.1, ":att_eff": 1.0, ":def_eff": 1.0,
        ":home_away": {":home": 2.2, ":away": 1.0}, ":h2h": "x", ":sources": ["a"],
        ":collected_at": "2026-10-31T12:00:00+00:00", ":key_points": ["a", "b", "c"],
    }
    result = StatsResult.model_validate(raw)
    assert result.xg_for == 1.5
    assert result.recent10.draws == 2
    assert result.home_away.home == 2.2
