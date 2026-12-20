#!/usr/bin/env python3
"""Backtest BTC updown fair-value edge: Binance 1m klines + Polymarket
1m price history (mid; assume ask = mid + SPREAD/2). Same rules as shadow."""
import json, math, sys, time
from concurrent.futures import ThreadPoolExecutor
import httpx
from btc_updown_shadow import phi, EDGE_MIN, P_LO, P_HI, TAIL_S

DAYS = float(sys.argv[1]) if len(sys.argv) > 1 else 3
# BTCUSDC spot sits ~$9 above Chainlink USD strike (USDC ~0.9998);
# subtract it from spot and from the USDC end close, else fair_up and
# the Up outcome are both inflated (94.5% of v2 signals were Up).
BASIS = float(sys.argv[2]) if len(sys.argv) > 2 else 8.7
SPREAD = 0.02
C = lambda: httpx.Client(proxy="socks5://127.0.0.1:1080", timeout=20, trust_env=False)

def klines(c, start, end):
    out = {}
    t = start
    while t < end:
        r = c.get("https://api.binance.com/api/v3/klines", params={
            "symbol": "BTCUSDC", "interval": "1m", "startTime": t*1000,
            "endTime": end*1000, "limit": 1000}); r.raise_for_status()
        ks = r.json()
        if not ks: break
        for k in ks: out[k[0]//1000] = (float(k[1]), float(k[4]))
        t = ks[-1][0]//1000 + 60
    return out

def window(c, tf, start, kl):
    try:
        d = c.get("https://gamma-api.polymarket.com/events",
                  params={"slug": f"btc-updown-{tf//60}m-{start}"}).json()
        if not d: return None
        m = d[0]["markets"][0]; toks = json.loads(m["clobTokenIds"])
        hist = {}
        for side, tok in zip(("Up", "Down"), toks):
            r = c.get("https://data-api.polymarket.com/v2/prices-history", params={
                "tokenId": tok, "start": start, "end": start+tf, "bucketSeconds": 60})
            hist[side] = {x["timestamp"]: x["price"] for x in r.json().get("data", [])}
        if start not in kl: return None
        open_p = ((d[0].get("eventMetadata") or {}).get("priceToBeat") or kl[start][0])
        # sigma from prior 120 1m closes
        closes = [kl[t][1] for t in range(start-120*60, start, 60) if t in kl]
        rets = [math.log(b/a) for a, b in zip(closes, closes[1:])]
        if len(rets) < 20: return None
        mu = sum(rets)/len(rets)
        sigma1 = max(1e-5, math.sqrt(sum((x-mu)**2 for x in rets)/len(rets)))
        end_close = kl.get(start+tf-60, (None, open_p))[1]
        outcome = "Up" if end_close - BASIS >= open_p else "Down"
        for minute in range(0, tf//60):
            t = start + minute*60; t_rem = start + tf - t
            if t_rem < TAIL_S or t not in kl: continue
            price = kl[t][0]
            fair_up = phi(math.log((price-BASIS)/open_p)/(sigma1*math.sqrt(t_rem/60)))
            for side, fair in (("Up", fair_up), ("Down", 1-fair_up)):
                mid = hist[side].get(t)
                if mid is None: continue
                ask = mid + SPREAD/2; edge = fair - ask
                if edge >= EDGE_MIN and P_LO <= ask <= P_HI:
                    return {"tf": tf, "start": start, "side": side, "ask": round(ask,3),
                            "fair": round(fair,3), "edge": round(edge,3),
                            "t_rem": t_rem, "win": side == outcome,
                            "pnl": round(((1-ask) if side == outcome else -ask) - 0.05*ask*(1-ask), 3),
                            "bucket": round(ask*10)/10}
        return {"tf": tf, "start": start, "side": None}
    except Exception:
        return None

def main():
    now = int(time.time()); begin = now - int(DAYS*86400)
    c = C(); kl = klines(c, begin-7200, now)
    jobs = [(tf, s) for tf in (300, 900)
            for s in range(begin//tf*tf, now//tf*tf, tf)]
    print(f"windows={len(jobs)} klines={len(kl)} basis={BASIS}")
    with ThreadPoolExecutor(16) as ex:
        res = list(ex.map(lambda j: window(C(), j[0], j[1], kl), jobs))
    sig = [r for r in res if r and r["side"]]
    for tf in (300, 900):
        s = [r for r in sig if r["tf"] == tf]
        if s:
            print(f"tf={tf//60}m signals={len(s)} winrate={sum(r['win'] for r in s)/len(s):.1%} "
                  f"avg_ask={sum(r['ask'] for r in s)/len(s):.3f} "
                  f"pnl_per_share={sum(r['pnl'] for r in s):.2f} roi={sum(r['pnl'] for r in s)/sum(r['ask'] for r in s):.1%}")
    for b in sorted({r["bucket"] for r in sig}):
        s = [r for r in sig if r["bucket"] == b]
        print(f"bucket {b:.1f}: n={len(s)} win={sum(r['win'] for r in s)/len(s):.1%} "
              f"avg_ask={sum(r['ask'] for r in s)/len(s):.3f} pnl={sum(r['pnl'] for r in s):.2f}")
    for lo, hi in ((0.05,0.08),(0.08,0.12),(0.12,1)):
        s = [r for r in sig if lo <= r["edge"] < hi]
        if s: print(f"edge {lo}-{hi}: n={len(s)} win={sum(r['win'] for r in s)/len(s):.1%} pnl={sum(r['pnl'] for r in s):.2f}")
    json.dump(sig, open("btc/backtest.json", "w"))

if __name__ == "__main__":
    main()
