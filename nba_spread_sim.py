#!/usr/bin/env python3
"""NBA spread sim (Ryan 2026-12-14): derive fair spread-cover probs from the
NBA moneyline model prob via a normal margin distribution (sd=12 pts),
compare against Polymarket spread ladder prices, record best-edge sim bet
per game (edge>=0.03, price 0.35-0.65). SIM ONLY, never orders.
Settles from Gamma closed markets. Run hourly via cron.
"""
import json, math, re, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "signals_nba" / "predictions.jsonl"
OUT_DIR = ROOT / "signals_nba_spread"
OUT = OUT_DIR / "predictions.jsonl"
SD = 12.0
N = NormalDist()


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


def main():
    OUT_DIR.mkdir(exist_ok=True)
    rows = load_jsonl(OUT)
    done = {r["slug"] for r in rows}
    now = datetime.now(timezone.utc)
    changed = False

    # settle open sim bets
    for r in rows:
        if r.get("outcome") or not r.get("market_slug"):
            continue
        ev = gamma_event(r["slug"])
        if not ev:
            continue
        for m in ev.get("markets") or []:
            if m.get("slug") == r["market_slug"] and m.get("closed"):
                prices = json.loads(m.get("outcomePrices") or "[]")
                if len(prices) == 2:
                    r["outcome"] = "win" if float(prices[0]) > 0.5 else "loss"
                    r["settled_at"] = now.isoformat()
                    changed = True
                    print(f"settled {r['match']} {r['pick']} -> {r['outcome']}")

    # new sim bets from fresh moneyline predictions (pre-kickoff only)
    for p in load_jsonl(SRC):
        slug = p["slug"]
        if slug in done:
            continue
        kickoff = p.get("kickoff")
        if kickoff and datetime.fromisoformat(kickoff) <= now:
            continue
        # model prob for HOME team (second-named; slug is away-home)
        p_home = p["model_prob"] if p["side"] == "home" else 1 - p["model_prob"]
        p_home = min(max(p_home, 0.02), 0.98)
        mu = SD * N.inv_cdf(p_home)  # expected home margin
        ev = gamma_event(slug)
        if not ev:
            continue
        best = None
        # Full-game spread only: anchored to the event slug so 1H/1Q/2Q...
        # period spreads (slug ...-1h-spread-home-0pt5) cannot match; the
        # fair-prob model is a full-game margin distribution.
        spread_re = re.compile(rf"^{re.escape(slug)}-spread-(home|away)-(\d+)pt5$")
        for m in ev.get("markets") or []:
            ms = m.get("slug") or ""
            mm = spread_re.search(ms)
            if not mm or m.get("closed"):
                continue
            side, pts = mm.group(1), int(mm.group(2)) + 0.5
            prices = json.loads(m.get("outcomePrices") or "[]")
            if len(prices) != 2:
                continue
            mid = float(prices[0])  # Yes = named team covers -pts
            # Edge/P&L basis is the ask (what a taker pays), not the mid;
            # ladder rungs are thinner than moneyline, mid overstates edge.
            ask = m.get("bestAsk")
            price = float(ask) if ask else mid
            if not (0.35 <= price <= 0.65):
                continue
            # fair: home covers -pts => margin > pts; away covers => margin < -pts
            fair = 1 - N.cdf((pts - mu) / SD) if side == "home" else N.cdf((-pts - mu) / SD)
            edge = fair - price
            if best is None or edge > best["edge"]:
                best = {"market_slug": ms, "pick": m.get("question"),
                        "price": price, "mid": mid, "bid": m.get("bestBid"),
                        "ask": m.get("bestAsk"),
                        "fair": round(fair, 4), "edge": round(edge, 4)}
        if not (best and best["edge"] >= 0.03):
            # Not locked in: recheck next hour until kickoff, prices move.
            print(f"no bet yet {p['match']}: best edge {best['edge'] if best else 'n/a'} (recheck hourly)")
            continue
        rec = {"slug": slug, "match": p["match"], "made_at": now.isoformat(),
               "kickoff": kickoff, "p_home": round(p_home, 4), "mu": round(mu, 2),
               "confidence": p.get("confidence"), "mode": "simulate"}
        rec.update(best, bet=True)
        print(f"BET {p['match']}: {best['pick']} @ {best['price']} fair {best['fair']} edge {best['edge']}")
        rows.append(rec)
        done.add(slug)
        changed = True

    if changed:
        OUT.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
    bets = [r for r in rows if r.get("bet")]
    settled = [r for r in bets if r.get("outcome")]
    wins = sum(1 for r in settled if r["outcome"] == "win")
    pnl = sum((1 - r["price"]) / r["price"] if r["outcome"] == "win" else -1 for r in settled)
    print(f"spread sim: {len(bets)} bets, {len(settled)} settled, {wins}W, {pnl:+.2f}U flat")
    return 0


if __name__ == "__main__":
    sys.exit(main())
