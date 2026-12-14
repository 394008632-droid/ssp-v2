#!/usr/bin/env python3
"""Whale watch: daily snapshot of Polymarket wallet
0x5268527977f700f9bf9b6d5cd843859e4e70135d (\"Powerless-Savannah\" / HomeRunHazard).

What it trades (verified 2026-12-10): US sports only (NCAA basketball, NBA,
NFL, NHL), mostly spreads + totals, ~500 positions, ~$286K entry cost.
Purpose: accumulate settled-performance evidence so Ryan can decide later
whether spread/totals simulation is worth building. This script only
observes public data; it never places orders, never copies trades.

Usage: NO_PROXY=localhost,127.0.0.1 .venv/bin/python whale_watch.py
Output: snapshots + summary JSONL under the SSP goal's hidden_files.
Exit 0 even when the tunnel/fetch fails (a missed day is acceptable).
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

WALLET = "0x5268527977f700f9bf9b6d5cd843859e4e70135d"
BASE = Path.home() / "workspace/goals/soccer-signal-pipeline-simulation/hidden_files/whale-watch-0x5268"
SNAP_DIR = BASE / "snapshots"
LOG = BASE / "summary.jsonl"


def fetch(url, out_path):
    env = dict(os.environ)
    env["NO_PROXY"] = "localhost,127.0.0.1"
    env["no_proxy"] = "localhost,127.0.0.1"
    r = subprocess.run(
        ["curl", "-s", "--max-time", "60", "--socks5-hostname",
         "127.0.0.1:1080", url, "-o", str(out_path), "-w", "%{http_code}"],
        capture_output=True, text=True, env=env)
    return r.stdout.strip() == "200"


def classify(title):
    t = title or ""
    if t.startswith("Spread:"):
        return "spread"
    if "O/U" in t:
        return "totals"
    return "moneyline"


def sport_of(title):
    t = title or ""
    ncaa = ["Eagles", "Rockets", "Aggies", "Cougars", "Bonnies", "Saints",
            "Owls", "Panthers", "Spartans", "Terrapins", "Dukes",
            "Musketeers", "Skyhawks", "Chanticleers", "Pirates",
            "Wolf Pack", "Chippewas", "Golden Flashes", "Waves",
            "Tribe", "Hawks", "Bulldogs", "Wildcats", "Cardinals"]
    nfl = ["Bears", "Dolphins", "Vikings", "Patriots", "Packers", "Bills",
           "Raiders", "Chargers", "49ers", "Rams", "Lions", "Chiefs",
           "Cowboys", "Eagles ", "Falcons", "Ravens", "Steelers"]
    nba = ["Pistons", "76ers", "Knicks", "Hornets", "Thunder", "Suns",
           "Lakers", "Jazz", "Bulls", "Magic", "Trail Blazers",
           "Mavericks", "Pelicans", "Nets", "Celtics", "Warriors",
           "Heat", "Bucks", "Cavaliers", "Raptors"]
    nhl = ["Sharks", "Kings", "Bruins", "Rangers", "Avalanche", "Oilers"]
    if any(x in t for x in ncaa):
        return "ncaa_bb"
    if any(x in t for x in nfl):
        return "nfl"
    if any(x in t for x in nba):
        return "nba"
    if any(x in t for x in nhl):
        return "nhl"
    return "other"


def main():
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%d_%H%M")
    pos_path = SNAP_DIR / f"{stamp}_positions.json"
    act_path = SNAP_DIR / f"{stamp}_activity.json"

    # Full pagination (2026-12-14): limit=500 top-by-value truncation made
    # day-over-day deltas meaningless (overlap 25-179 of 500). Page through
    # with the v2 cursor until has_more is false, then merge.
    ok_pos = False
    all_rows = []
    cursor = None
    for page in range(60):
        url = f"https://data-api.polymarket.com/v2/positions?user={WALLET}&limit=500"
        if cursor:
            url += f"&cursor={cursor}"
        tmp = SNAP_DIR / f"{stamp}_positions_page{page}.json"
        if not fetch(url, tmp):
            break
        payload = json.loads(tmp.read_text())
        tmp.unlink()
        all_rows.extend(payload.get("data", []))
        pg = payload.get("pagination") or {}
        ok_pos = True
        if not pg.get("has_more") or not pg.get("next_cursor"):
            break
        cursor = pg["next_cursor"]
    if ok_pos:
        pos_path.write_text(json.dumps({"data": all_rows, "pagination": {"has_more": False, "pages_fetched": page + 1}}))
    ok_act = fetch(
        f"https://data-api.polymarket.com/v2/activity?user={WALLET}&limit=200&type=TRADE",
        act_path)
    if not ok_pos:
        print("positions fetch failed (tunnel down?), no snapshot written")
        return 0

    rows = json.loads(pos_path.read_text()).get("data", [])
    from collections import Counter, defaultdict
    by_type, val_type = Counter(), defaultdict(float)
    by_sport = Counter()
    open_n = redeem_n = 0
    redeem_realized = 0.0
    open_value = cost = 0.0
    seen_keys = {}
    for r in rows:
        k = classify(r.get("title"))
        by_type[k] += 1
        v = float(r.get("current_value") or 0)
        c = float(r.get("current_size") or 0) * float(r.get("avg_price") or 0)
        val_type[k] += v
        open_value += v
        cost += c
        by_sport[sport_of(r.get("title"))] += 1
        key = (r.get("condition_id"), r.get("outcome"))
        seen_keys[key] = r.get("status")
        if r.get("status") == "OPEN":
            open_n += 1
        elif r.get("status") == "REDEEMABLE":
            redeem_n += 1
            redeem_realized += float(r.get("realized_pnl") or 0)

    # Day-over-day deltas vs the latest previous snapshot.
    prev = sorted(SNAP_DIR.glob("*_positions.json"))
    prev = [p for p in prev if p != pos_path]
    delta = {"new": 0, "now_redeemable": 0, "vanished": 0}
    if prev:
        prev_rows = json.loads(prev[-1].read_text()).get("data", [])
        prev_keys = {(r.get("condition_id"), r.get("outcome")): r.get("status")
                     for r in prev_rows}
        for key, st in seen_keys.items():
            if key not in prev_keys:
                delta["new"] += 1
            elif prev_keys[key] == "OPEN" and st == "REDEEMABLE":
                delta["now_redeemable"] += 1
        for key in prev_keys:
            if key not in seen_keys:
                delta["vanished"] += 1

    summary = {
        "ts_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "positions": len(rows),
        "open": open_n,
        "redeemable": redeem_n,
        "open_value_usd": round(open_value),
        "entry_cost_usd": round(cost),
        "by_type": dict(by_type),
        "value_by_type": {k: round(v) for k, v in val_type.items()},
        "by_sport": dict(by_sport),
        "redeemable_realized_usd": round(redeem_realized, 2),
        "delta_vs_prev": delta,
        "activity_fetched": ok_act,
    }
    with LOG.open("a") as f:
        f.write(json.dumps(summary) + "\n")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
