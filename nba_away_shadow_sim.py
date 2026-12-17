#!/usr/bin/env python3
"""NBA reversed-away shadow sim (user 2026-12-17).

Replicates the accidental pre-fix strategy that bought the AWAY team in
9/9 games on 2026-12-17 (5W-4L, +$4.55) because home/away mapping was
reversed: buy the away team (first-named in Polymarket NBA titles) at a
maker limit 1c below ask, 5 shares, entry band 0.35-0.65, analysed
within 6h of tip-off. SIM ONLY, never orders. Purpose: accumulate a
100+ game sample to test whether away-underdog buying has real edge or
the 9-game profit was variance. Run hourly via cron.
"""
import json, subprocess, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "signals_nba_away_shadow"
OUT = OUT_DIR / "predictions.jsonl"
sys.path.insert(0, str(ROOT / "src"))


def gamma_event(slug):
    out = subprocess.run(
        ["curl", "-s", "--max-time", "30",
         f"https://gamma-api.polymarket.com/events?slug={slug}"],
        capture_output=True, text=True)
    try:
        evs = json.loads(out.stdout)
        return evs[0] if evs else None
    except Exception:
        return None


def load_jsonl(p):
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def moneyline(ev, slug):
    for m in ev.get("markets") or []:
        if m.get("slug") == slug:
            return m
    return None


def main():
    OUT_DIR.mkdir(exist_ok=True)
    rows = load_jsonl(OUT)
    done = {r["slug"] for r in rows}
    now = datetime.now(timezone.utc)
    changed = False

    # settle open sim bets: moneyline outcomes are [away, home]
    for r in rows:
        if r.get("outcome") or not r.get("bet"):
            continue
        ev = gamma_event(r["slug"])
        m = moneyline(ev, r["slug"]) if ev else None
        if m and m.get("closed"):
            prices = json.loads(m.get("outcomePrices") or "[]")
            if len(prices) == 2:
                win = float(prices[0]) > 0.5
                r["outcome"] = "win" if win else "loss"
                r["pnl_usdc"] = round(5 * ((1 if win else 0) - r["entry_price"]), 2)
                r["settled_at"] = now.isoformat()
                changed = True
                print(f"settled {r['match']} away -> {r['outcome']} pnl {r['pnl_usdc']}")

    # new sim bets: upcoming NBA games within 6h of tip-off
    try:
        from soccer_signal_pipeline.discover import find_upcoming
        matches = find_upcoming(window_hours=24, tags=("nba",), sport="nba")
    except Exception as exc:
        print(f"discovery failed: {exc}")
        matches = []
    for match in matches:
        slug = match.slug
        if slug in done:
            continue
        kickoff = match.kickoff
        if kickoff.tzinfo is None:
            kickoff = kickoff.replace(tzinfo=timezone.utc)
        if not (now < kickoff <= now + timedelta(hours=6)):
            continue
        ev = gamma_event(slug)
        m = moneyline(ev, slug) if ev else None
        if not m or m.get("closed"):
            continue
        outcomes = json.loads(m.get("outcomes") or "[]")
        prices = json.loads(m.get("outcomePrices") or "[]")
        if len(outcomes) != 2 or len(prices) != 2:
            continue
        away_team = outcomes[0]
        ask = m.get("bestAsk")
        # bestAsk is for outcome[0]? Gamma bestAsk is the Yes/first outcome
        # ask on binary markets; fall back to mid+0.005.
        away_ask = float(ask) if ask else round(float(prices[0]) + 0.005, 3)
        entry = round(away_ask - 0.01, 3)  # maker 1c below ask, as live did
        bet = 0.35 <= entry <= 0.65
        rec = {
            "slug": slug,
            "match": f"{away_team} vs {outcomes[1]}",
            "away_team": away_team,
            "home_team": outcomes[1],
            "made_at": now.isoformat(),
            "kickoff": kickoff.isoformat(),
            "away_ask": away_ask,
            "entry_price": entry,
            "shares": 5.0,
            "bet": bet,
            "mode": "simulate",
            "strategy": "reversed_away_shadow",
        }
        rows.append(rec)
        done.add(slug)
        changed = True
        print(f"{'BET' if bet else 'record'} {rec['match']}: away @ {entry}")

    if changed:
        OUT.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")

    settled = [r for r in rows if r.get("outcome")]
    wins = sum(1 for r in settled if r["outcome"] == "win")
    pnl = round(sum(r.get("pnl_usdc") or 0 for r in settled), 2)
    stake = round(sum(5 * r["entry_price"] for r in settled), 2)
    print(f"away shadow: {len(settled)} settled, {wins}W-{len(settled)-wins}L, "
          f"pnl ${pnl} on ${stake} staked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
