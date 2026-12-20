#!/usr/bin/env python3
"""BTC 5m/15m Up/Down shadow: Binance fair value vs Polymarket book.
No live orders. Signal: edge>=0.05, ask in [0.30,0.70], >60s left (no tail).
Fields borrowed from bi_9527zx terminal: factor scores, threshold state,
probability trace, book tilt, multi-timeframe forecasts, price buckets."""
import json, math, os, time
from pathlib import Path
import httpx

ROOT = Path(__file__).parent
OUT = ROOT / "btc"; OUT.mkdir(exist_ok=True)
LOG = OUT / "shadow.jsonl"
PROXY = "socks5://127.0.0.1:1080"
EDGE_MIN, P_LO, P_HI, TAIL_S = 0.05, 0.30, 0.70, 60

def phi(x): return 0.5 * (1 + math.erf(x / math.sqrt(2)))

def log(rec):
    rec["ts"] = time.time()
    with LOG.open("a") as f: f.write(json.dumps(rec) + "\n")

class Feed:
    def __init__(self):
        self.c = httpx.Client(proxy=PROXY, timeout=10, trust_env=False)
        self.g = self.c
        self.prices = []  # (ts, price)
        self.sigma_1m = 0.001
    def btc(self):
        r = self.c.get("https://api.binance.com/api/v3/ticker/price",
                       params={"symbol": "BTCUSDT"}); r.raise_for_status()
        p = float(r.json()["price"]); self.prices.append((time.time(), p))
        self.prices = self.prices[-3600:]
        return p
    def refresh_sigma(self):
        r = self.c.get("https://api.binance.com/api/v3/klines",
                       params={"symbol": "BTCUSDT", "interval": "1m", "limit": 120})
        closes = [float(k[4]) for k in r.json()[:-1]]
        rets = [math.log(b/a) for a, b in zip(closes, closes[1:])]
        if len(rets) > 20:
            m = sum(rets)/len(rets)
            self.sigma_1m = max(1e-5, math.sqrt(sum((x-m)**2 for x in rets)/len(rets)))
    def momentum(self, secs):
        now = time.time(); old = [p for t, p in self.prices if t <= now-secs]
        return math.log(self.prices[-1][1]/old[-1]) if old else 0.0
    def window_open(self, start):
        r = self.c.get("https://api.binance.com/api/v3/klines",
                       params={"symbol": "BTCUSDT", "interval": "1m",
                               "startTime": start*1000, "limit": 1})
        k = r.json(); return float(k[0][1]) if k else None
    def market(self, tf, start):
        slug = f"btc-updown-{tf//60}m-{start}"
        d = self.g.get("https://gamma-api.polymarket.com/events",
                       params={"slug": slug}).json()
        if not d: return None
        m = d[0]["markets"][0]
        return slug, json.loads(m["clobTokenIds"])
    def book(self, token):
        r = self.c.get("https://clob.polymarket.com/book", params={"token_id": token})
        r.raise_for_status(); b = r.json()
        bids = sorted(((float(x["price"]), float(x["size"])) for x in b.get("bids", [])), reverse=True)
        asks = sorted((float(x["price"]), float(x["size"])) for x in b.get("asks", []))
        return bids, asks

def main():
    f = Feed(); f.refresh_sigma(); last_sigma = time.time()
    windows = {}  # (tf,start) -> dict(open, slug, tokens, signalled, trace[])
    log({"type": "start", "sigma_1m": f.sigma_1m})
    while True:
        try:
            now = time.time(); price = f.btc()
            if now - last_sigma > 300: f.refresh_sigma(); last_sigma = now
            for tf in (300, 900):
                start = int(now)//tf*tf; key = (tf, start)
                if key not in windows:
                    mk = f.market(tf, start)
                    if not mk: continue
                    windows[key] = {"open": f.window_open(start) or price, "slug": mk[0], "tokens": mk[1],
                                    "signalled": False, "trace": []}
                    log({"type": "window_open", "tf": tf, "slug": mk[0], "open": windows[key]["open"]})
                w = windows[key]; t_rem = start + tf - now
                if t_rem <= 0: continue
                sigma = f.sigma_1m * math.sqrt(t_rem/60)
                fair_up = phi(math.log(price/w["open"]) / sigma) if sigma else 0.5
                # factors (score table): momentum 1m/5m, distance z, book tilt below
                z = math.log(price/w["open"]) / sigma if sigma else 0
                factors = {"mom_1m": f.momentum(60), "mom_5m": f.momentum(300), "z": z}
                if int(now) % 10 < 2:
                    w["trace"].append([round(now), round(fair_up, 4)])
                if w["signalled"] or t_rem < TAIL_S: continue
                for side, fair, tok in (("Up", fair_up, w["tokens"][0]),
                                        ("Down", 1-fair_up, w["tokens"][1])):
                    bids, asks = f.book(tok)
                    if not asks: continue
                    ask, ask_sz = asks[0]; bid = bids[0][0] if bids else 0
                    depth_bid = sum(s for _, s in bids[:5]); depth_ask = sum(s for _, s in asks[:5])
                    tilt = depth_bid/(depth_bid+depth_ask) if depth_bid+depth_ask else 0.5
                    edge = fair - ask
                    qualified = edge >= EDGE_MIN and P_LO <= ask <= P_HI
                    if qualified:
                        w["signalled"] = True
                        log({"type": "signal", "tf": tf, "slug": w["slug"], "side": side,
                             "ask": ask, "bid": bid, "fair": round(fair, 4),
                             "edge": round(edge, 4), "t_rem": round(t_rem),
                             "price": price, "open": w["open"], "sigma_1m": f.sigma_1m,
                             "tilt": round(tilt, 3), "ask_sz": ask_sz,
                             "factors": {k: round(v, 6) for k, v in factors.items()},
                             "bucket": round(ask*10)/10, "trace": w["trace"][-30:]})
                        break
            # settle finished windows
            for key in [k for k in windows if k[1]+k[0] <= now]:
                tf, start = key; w = windows.pop(key)
                outcome = "Up" if price >= w["open"] else "Down"
                log({"type": "settle", "tf": tf, "slug": w["slug"], "open": w["open"],
                     "close": price, "outcome": outcome, "signalled": w["signalled"]})
        except Exception as e:
            log({"type": "error", "err": str(e)[:200]})
            time.sleep(5)
        time.sleep(2)

if __name__ == "__main__":
    main()
