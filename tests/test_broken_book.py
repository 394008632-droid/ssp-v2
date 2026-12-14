"""Broken-book protection: the mid is not a price anyone can buy at."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from soccer_signal_pipeline.config import DecisionCfg, Settings
from soccer_signal_pipeline.consensus import build_consensus
from soccer_signal_pipeline.decision import (
    compute_edge,
    entry_price,
    is_tradable,
    rejection_reason,
)
from soccer_signal_pipeline.models import MarketSnapshot

from .conftest import make_tactics, make_verify

FIXED_NOW = datetime(2026, 10, 31, tzinfo=UTC)


def _book(
    bid: float, ask: float, *, bid_size: float = 900.0, ask_size: float = 900.0
) -> MarketSnapshot:
    """Build a book from explicit bid/ask and per-side depth."""
    return MarketSnapshot(
        mid_price=(bid + ask) / 2.0,
        best_bid=bid,
        best_ask=ask,
        spread=ask - bid,
        liquidity=bid_size + ask_size,
        bid_size=bid_size,
        ask_size=ask_size,
        fetched_at=FIXED_NOW,
    )


def _consensus(settings: Settings, home: float = 0.47, draw: float = 0.28, away: float = 0.25):
    """Identical tactics and verify views, so only the book drives the decision."""
    return build_consensus(
        make_tactics(home, draw, away), make_verify(home, draw, away), settings
    )


def test_real_broken_draw_book_is_rejected(settings: Settings) -> None:
    """The actual Galatasaray draw book (bid 0.01 / ask 0.34) must not trade.

    Its mid is 0.175, which looks like a 0.08 edge against a 0.26 model - but the
    only price you can buy at is 0.34, which is a loss.
    """
    book = _book(0.01, 0.34)
    assert is_tradable("draw", book, settings) is False
    assert "spread" in (rejection_reason("draw", book, settings) or "")
    consensus = _consensus(settings, home=0.30, draw=0.45, away=0.25)
    result = compute_edge(consensus, {"home": _book(0.45, 0.47), "draw": book}, settings)
    assert result.side != "draw"
    assert result.edge < 0.10


def test_entry_price_is_ask_not_mid() -> None:
    """Buying costs the ask; the mid is only a reference."""
    book = _book(0.20, 0.60)
    assert entry_price(book) == pytest.approx(0.60)
    assert book.mid_price == pytest.approx(0.40)


def test_near_zero_ask_is_rejected(settings: Settings) -> None:
    """A book quoting 0.006 is settled in the market's eyes, not an edge.

    Seen live: a model said the draw was 28% while the book offered it at 0.006,
    which produced a fake +0.229 edge. Nothing would fill at that price and the
    position could not be exited, so the side must be refused.
    """
    dead = _book(0.004, 0.006, bid_size=2000.0, ask_size=2000.0)
    reason = rejection_reason("draw", dead, settings)
    assert reason is not None
    assert "below min entry" in reason
    result = compute_edge(_consensus(settings, home=0.40, draw=0.45, away=0.15), {"draw": dead}, settings)
    assert result.side == "none"


def test_near_one_ask_is_rejected(settings: Settings) -> None:
    """At 0.99 there is no upside left after fee and slippage."""
    almost_certain = _book(0.98, 0.99, bid_size=5000.0, ask_size=5000.0)
    reason = rejection_reason("home", almost_certain, settings)
    assert reason is not None
    assert "above max entry" in reason


def test_normal_prices_pass_the_band(open_settings: Settings) -> None:
    """The band must not reject ordinary prices."""
    for price in (0.05, 0.25, 0.50, 0.75, 0.95):
        book = _book(price - 0.005, price + 0.005, bid_size=5000.0, ask_size=5000.0)
        assert rejection_reason("home", book, open_settings) is None, price


def test_draw_ceiling_is_a_sanity_gate(open_settings: Settings) -> None:
    """The draw ceiling is a sanity gate, not an edge filter.

    Football draw books run 0.33-0.99 wide; a 0.10 ceiling rejected nearly every
    real draw market before any data justified it. It stays bounded, though: a
    0.55-wide book is still refused.
    """
    ceiling = open_settings.decision.spread_ceiling("draw")
    assert ceiling >= 0.18, "too strict to ever admit a real draw book"
    moderate = _book(0.40, 0.55)  # spread 0.15 -> allowed for draw
    assert is_tradable("draw", moderate, open_settings) is True
    broken = _book(0.01, 0.56)  # spread 0.55 -> still refused
    assert is_tradable("draw", broken, open_settings) is False


def test_wide_spread_kill_switch(settings: Settings) -> None:
    """A spread above the side's ceiling rejects it outright."""
    wide = _book(0.30, 0.60)  # spread 0.30
    assert is_tradable("home", wide, settings) is False
    acceptable = _book(0.40, 0.48)  # spread 0.08
    assert is_tradable("home", acceptable, settings) is True


def test_thin_ask_depth_is_rejected(settings: Settings) -> None:
    """A tight quote with almost nothing on the ask cannot fill an order."""
    floor = settings.decision.ask_floor("home")
    thin_ask = _book(0.44, 0.46, bid_size=5000.0, ask_size=floor / 4)
    reason = rejection_reason("home", thin_ask, settings)
    assert reason is not None
    assert "ask depth" in reason
    deep_ask = _book(0.44, 0.46, bid_size=5000.0, ask_size=floor * 4)
    assert is_tradable("home", deep_ask, settings) is True


def test_draw_ask_floor_is_lower_than_home(open_settings: Settings) -> None:
    """A draw book is thinner, so its floor must not be as high as the win markets."""
    assert open_settings.decision.ask_floor("draw") <= open_settings.decision.ask_floor("home")
    depth = (open_settings.decision.ask_floor("draw") + open_settings.decision.ask_floor("home")) / 2
    book = _book(0.25, 0.30, bid_size=5000.0, ask_size=depth)
    assert is_tradable("draw", book, open_settings) is True
    assert is_tradable("home", book, open_settings) is False


def test_thin_bid_only_book_still_passes_size_gate(settings: Settings) -> None:
    """Sizes are gated separately: a deep ask with a thin bid is still buyable."""
    floor = settings.decision.ask_floor("home")
    book = _book(0.44, 0.46, bid_size=1.0, ask_size=floor * 4)
    assert book.liquidity >= settings.decision.min_spread_liquidity
    assert is_tradable("home", book, settings) is True


def test_empty_book_kill_switch(settings: Settings) -> None:
    """Too little top-of-book size cannot absorb an order."""
    empty = _book(0.44, 0.46, bid_size=10.0, ask_size=10.0)
    assert is_tradable("home", empty, settings) is False


def test_all_books_broken_means_no_trade(settings: Settings) -> None:
    """When every side has an untradeable book the result is a flat none."""
    markets = {
        "home": _book(0.001, 0.998),
        "draw": _book(0.01, 0.34),
        "away": _book(0.01, 0.99),
    }
    result = compute_edge(_consensus(settings), markets, settings)
    assert result.side == "none"
    assert result.kelly_fraction == 0.0
    assert result.rejection  # an explanation is always attached


def test_a_healthy_book_still_trades(open_settings: Settings) -> None:
    """The guard must not block a genuinely good book."""
    healthy = _book(0.40, 0.42)
    assert is_tradable("home", healthy, open_settings) is True
    result = compute_edge(_consensus(open_settings), {"home": healthy}, open_settings)
    assert result.side == "home"
    assert result.edge == pytest.approx(0.47 - 0.42 - 0.02 - 0.01)
    assert result.kelly_fraction > 0
    assert result.rejection == ""


def test_kelly_is_sized_on_the_ask(settings: Settings) -> None:
    """A wider book yields a smaller stake at the same model probability."""
    consensus = _consensus(settings)
    tight = compute_edge(consensus, {"home": _book(0.40, 0.42)}, settings)
    wider = compute_edge(consensus, {"home": _book(0.40, 0.45)}, settings)
    assert wider.kelly_fraction <= tight.kelly_fraction


def test_negative_edge_reports_a_reason(settings: Settings) -> None:
    """A tradeable book with no edge still explains itself."""
    result = compute_edge(_consensus(settings), {"home": _book(0.60, 0.62)}, settings)
    assert result.side == "none"
    assert "edge" in result.rejection


def test_scalar_max_spread_applies_to_all_sides() -> None:
    """A bare number in YAML is shorthand for one ceiling everywhere."""
    cfg = DecisionCfg.model_validate(
        {
            "fee": 0.02, "slippage": 0.01, "slippage_high_spread": 0.03,
            "high_spread_threshold": 0.02, "min_liquidity": 500, "max_kelly": 0.03,
            "max_spread": 0.20,
        }
    )
    assert cfg.spread_ceiling("draw") == pytest.approx(0.20)
    assert cfg.spread_ceiling("home") == pytest.approx(0.20)


def test_max_spread_must_exceed_slippage_threshold() -> None:
    """A config where the hard reject beats the slippage switch is rejected."""
    with pytest.raises(ValueError, match="max_spread"):
        DecisionCfg.model_validate(
            {
                "fee": 0.02, "slippage": 0.01, "slippage_high_spread": 0.03,
                "high_spread_threshold": 0.05, "min_liquidity": 500, "max_kelly": 0.03,
                "max_spread": {"home": 0.04, "draw": 0.04, "away": 0.04},
            }
        )
