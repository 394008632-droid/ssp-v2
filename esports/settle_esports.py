#!/usr/bin/env python3
"""
電競模擬結算器 (v3)
==================
讀取 outputs/predictions_*.json 的全部預測, 對已結束的市場查 Gamma
判定勝負, 只結算 BUY_A / BUY_B 且 edge 達標的價值單 (模擬 1U/單),
把結果追加到 settlements.jsonl, 並印出累計戰績。

結算規則 (每單 1U):
- BUY_A: 入場價 = market_price_a; A 贏 -> 賺 (1-p)/p, A 輸 -> -1
- BUY_B: 入場價 = 1 - market_price_a; B 贏 -> 賺 (1-p)/p, B 輸 -> -1
- HOLD / AVOID 不計分 (模擬不下注)
- 市場未關閉 -> 跳過, 下次再查
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
OUT_DIR = BASE / "outputs"
LEDGER = BASE / "settlements.jsonl"
GAMMA = "https://gamma-api.polymarket.com"


def _load_settled_keys() -> set:
    keys = set()
    if LEDGER.exists():
        for line in LEDGER.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                keys.add((str(d.get("market_id")), d.get("side")))
            except Exception:
                continue
    return keys


def _fetch_market(event_id: str, market_id: str):
    """返回 (closed, winner_idx) 或 (None, None); winner_idx 0=A, 1=B"""
    try:
        r = requests.get(f"{GAMMA}/events", params={"id": event_id}, timeout=20)
        r.raise_for_status()
        events = r.json()
        if not isinstance(events, list) or not events:
            return None, None
        for m in events[0].get("markets") or []:
            if str(m.get("id")) != str(market_id):
                continue
            if not m.get("closed"):
                return False, None
            try:
                prices = json.loads(m.get("outcomePrices") or "[0.5,0.5]")
                p0, p1 = float(prices[0]), float(prices[1])
            except Exception:
                return None, None
            if p0 >= 0.99 and p1 <= 0.01:
                return True, 0
            if p1 >= 0.99 and p0 <= 0.01:
                return True, 1
            return True, (0 if p0 > p1 else 1)
        return None, None
    except Exception:
        return None, None


def settle() -> dict:
    settled_keys = _load_settled_keys()
    files = sorted(OUT_DIR.glob("predictions_*.json"))
    new_rows = []
    checked = 0
    for f in files:
        try:
            preds = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        run_id = f.stem.replace("predictions_", "")
        for pr in preds:
            if pr.get("recommendation") not in ("BUY_A", "BUY_B"):
                continue
            if not pr.get("edge_threshold_met"):
                continue
            # 只結算 v3 真實數據預測; v2 的 mock 行沒有 data_quality, 直接排除
            if pr.get("data_quality", "") not in ("real", "partial", "nodata"):
                continue
            if pr.get("model") == "mock":
                continue
            m = pr["match"]
            key = (str(m["market_id"]), pr["recommendation"])  # first signal per market/side only; re-predictions must not re-settle
            if key in settled_keys:
                continue
            checked += 1
            closed, winner = _fetch_market(str(m["event_id"]), str(m["market_id"]))
            if not closed:
                continue
            side = pr["recommendation"]
            entry = float(pr["market_price_a"]) if side == "BUY_A" else 1.0 - float(pr["market_price_a"])
            won = (winner == 0 and side == "BUY_A") or (winner == 1 and side == "BUY_B")
            pnl = round((1 - entry) / entry, 4) if won else -1.0
            row = {
                "settled_at": datetime.now(timezone.utc).isoformat(),
                "run_id": run_id,
                "event_id": str(m["event_id"]),
                "market_id": str(m["market_id"]),
                "game": m["game"],
                "teams": f"{m['team_a']} vs {m['team_b']}",
                "side": side,
                "entry": round(entry, 4),
                "outcome": "win" if won else "loss",
                "pnl_per_unit": pnl,
                "data_quality": pr.get("data_quality", ""),
                "edge": pr.get("edge_a") if side == "BUY_A" else -(pr.get("edge_a") or 0),
            }
            new_rows.append(row)
            settled_keys.add(key)
            time.sleep(0.3)
    if new_rows:
        with open(LEDGER, "a", encoding="utf-8") as f:
            for row in new_rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # 累計戰績
    all_rows = []
    if LEDGER.exists():
        for line in LEDGER.read_text(encoding="utf-8").splitlines():
            try:
                all_rows.append(json.loads(line))
            except Exception:
                continue
    # Historical ledger has duplicate settlements per market (pre-2026-12-21
    # dedupe key included run_id); summary counts first per market/side.
    seen_keys = set(); deduped = []
    for r in all_rows:
        k = (str(r.get("market_id")), r.get("side"))
        if k in seen_keys: continue
        seen_keys.add(k); deduped.append(r)
    all_rows = deduped
    wins = sum(1 for r in all_rows if r["outcome"] == "win")
    losses = len(all_rows) - wins
    total_pnl = round(sum(r["pnl_per_unit"] for r in all_rows), 2)
    summary = {
        "checked_open": checked,
        "newly_settled": len(new_rows),
        "total_settled": len(all_rows),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(all_rows), 3) if all_rows else None,
        "total_pnl_per_unit": total_pnl,
        "roi": round(total_pnl / len(all_rows), 3) if all_rows else None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    for r in new_rows:
        print(f"  settled: {r['game']} {r['teams']} {r['side']} @ {r['entry']} -> "
              f"{r['outcome']} {r['pnl_per_unit']:+.2f}U [{r['data_quality']}]")
    return summary


if __name__ == "__main__":
    settle()
