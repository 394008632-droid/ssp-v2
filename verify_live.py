"""Verify the decision layer against REAL Polymarket order books.

Usage:
    python verify_live.py <event-slug> <home team> <away team>
    python verify_live.py                 # auto-discovers a live soccer event

No mock prices: every mid, spread and liquidity figure comes from the live CLOB.
The point is to show what the cost/liquidity logic does on a real, often very
thin football book.
"""

from __future__ import annotations

import sys

import httpx

from soccer_signal_pipeline.config import Settings, load_settings
from soccer_signal_pipeline.consensus import build_consensus
from soccer_signal_pipeline.decision import compute_edge, effective_slippage
from soccer_signal_pipeline.errors import MarketUnavailable
from soccer_signal_pipeline.models import (
    MatchRequest,
    ProbTriple,
    TacticsResult,
    VerifyResult,
)
from soccer_signal_pipeline.polymarket import (
    GAMMA_BASE_URL,
    PolymarketClient,
    match_sides_to_markets,
)

SPREAD_COLUMNS = ("side", "mid", "bid", "ask", "spread", "liq", "slip")


def event_mode(settings: Settings) -> Settings:
    """Settings switched to event mode (the shape real match events use)."""
    return settings.model_copy(
        update={"market": settings.market.copy(update={"mode": "event"})}
    )


def fetch_event(slug: str) -> dict:
    """Load one event payload from the Gamma API."""
    data = httpx.get(f"{GAMMA_BASE_URL}/events", params={"slug": slug}, timeout=60).json()
    if not data:
        raise SystemExit(f"no Polymarket event with slug {slug!r}")
    return data[0]


def split_title(title: str) -> tuple[str, str]:
    """Split ``"Team A vs. Team B"`` into the two team names."""
    if " vs. " not in title:
        raise SystemExit(f"event title is not a match: {title!r}")
    home, away = title.split(" vs. ", 1)
    return home.strip(), away.strip()


def discover_event(client: PolymarketClient) -> tuple[dict, str, str]:
    """Find the first live soccer event whose sides can all be priced."""
    events = httpx.get(
        f"{GAMMA_BASE_URL}/events",
        params={"limit": 200, "closed": "false", "tag_slug": "soccer",
                "order": "endDate", "ascending": "true"},
        timeout=60,
    ).json()
    for event in events:
        title = event.get("title", "")
        if " vs. " not in title:
            continue
        home, away = split_title(title)
        if not match_sides_to_markets_safe(event.get("markets") or [], home, away, event["slug"]):
            continue
        try:
            client.get_market_snapshots(
                MatchRequest(home_team=home, away_team=away, polymarket_slug=event["slug"])
            )
        except MarketUnavailable:
            continue
        return event, home, away
    raise SystemExit("no live soccer event with readable books found right now")


def match_sides_to_markets_safe(
    markets: list[dict], home: str, away: str, slug: str
) -> bool:
    """True when the three sides map cleanly onto the event's markets."""
    try:
        match_sides_to_markets(markets, home, away, slug)
    except MarketUnavailable:
        return False
    return True


def print_books(snapshots: dict, settings: Settings) -> None:
    """Print one row per tradable side."""
    print(f"{'side':6s} {'mid':>8s} {'bid':>8s} {'ask':>8s} {'spread':>8s} {'liq':>9s} {'slip':>6s}")
    for side, snap in snapshots.items():
        slip = effective_slippage(snap, settings)
        print(
            f"{side:6s} {snap.mid_price:8.4f} {snap.best_bid:8.4f} {snap.best_ask:8.4f} "
            f"{snap.spread:8.4f} {snap.liquidity:9.1f} {slip:6.3f}"
        )


def model_view(home_mid: float) -> tuple[TacticsResult, VerifyResult]:
    """Two estimates sitting just above the real mid, to isolate the cost logic."""
    tactics = TacticsResult(
        tactics_summary="verification run against the live order book",
        win_prob_adjustment=0.0,
        initial_probs=ProbTriple(home=min(0.9, home_mid + 0.03), draw=0.25, away=1 - min(0.9, home_mid + 0.03) - 0.25),
    )
    verify = VerifyResult(
        probs=ProbTriple(home=min(0.9, home_mid + 0.02), draw=0.27, away=1 - min(0.9, home_mid + 0.02) - 0.27),
        method="verification",
        assumption="model probability set just above the real mid price",
    )
    return tactics, verify


def main(argv: list[str]) -> int:
    """Run the verification and print the report."""
    settings = event_mode(load_settings(load_env_file=False))
    client = PolymarketClient(settings, mode="live")
    if len(argv) >= 4:
        slug, home, away = argv[1], argv[2], argv[3]
        event = fetch_event(slug)
    else:
        event, home, away = discover_event(client)
        slug = event["slug"]

    print(f"event : {slug}")
    print(f"match : {home} vs {away}")
    print(f"ends  : {event.get('endDate', '?')}\n")

    req = MatchRequest(home_team=home, away_team=away, polymarket_slug=slug)
    snapshots = client.get_market_snapshots(req)
    print_books(snapshots, settings)

    home_mid = snapshots["home"].mid_price if "home" in snapshots else 0.5
    tactics, verify = model_view(home_mid)
    consensus = build_consensus(tactics, verify, settings)
    edge = compute_edge(consensus, snapshots, settings)

    print()
    print(f"consensus : {consensus.confidence} (max analyst gap {consensus.max_divergence:.3f})")
    print(f"side      : {edge.side}")
    print(f"edge      : {edge.edge:+.4f}  = model {edge.model_prob:.3f} - mid "
          f"{edge.polymarket_mid:.3f} - fee {edge.fee:.3f} - slip {edge.slippage:.3f}")
    print(f"kelly     : {edge.kelly_fraction:.4f}")
    print()
    if edge.side == "none":
        print("VERDICT: no trade. The live book is too wide or too thin for this edge,")
        print("         which is the liquidity guard working exactly as designed.")
    else:
        print("VERDICT: this edge would clear costs on the live book.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
