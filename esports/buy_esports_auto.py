#!/usr/bin/env python3
"""Auto live-buy esports value plays, 5 shares (Ryan 2026-12-14 standing rule).

Reads the newest outputs/predictions_*.json; for each BUY_A/BUY_B with
edge_threshold_met whose slug has no live order yet, places a 5-share taker
limit at picked-side price + 0.02 (capped at fair - 0.02). Skips decided
markets (price >=0.98/<=0.02) and matches started >30 min ago.
Dedupe ledger: signals_live/live_orders.jsonl (written by LiveTrader).
"""
import glob, json, math, subprocess, sys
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
    # Newest by mtime, not filename: run_id uses local time, so a VM
    # timezone change can make newer files sort before older ones.
    files = sorted(glob.glob(str(ESPORTS / "outputs" / "predictions_*.json")),
                   key=lambda p: Path(p).stat().st_mtime)
    if not files:
        print("no predictions file"); return 0
    data = json.load(open(files[-1]))
    rows = data if isinstance(data, list) else data.get("predictions", [])
    ledger = ESPORTS / "signals_live" / "live_orders.jsonl"
    bought = set()
    if ledger.exists():
        for line in ledger.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                # Blocked intents (no order_id) are not buys; allow retry.
                if row.get("order_id"):
                    bought.add(row["slug"])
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


    # convert pass: resting maker unfilled within 30 min of start -> cancel + taker
    from py_clob_client_v2.clob_types import OrderPayload
    rows_ledger = []
    if ledger.exists():
        rows_ledger = [json.loads(l) for l in ledger.read_text().splitlines() if l.strip()]
    for row in rows_ledger:
        if row.get("converted_from_order_id") or not row.get("order_id"):
            continue
        if any(r.get("converted_from_order_id") == row["order_id"] for r in rows_ledger):
            continue
        kickoff = row.get("kickoff")
        if not kickoff:
            continue
        st = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
        if not (st - timedelta(minutes=30) <= now < st):
            continue
        try:
            order = trader._get_client().get_order(row["order_id"])
        except Exception:
            order = None
        if not order or order.get("status") not in ("LIVE", "OPEN"):
            continue
        if float(order.get("size_matched") or 0) >= float(order.get("original_size") or 5):
            continue
        trader._get_client().cancel_order(OrderPayload(orderID=row["order_id"]))
        fair = row.get("model_prob") or 0.55
        cap = round(fair - 0.02, 3)
        try:
            snap = client._to_snapshot(client._fetch_book(row["token_id"]), "home")
            ask = snap.best_ask
        except Exception:
            snap, ask = None, None
        if ask is None or ask > cap:
            print(f"convert skip {row['slug']}: ask {ask} > cap {cap}, stays cancelled")
            continue
        taker_cfg = live_cfg.model_copy(update={"maker_mode": False, "shares_per_order": float(row.get("shares") or 5.0)})
        taker = LiveTrader(taker_cfg, ESPORTS / "signals_live")
        pred = Prediction(slug=row["slug"] + "-conv", match=row["match"], side="home",
            model_prob=fair, entry_price=cap, confidence=row.get("confidence") or "medium",
            made_at=now.isoformat(), mode="live", edge=row.get("edge"), kickoff=kickoff)
        intent = taker.on_signal(pred, snap, row["token_id"], is_position=True)
        print(f"CONVERTED {row['slug']} taker 5 @ {cap} order={intent.order_id} status={intent.order_status}")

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
        # User 2026-12-17: low-price value plays auto-increase shares to
        # meet Polymarket's $1 minimum order value (risk stays ~$1).
        shares = max(5.0, float(math.ceil(1.0 / limit)))
        order_trader = LiveTrader(
            live_cfg.model_copy(update={"shares_per_order": shares}),
            ESPORTS / "signals_live")
        pred = Prediction(slug=slug, match=f"{m['team_a']} vs {m['team_b']} ({m['game']})",
            side="home", model_prob=round(fair, 4), entry_price=limit,
            confidence="medium" if r["confidence"] >= 0.55 else "low",
            made_at=now.isoformat(), mode="live",
            edge=round(fair - price, 4), kickoff=start)
        intent = order_trader.on_signal(pred, snap, token, is_position=True)
        print(f"LIVE BUY {slug} {'A' if buy_a else 'B'} {shares:g} @ {limit} "
              f"order={intent.order_id} status={intent.order_status} blocked={intent.blocked_reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
