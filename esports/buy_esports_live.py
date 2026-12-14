"""Place live (real-money) orders for the two clean esports value plays.

Ryan 2026-12-10 ~19:38: "電競這2但買上最低股數實盤"
- The 2 = FUT vs NAVI and FURIA vs Spirit (19:20 round value plays).
  G2 vs NIP is EXCLUDED (suspect: market 0.9995, match already started).
- Minimum shares = 5 (Polymarket limit-order minimum; NBA manual precedent).
- Maker mode OFF (taker limit at entry, NBA manual-buy precedent):
  FUT kicks off 20:00, a resting maker order risks no fill.
- Token IDs are the Gamma series-market Yes tokens, verified against
  Gamma before this script was written.
- Intents go to ~/workspace/esports/signals_live/live_orders.jsonl
  (separate from soccer/NBA ledgers).
- Run: NO_PROXY=localhost,127.0.0.1 .venv/bin/python buy_esports_live.py
  (tunnel must be up; verified exit 0 at ~19:40).
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/home/hatch/workspace/ssp")
ESPORTS = Path("/home/hatch/workspace/esports")
sys.path.insert(0, str(ROOT / "src"))

MIN_SHARES = 5.0

BETS = [
    {
        "slug": "esports-fut-navi-2026-12-10",
        "match": "FUT Esports vs Natus Vincere",
        "side": "home",
        "entry_price": 0.495,
        "model_prob": 0.5599,
        "edge": 0.0649,
        "kickoff": "2026-12-10T20:00:00+08:00",
        "token_id": "454884268256053128052632466890216745517636627006265983570981035296801423360",
    },
    {
        "slug": "esports-furia-ts7-2026-12-11",
        "match": "FURIA vs Spirit",
        "side": "home",
        "entry_price": 0.515,
        "model_prob": 0.5896,
        "edge": 0.0746,
        "kickoff": "2026-12-11T20:00:00+08:00",
        "token_id": "747921247543481632931576307790588580630641755632817666420376361163248631808",
    },
]


def main() -> int:
    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.live_trading import LiveTrader
    from soccer_signal_pipeline.polymarket import PolymarketClient
    from soccer_signal_pipeline.results import Prediction

    soccer_settings = load_settings(ROOT / "config" / "default.yaml")
    live_cfg = soccer_settings.live.model_copy(
        update={"shares_per_order": MIN_SHARES, "maker_mode": False, "tiered_sizing": False}
    )
    nba_settings = load_settings(ROOT / "config" / "nba.yaml")
    client = PolymarketClient(nba_settings, mode="live")
    out_dir = ESPORTS / "signals_live"
    trader = LiveTrader(live_cfg, out_dir)

    made_at = datetime.now(timezone.utc).isoformat()
    for bet in BETS:
        try:
            book = client._fetch_book(bet["token_id"])
            snap = client._to_snapshot(book, "home")
            print(f"{bet['slug']}: book best_bid={snap.best_bid} best_ask={snap.best_ask} ask_size={snap.ask_size}")
        except Exception as exc:
            print(f"{bet['slug']}: BOOK FAIL {type(exc).__name__}: {exc}")
            snap = None
        pred = Prediction(
            slug=bet["slug"],
            match=bet["match"],
            side=bet["side"],
            model_prob=bet["model_prob"],
            entry_price=bet["entry_price"],
            confidence="medium",
            made_at=made_at,
            mode="live",
            edge=bet["edge"],
            kickoff=bet["kickoff"],
        )
        # V2 markets (Gamma version == "v2", clobTokenIds == positionIds):
        # orders route via position_id / Exchange V3, NOT token_id.
        # is_position=False signs against the wrong exchange and CLOB
        # rejects with "invalid POLY_1271 signature" (Celtics, 2026-12-08;
        # same error hit both orders on the first attempt here, 19:41).
        intent = trader.on_signal(pred, snap, bet["token_id"], is_position=True)
        if intent is None:
            print(f"{bet['slug']}: trader disabled / invalid entry, skipped")
            continue
        print(
            f"{bet['slug']} | {bet['match']} home @ {bet['entry_price']} x {MIN_SHARES:.0f} "
            f"(${MIN_SHARES * bet['entry_price']:.2f}) | "
            f"order_id={intent.order_id} status={intent.order_status} "
            f"blocked={intent.blocked_reason} | {intent.note}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
