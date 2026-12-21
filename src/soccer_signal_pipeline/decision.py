"""Decision layer: pick a side, compute net edge and size it with half-Kelly.

Everything here is a pure function of its arguments plus ``settings.decision``.
No I/O, no logging, no hidden state - so it is exhaustively unit-testable.

Formulas
--------
entry         = best_ask (what you actually pay), clamped to at least the mid
edge          = model_prob - entry - fee
slippage      = charged on top when spread > threshold OR liquidity < minimum
kill switch   = spread > max_spread, or liquidity < min_spread_liquidity
b             = 1/entry - 1
f             = (model_prob * (b + 1) - 1) / b        (full Kelly, binary market)
kelly_fraction= clip(max(0, f/2), 0, max_kelly)       (half Kelly, capped)
edge <= 0     -> side "none", kelly_fraction 0

Why ``best_ask`` and not the mid: on a thin soccer book the mid can sit far from
any tradable price. A real Galatasaray draw book showed bid 0.01 / ask 0.34, so
``mid`` was 0.175 - a price nobody could buy at. Costing entry at the ask keeps
the signal honest, and ``max_spread`` rejects books too broken to trade at all.
"""

from __future__ import annotations

from typing import NamedTuple

from .config import Settings
from .models import SIDES, ConsensusResult, EdgeResult, MarketSnapshot

NO_SIDE = "none"
SINGLE_SIDED_CONFIDENCE = "low"
# Edge is a difference of probabilities that were themselves rounded, so values
# within this band of zero are numerical noise rather than a real opportunity.
EDGE_EPSILON = 1e-6


class _Candidate(NamedTuple):
    """One side evaluated against its own book."""

    side: str
    model_prob: float
    edge: float
    slippage: float
    entry: float


def entry_price(market: MarketSnapshot) -> float:
    """Price actually paid to buy this side: the ask, never below the mid."""
    return max(market.mid_price, market.best_ask)


def rejection_reason(side: str, market: MarketSnapshot, settings: Settings) -> str | None:
    """Explain why a side cannot be traded, or ``None`` when it can.

    Four gates, all about what you can actually get filled against:

    1. ``spread`` wider than the side's ceiling (stricter for draw);
    2. top-of-book size below ``min_spread_liquidity``;
    3. ``best_ask`` depth below ``min_ask_size`` - a tight quote with three shares
       behind it is not a market you can enter;
    4. ``best_ask`` outside ``[min_entry_price, max_entry_price]``. A contract
       quoted at 0.006 is one the market effectively considers settled: a model
       saying 28% then reports a huge "edge" that no counterparty believes, and in
       practice the position cannot be exited. The book, not the model, is wrong here.
    """
    cfg = settings.decision
    ceiling = cfg.spread_ceiling(side)
    if market.spread > ceiling:
        return f"spread {market.spread:.3f} > max {ceiling:.3f}"
    if market.liquidity < cfg.min_spread_liquidity:
        return f"top-of-book size {market.liquidity:.0f} < min {cfg.min_spread_liquidity:.0f}"
    floor = cfg.ask_floor(side)
    if market.ask_size < floor:
        return f"ask depth {market.ask_size:.0f} < min {floor:.0f} at {market.best_ask:.3f}"
    if market.best_ask < cfg.min_entry_price:
        return (
            f"ask {market.best_ask:.3f} below min entry {cfg.min_entry_price:.3f} "
            "(market treats this outcome as settled)"
        )
    if market.best_ask > cfg.max_entry_price:
        return (
            f"ask {market.best_ask:.3f} above max entry {cfg.max_entry_price:.3f} "
            "(too little upside left to cover costs)"
        )
    return None


def is_tradable(side: str, market: MarketSnapshot, settings: Settings) -> bool:
    """True when the book passes every rejection gate for ``side``."""
    return rejection_reason(side, market, settings) is None


def effective_slippage(market: MarketSnapshot, settings: Settings) -> float:
    """Return the slippage to charge for this book.

    The wider of ``spread > high_spread_threshold`` and ``liquidity < min_liquidity``
    triggers the punitive slippage value.

    Args:
        market: The market snapshot for the side being priced.
        settings: Supplies both slippage levels and both trigger thresholds.

    Returns:
        ``decision.slippage_high_spread`` when the book is thin or wide, else ``decision.slippage``.
    """
    cfg = settings.decision
    wide_spread = market.spread > cfg.high_spread_threshold
    thin_book = market.liquidity < cfg.min_liquidity
    return cfg.slippage_high_spread if (wide_spread or thin_book) else cfg.slippage


def half_kelly(model_prob: float, mid: float, max_kelly: float) -> float:
    """Half-Kelly stake fraction for a binary market priced at ``mid``.

    Args:
        model_prob: Our probability that the outcome resolves YES.
        mid: Current market mid price, in (0, 1).
        max_kelly: Hard cap on the returned fraction.

    Returns:
        ``clip(max(0, f/2), 0, max_kelly)``; ``0.0`` for degenerate prices.
    """
    if mid <= 0.0 or mid >= 1.0:
        # b is 0 or undefined: no finite Kelly stake is defensible.
        return 0.0
    b = 1.0 / mid - 1.0
    if b <= 0.0:  # pragma: no cover - guarded by the range check above
        return 0.0
    full = (model_prob * (b + 1.0) - 1.0) / b
    return min(max(0.0, full / 2.0), max_kelly)


def calibrated_prob(raw: float, market: MarketSnapshot, settings: Settings) -> float:
    """Shrink the raw LLM probability toward the market mid.

    Settled-sample calibration (2026-12-21, 118 predictions) put the
    Brier-optimal weight on the model-vs-market gap at only ~0.1-0.2:
    the LLM analysts have little information beyond the price and are
    systematically overconfident on the side they pick (winner's curse
    from selecting the largest gap). k=1 keeps the old raw behaviour.
    """
    k = float(settings.decision.model_shrinkage)
    return market.mid_price + k * (raw - market.mid_price)


def edge_for(
    side: str, consensus: ConsensusResult, market: MarketSnapshot, settings: Settings
) -> tuple[float, float, float]:
    """Return ``(calibrated_prob, edge, slippage)`` for one side, costing entry at the ask."""
    model_prob = calibrated_prob(consensus.model_probs.get(side), market, settings)
    slippage = effective_slippage(market, settings)
    edge = model_prob - entry_price(market) - settings.decision.fee - slippage
    return model_prob, edge, slippage


def pick_best_side(
    consensus: ConsensusResult, markets: dict[str, MarketSnapshot]
) -> tuple[str, float]:
    """Choose the tradable side with the largest ``model_prob - mid`` gap.

    Sides without a usable market are skipped. Ties keep the ``home/draw/away`` order.

    Returns:
        ``(side, raw_gap)``; ``("none", 0.0)`` when no side has a market.
    """
    best_side = NO_SIDE
    best_gap = float("-inf")
    for side in SIDES:
        market = markets.get(side)
        if market is None:
            continue
        gap = consensus.model_probs.get(side) - market.mid_price
        if gap > best_gap:
            best_side, best_gap = side, gap
    return best_side, 0.0 if best_side == NO_SIDE else best_gap


def compute_edge(
    consensus: ConsensusResult, markets: dict[str, MarketSnapshot], settings: Settings
) -> EdgeResult:
    """Turn a consensus and the available books into a concrete trade candidate.

    Args:
        consensus: Model probabilities and confidence.
        markets: Side -> book, for every side Polymarket can actually trade.
        settings: Decision thresholds (fee, slippage, liquidity, Kelly cap).

    Returns:
        The best opportunity, or ``side="none"`` with zero Kelly when no side is profitable.
    """
    missing = [s for s in SIDES if s not in markets]
    rejected = {s: rejection_reason(s, m, settings) for s, m in markets.items()}
    tradable = {s: m for s, m in markets.items() if rejected[s] is None}
    if not tradable:
        reasons = "; ".join(f"{s}: {r}" for s, r in rejected.items() if r)
        return _no_trade(consensus, settings, missing).model_copy(
            update={"rejection": reasons or "no tradable book"}
        )
    best = _best_candidate(consensus, tradable, settings)
    if best.side == NO_SIDE:
        # The book was fine, but every side was excluded by allow_sides or its
        # per-side confidence floor.
        return _no_trade(consensus, settings, missing).model_copy(
            update={"rejection": "every tradable side is filtered by policy"}
        )
    floor = max(EDGE_EPSILON, settings.decision.min_edge)
    # Longshot guard (user 2026-12-17): below 0.35 the model-vs-market gap
    # is mostly noise (measured 1/11 in 0.20-0.35), so demand a bigger
    # calibrated edge (0.015 calibrated ~ 0.06 raw gap at k=0.25).
    if best.entry < 0.35:
        floor = max(floor, 0.015)
    if best.edge <= floor:
        return _no_trade(
            consensus, settings, missing,
            model_prob=best.model_prob, market=tradable[best.side],
            edge=best.edge, slippage=best.slippage,
        ).model_copy(update={"rejection": "edge is not positive after costs"})
    return _trade(consensus, settings, best, tradable[best.side], missing)


def _best_candidate(
    consensus: ConsensusResult, markets: dict[str, MarketSnapshot], settings: Settings
) -> _Candidate:
    """Evaluate every tradable side and return the one with the largest net edge.

    Ranking is on net edge (after the fee, the ask entry price and that side's own
    slippage), not on the raw model-vs-mid gap: a side can have the widest gap and
    still be the worst trade once what you actually pay is taken into account.
    """
    candidates = [
        _Candidate(
            side=side,
            model_prob=edge_for(side, consensus, markets[side], settings)[0],
            edge=edge_for(side, consensus, markets[side], settings)[1],
            slippage=effective_slippage(markets[side], settings),
            entry=entry_price(markets[side]),
        )
        for side in _allowed_sides(markets, consensus, settings)
    ]
    if not candidates:
        # Every side was filtered out by allow_sides / the per-side confidence floor.
        return _Candidate(side=NO_SIDE, model_prob=0.0, edge=0.0, slippage=0.0, entry=0.0)
    # Edge first; prefer_sides only breaks near-ties. The old
    # lexicographic key let a preferred side win with any edge at all
    # (NBA picked home 24/30 regardless of the away edge size).
    return max(
        candidates,
        key=lambda c: (round(c.edge, 3), _preference(c.side, settings)),
    )


def _allowed_sides(
    markets: dict[str, MarketSnapshot],
    consensus: ConsensusResult,
    settings: Settings,
) -> list[str]:
    """Sides that pass ``allow_sides`` and their per-side confidence floor.

    Measured live: away went 0 wins in 9 while home went 5/11, so trading every side
    the model likes was the single biggest source of loss. These two switches let a
    side be dropped entirely, or held to a stricter confidence bar.
    """
    allowed = settings.decision.allow_sides
    floors = settings.decision.min_confidence_by_side
    rank = {"low": 0, "medium": 1, "high": 2}
    kept = []
    for side in markets:
        if allowed and side not in allowed:
            continue
        floor = floors.get(side)
        if floor is not None and rank[consensus.confidence] < rank[floor]:
            continue
        kept.append(side)
    return kept


def _preference(side: str, settings: Settings) -> int:
    """Rank a side for tie-breaking; higher wins.

    Only used when two sides offer the same net edge, which is otherwise arbitrary
    dictionary order.
    """
    prefer = settings.decision.prefer_sides
    if not prefer or side not in prefer:
        return 0
    return len(prefer) - prefer.index(side)


def _trade(
    consensus: ConsensusResult,
    settings: Settings,
    best: _Candidate,
    market: MarketSnapshot,
    missing: list[str],
) -> EdgeResult:
    """Build the actionable result for a side with a strictly positive net edge.

    Kelly is sized on the entry (ask) price, since that is the stake's cost basis;
    ``polymarket_mid`` is carried along as the market's reference quote.
    """
    return EdgeResult(
        side=best.side,  # type: ignore[arg-type]
        model_prob=best.model_prob,
        polymarket_mid=market.mid_price,
        fee=settings.decision.fee,
        slippage=best.slippage,
        edge=best.edge,
        kelly_fraction=half_kelly(best.model_prob, best.entry, settings.decision.max_kelly),
        confidence=consensus.confidence,
        missing_sides=missing,  # type: ignore[arg-type]
    )


def _no_trade(
    consensus: ConsensusResult,
    settings: Settings,
    missing: list[str],
    *,
    model_prob: float | None = None,
    market: MarketSnapshot | None = None,
    edge: float = 0.0,
    slippage: float | None = None,
) -> EdgeResult:
    """Build the flat ``none`` result, keeping the evaluated prices for the reason line.

    ``side`` is always ``"none"``: a non-positive edge is not a trade. The prices of
    the nearest candidate are preserved so the signal's ``reason`` can explain the miss.
    """
    prob = model_prob if model_prob is not None else consensus.model_probs.get("home")
    mid = market.mid_price if market is not None else 0.0
    slip = slippage if slippage is not None else settings.decision.slippage
    return EdgeResult(
        side=NO_SIDE,  # type: ignore[arg-type]
        model_prob=prob,
        polymarket_mid=mid,
        fee=settings.decision.fee,
        slippage=slip,
        edge=edge,
        kelly_fraction=0.0,
        confidence=SINGLE_SIDED_CONFIDENCE,
        missing_sides=missing,  # type: ignore[arg-type]
    )


def compute_edge_single(
    consensus: ConsensusResult, market: MarketSnapshot, settings: Settings, side: str
) -> EdgeResult:
    """Evaluate one explicit side against one book (thin wrapper over :func:`compute_edge`)."""
    return compute_edge(consensus, {side: market}, settings)


__all__ = [
    "NO_SIDE",
    "compute_edge",
    "compute_edge_single",
    "edge_for",
    "effective_slippage",
    "half_kelly",
    "pick_best_side",
]

