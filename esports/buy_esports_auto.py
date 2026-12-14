#!/usr/bin/env python3
"""Auto live-buy esports value plays, 5 shares (Ryan 2026-12-14 standing rule).

Reads the newest outputs/predictions_*.json; for each BUY_A/BUY_B with
edge_threshold_met whose slug has no live order yet, places a 5-share taker
limit at picked-side price + 0.02 (capped at fair - 0.02). Skips decided
markets (price >=0.98/<=0.02) and matches started >30 min ago.
Dedupe ledger: signals_live/live_orders.jsonl (written by LiveTrader).
"""
import glob, json, subprocess, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path("/home/hatch/workspace/ssp")
ESPORTS = Path("/home/hatch/workspace/esports")
sys.path.insert(0, str(ROOT / "src"))


def gamma_market(slug):
    out = subprocess.run(["curl", "-s", "--max-time", "30",
        f"https://gamma-api.polymarket.com/markets?slug={slug}"],
        capture_output=True, text=True)
    try:
        ms = json.loads(out.stdout)
        return ms[0] if ms else None
    except Exception:
        return None


def main():
    files = sorted(glob.glob(str(ESPORTS / "outputs" / "predictions_*.json")))
    if not files:
        print("no predictions file"); return 0
    data = json.load(open(files[-1]))
    rows = data if isinstance(data, list) else data.get("predictions", [])
    ledger = ESPORTS / "signals_live" / "live_orders.jsonl"
    bought = set()
    if ledger.exists():
        for line in ledger.read_text().splitlines():
            if line.strip():
                bought.add(json.loads(line)["slug"])
    now = datetime.now(timezone.utc)

    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.live_trading import LiveTrader
    from soccer_signal_pipeline.polymarket import PolymarketClient
    from soccer_signal_pipeline.results import Prediction

    settings = load_settings(ROOT / "config" / "default.yaml")
    live_cfg = settings.live.model_copy(update={
        "shares_per_order": 5.0, "maker_mode": True, "tiered_sizing": False})
    client = PolymarketClient(load_settings(ROOT / "config" / "nba.yaml"), mode="live")
    trader = LiveTrader(live_cfg, ESPORTS / "signals_live")

    for r in rows:
        if not r.get("edge_threshold_met") or r.get("recommendation") not in ("BUY_A", "BUY_B"):
            continue
        m = r["match"]; slug = m["slug"]
        if slug in bought:
            print(f"skip {slug}: already bought"); continue
        start = m.get("start_time")
        if start:
            st = datetime.fromisoformat(start.replace("Z", "+00:00"))
            if now > st + timedelta(minutes=30):
                print(f"skip {slug}: started {start}"); continue
        buy_a = r["recommendation"] == "BUY_A"
        fair = r["series_win_prob_a"] if buy_a else 1 - r["series_win_prob_a"]
        price = r["market_price_a"] if buy_a else 1 - r["market_price_a"]
        if price >= 0.98 or price <= 0.02:
            print(f"skip {slug}: decided price {price}"); continue
        gm = gamma_market(slug)
        if not gm or gm.get("closed"):
            print(f"skip {slug}: market closed/missing"); continue
        tokens = json.loads(gm["clobTokenIds"])
        token = tokens[0] if buy_a else tokens[1]
        limit = round(min(price - 0.01, fair - 0.02), 3)  # maker: rest 1c below market, 0 fee
        if limit <= 0.02:
            print(f"skip {slug}: limit {limit} too low"); continue
        try:
            snap = client._to_snapshot(client._fetch_book(token), "home")
        except Exception as exc:
            print(f"{slug}: book fail {exc}"); snap = None
        pred = Prediction(slug=slug, match=f"{m['team_a']} vs {m['team_b']} ({m['game']})",
            side="home", model_prob=round(fair, 4), entry_price=limit,
            confidence="medium" if r["confidence"] >= 0.55 else "low",
            made_at=now.isoformat(), mode="live",
            edge=round(fair - price, 4), kickoff=start)
        intent = trader.on_signal(pred, snap, token, is_position=True)
        print(f"LIVE BUY {slug} {'A' if buy_a else 'B'} 5 @ {limit} "
              f"order={intent.order_id} status={intent.order_status} blocked={intent.blocked_reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
