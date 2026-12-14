"""Place live (real-money) orders for pending NBA predictions at minimum size.

Ryan 2026-12-08 08:47: "NBA 新预测都買入最低股數實盤測試"
- Minimum shares = 5 (Polymarket limit-order minimum).
- Uses the soccer live config (funder, V2 client, SOCKS proxy) with
  shares_per_order overridden to 5.0.
- Intents are recorded in signals_nba/live_orders.jsonl (separate from soccer),
  so soccer idempotency/exposure accounting is untouched.
- Safety rails from LiveTrader apply: daily loss cap, open exposure cap,
  live cash check, market minimum order size.
- Run: NO_PROXY=localhost,127.0.0.1 .venv/bin/python buy_nba_live.py
  (tunnel must be up; the trader checks it before building the client).
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

TEAMS = {
    "nba-gsw-nop-2026-12-07": ("Warriors", "Pelicans"),
    "nba-mia-ind-2026-12-07": ("Heat", "Pacers"),
    "nba-bkn-chi-2026-12-07": ("Nets", "Bulls"),
    "nba-bos-atl-2026-12-08": ("Celtics", "Hawks"),
    "nba-por-dal-2026-12-10": ("Trail Blazers", "Mavericks"),
    "nba-okc-phx-2026-12-10": ("Thunder", "Suns"),
    "nba-den-gsw-2026-12-10": ("Nuggets", "Warriors"),
}

MIN_SHARES = 5.0


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "slugs", nargs="*", help="only retry these prediction slugs (default: all pending)"
    )
    args = parser.parse_args()
    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.live_trading import LiveTrader
    from soccer_signal_pipeline.models import MatchRequest
    from soccer_signal_pipeline.polymarket import PolymarketClient
    from soccer_signal_pipeline.results import Prediction

    soccer_settings = load_settings(ROOT / "config" / "default.yaml")
    live_cfg = soccer_settings.live.model_copy(
        update={"shares_per_order": MIN_SHARES, "tiered_sizing": False}
    )
    nba_settings = load_settings(ROOT / "config" / "nba.yaml")
    client = PolymarketClient(nba_settings, mode="live")
    trader = LiveTrader(live_cfg, ROOT / "signals_nba")

    rows = [
        json.loads(line)
        for line in open(ROOT / "signals_nba" / "predictions.jsonl")
        if line.strip()
    ]
    pending = [r for r in rows if r.get("outcome") is None]
    if args.slugs:
        pending = [r for r in pending if r["slug"] in set(args.slugs)]
    print(f"pending NBA predictions: {len(pending)}")
    for r in pending:
        slug = r["slug"]
        home, away = TEAMS[slug]
        req = MatchRequest(home_team=home, away_team=away, polymarket_slug=slug)
        try:
            token, is_position = client.resolve_side_asset(req, "home")
        except Exception as exc:
            print(f"{slug}: TOKEN FAIL {type(exc).__name__}: {exc}")
            continue
        try:
            snap = client.get_mid_price(slug, "home", home_team=home, away_team=away)
        except Exception as exc:
            print(f"{slug}: BOOK FAIL {type(exc).__name__}: {exc}")
            snap = None
        pred = Prediction(**{k: v for k, v in r.items() if k in Prediction.__dataclass_fields__})
        intent = trader.on_signal(pred, snap, token, is_position=is_position)
        if intent is None:
            print(f"{slug}: trader disabled / invalid entry, skipped")
            continue
        print(
            f"{slug} | {r['match']} home @ {r['entry_price']} x {MIN_SHARES:.0f} "
            f"(${MIN_SHARES * r['entry_price']:.2f}) "
            f"route={'V3-position' if is_position else 'V2-token'} | "
            f"order_id={intent.order_id} status={intent.order_status} "
            f"blocked={intent.blocked_reason} | {intent.note}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
