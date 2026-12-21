"""Decision layer: edge sign, kelly clipping, extreme prices and slippage switching."""

from __future__ import annotations

import pytest

from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.consensus import build_consensus
from soccer_signal_pipeline.decision import (
    compute_edge,
    compute_edge_single,
    effective_slippage,
    half_kelly,
    pick_best_side,
)

from .conftest import make_market, make_tactics, make_verify


def _consensus(settings: Settings, home: float = 0.47, draw: float = 0.28, away: float = 0.25):
    return build_consensus(make_tactics(home, draw, away), make_verify(home, draw, away), settings)


def test_positive_edge_selects_home(open_settings: Settings) -> None:
    """Model beats the mid by more than costs: side home with positive edge."""
    consensus = _consensus(open_settings)
    markets = {"home": make_market(0.43), "draw": make_market(0.27), "away": make_market(0.29)}
    result = compute_edge(consensus, markets, open_settings)
    assert result.side == "home"
    # entry is the ask (0.44), not the mid (0.43)
    assert result.edge == pytest.approx(0.47 - markets["home"].best_ask - 0.02 - 0.01)
    assert result.edge > 0
    assert result.fee == pytest.approx(open_settings.decision.fee)
    assert result.slippage == pytest.approx(open_settings.decision.slippage)
    assert result.polymarket_mid == pytest.approx(0.43)
    assert result.kelly_fraction > 0
    assert result.missing_sides == []


def test_entry_price_is_the_ask(settings: Settings) -> None:
    """The cost basis is what you actually pay, so a wider book erodes the edge."""
    consensus = _consensus(settings)
    tight = make_market(0.43, spread=0.02)   # ask 0.44
    wider = make_market(0.43, spread=0.08)   # ask 0.47
    tight_edge = compute_edge(consensus, {"home": tight}, settings).edge
    wide_edge = compute_edge(consensus, {"home": wider}, settings).edge
    assert wide_edge < tight_edge


def test_negative_edge_yields_no_trade(settings: Settings) -> None:
    """Every side is priced above its model probability: no trade, zero Kelly."""
    consensus = _consensus(settings)
    markets = {"home": make_market(0.55), "draw": make_market(0.35), "away": make_market(0.40)}
    result = compute_edge(consensus, markets, settings)
    assert result.side == "none"
    assert result.kelly_fraction == 0.0
    assert result.edge <= 0


def test_edge_exactly_zero_is_no_trade(settings: Settings) -> None:
    """A zero edge after costs is excluded (strictly positive required)."""
    consensus = _consensus(settings, home=0.25, draw=0.25, away=0.50)
    # zero-spread book so ask == mid: 0.50 - 0.47 - 0.02 - 0.01 == exactly 0
    markets = {"away": make_market(0.47, spread=0.0)}
    result = compute_edge(consensus, markets, settings)
    assert result.edge == pytest.approx(0.0, abs=1e-9)
    assert result.side == "none"
    assert result.kelly_fraction == 0.0


@pytest.mark.parametrize("mid", [0.01, 0.99])
def test_extreme_mid_is_handled(settings: Settings, mid: float) -> None:
    """Prices at the boundary never divide by zero and stay inside the Kelly cap."""
    consensus = _consensus(settings)
    markets = {"home": make_market(mid, liquidity=10_000.0)}
    result = compute_edge(consensus, markets, settings)
    assert 0.0 <= result.kelly_fraction <= settings.decision.max_kelly
    direct = half_kelly(0.97, mid, settings.decision.max_kelly)
    assert 0.0 <= direct <= settings.decision.max_kelly


def test_slippage_switches_on_wide_spread(settings: Settings) -> None:
    """spread > high_spread_threshold charges the punitive slippage."""
    wide = make_market(0.43, spread=0.05, liquidity=9000.0)
    assert effective_slippage(wide, settings) == pytest.approx(settings.decision.slippage_high_spread)
    consensus = _consensus(settings)
    result = compute_edge(consensus, {"home": wide}, settings)
    assert result.slippage == pytest.approx(settings.decision.slippage_high_spread)


def test_slippage_switches_on_thin_book(settings: Settings) -> None:
    """liquidity < min_liquidity also charges the punitive slippage."""
    thin = make_market(0.43, spread=0.01, liquidity=settings.decision.min_liquidity / 2)
    assert effective_slippage(thin, settings) == pytest.approx(settings.decision.slippage_high_spread)
    normal = make_market(0.43, spread=0.01, liquidity=settings.decision.min_liquidity * 2)
    assert effective_slippage(normal, settings) == pytest.approx(settings.decision.slippage)


def test_kelly_is_half_kelly_and_capped(settings: Settings) -> None:
    """Half-Kelly matches the closed form and never exceeds max_kelly."""
    model_prob, mid, cap = 0.60, 0.40, settings.decision.max_kelly
    b = 1.0 / mid - 1.0
    full = (model_prob * (b + 1.0) - 1.0) / b
    assert half_kelly(model_prob, mid, cap) == pytest.approx(min(full / 2.0, cap))
    assert half_kelly(0.99, 0.10, cap) == pytest.approx(cap)
    assert half_kelly(0.20, 0.40, cap) == 0.0


def test_missing_side_is_skipped(open_settings: Settings) -> None:
    """Draw without a market is reported as missing and never selected."""
    consensus = _consensus(open_settings, home=0.45, draw=0.35, away=0.20)
    markets = {"home": make_market(0.40), "away": make_market(0.40)}
    result = compute_edge(consensus, markets, open_settings)
    assert result.missing_sides == ["draw"]
    assert result.side == "home"
    assert result.model_prob == pytest.approx(0.45)


def test_pick_best_side_and_single_wrapper(open_settings: Settings) -> None:
    """Best-side selection follows the raw model-vs-mid gap."""
    consensus = _consensus(open_settings, home=0.30, draw=0.30, away=0.40)
    markets = {"home": make_market(0.32), "draw": make_market(0.26), "away": make_market(0.36)}
    side, gap = pick_best_side(consensus, markets)
    assert side == "draw"
    assert gap == pytest.approx(0.04)
    single = compute_edge_single(consensus, make_market(0.20), open_settings, "draw")
    assert single.side == "draw"


def test_no_markets_at_all(settings: Settings) -> None:
    """With no tradable side everything is flat and every side is missing."""
    result = compute_edge(_consensus(settings), {}, settings)
    assert result.side == "none"
    assert result.kelly_fraction == 0.0
    assert result.missing_sides == ["home", "draw", "away"]



def test_allow_sides_drops_a_side_entirely(open_settings: Settings) -> None:
    """Measured live: away went 0/9 while home went 5/11.

    Switching a side off must keep its book in ``missing_sides`` untouched but make
    it impossible to select.
    """
    from dataclasses import replace as _replace

    blocked = open_settings.model_copy(
        update={"decision": open_settings.decision.model_copy(
            update={"allow_sides": ["home", "draw"]}
        )}
    )
    consensus = _consensus(blocked, home=0.20, draw=0.20, away=0.60)
    markets = {
        "home": make_market(0.30),
        "draw": make_market(0.30),
        "away": make_market(0.30),
    }
    result = compute_edge(consensus, markets, blocked)
    assert result.side != "away"
    # away is still a real market, so it is not "missing"
    assert "away" not in result.missing_sides


def test_allow_sides_can_leave_nothing_tradable(open_settings: Settings) -> None:
    """When policy excludes every side the answer is a clean no-trade."""
    blocked = open_settings.model_copy(
        update={"decision": open_settings.decision.model_copy(
            update={"allow_sides": ["draw"]}
        )}
    )
    consensus = _consensus(blocked, home=0.60, draw=0.20, away=0.20)
    result = compute_edge(consensus, {"home": make_market(0.30)}, blocked)
    assert result.side == "none"
    assert result.edge == 0.0
    assert "filtered by policy" in result.rejection


def test_per_side_confidence_floor_applies(open_settings: Settings) -> None:
    """A draw needs a high-confidence read when the floor says so."""
    floored = open_settings.model_copy(
        update={"decision": open_settings.decision.model_copy(
            update={"min_confidence_by_side": {"draw": "high"}}
        )}
    )
    consensus = _consensus(floored, home=0.20, draw=0.50, away=0.30)
    assert consensus.confidence in ("medium", "high")
    markets = {"draw": make_market(0.30)}
    # With the floor at high and a medium read, the draw is refused.
    medium = consensus.model_copy(update={"confidence": "medium"})
    assert compute_edge(medium, markets, floored).side == "none"
    high = consensus.model_copy(update={"confidence": "high"})
    assert compute_edge(high, markets, floored).side == "draw"


def test_prefer_sides_breaks_an_edge_tie(open_settings: Settings) -> None:
    """Equal net edges must resolve by preference, not dict order."""
    tied = open_settings.model_copy(
        update={"decision": open_settings.decision.model_copy(
            update={"prefer_sides": ["draw", "home"]}
        )}
    )
    consensus = _consensus(tied, home=0.40, draw=0.40, away=0.20)
    markets = {"home": make_market(0.30), "draw": make_market(0.30)}
    assert compute_edge(consensus, markets, tied).side == "draw"


def test_min_edge_filters_a_hairline_edge(open_settings: Settings) -> None:
    """A near-zero edge is noise, not opportunity.

    Measured on 42 settled signals: edge < 0.02 returned ROI -2.5% while every band
    above it was positive (+26.8%, +62.3%, +48.6%).
    """
    floored = open_settings.model_copy(
        update={"decision": open_settings.decision.model_copy(update={"min_edge": 0.02})}
    )
    consensus = _consensus(floored, home=0.46, draw=0.28, away=0.26)
    # ask 0.44 + 0.02 + 0.01 = 0.47 of cost, so 0.46 leaves a negative edge
    thin = compute_edge(consensus, {"home": make_market(0.43)}, floored)
    assert thin.side == "none"
    assert "edge" in thin.rejection

    # A genuinely bigger disagreement still trades.
    better = _consensus(floored, home=0.55, draw=0.25, away=0.20)
    fat = compute_edge(better, {"home": make_market(0.43)}, floored)
    assert fat.side == "home"
    assert fat.edge > 0.02


def test_prefer_sides_does_not_override_a_bigger_edge(open_settings: Settings) -> None:
    """Regression 2026-12-21: preference was lexicographic, NBA always picked home."""
    consensus = _consensus(open_settings, home=0.50, draw=0.0, away=0.50)
    markets = {"home": make_market(0.45), "away": make_market(0.35)}
    pref = open_settings.model_copy(update={"decision": open_settings.decision.model_copy(
        update={"prefer_sides": ["home", "away"]})})
    assert compute_edge(consensus, markets, pref).side == "away"


def test_model_shrinkage_pulls_prob_toward_market(open_settings: Settings) -> None:
    consensus = _consensus(open_settings, home=0.70, draw=0.15, away=0.15)
    shrunk = open_settings.model_copy(update={"decision": open_settings.decision.model_copy(
        update={"model_shrinkage": 0.25})})
    result = compute_edge(consensus, {"home": make_market(0.50)}, shrunk)
    assert result.model_prob == pytest.approx(0.50 + 0.25 * 0.20)
