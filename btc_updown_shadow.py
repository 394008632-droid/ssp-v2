#!/usr/bin/env python3
"""BTC 5m/15m Up/Down shadow: fair value vs Polymarket book. No live orders.

Settlement is Chainlink BTC/USD 60s TWAP at window end vs start, so:
- strike = Gamma eventMetadata.priceToBeat (the official TWAP strike),
  not a Binance open print;
- spot/sigma from Binance BTCUSDC, not BTCUSDT (USDT basis vs USD was
  ~$32 on 2026-12-20, enough to flip shadow settlements). BTCUSDC
  still sits ~$9 above Chainlink USD (USDC ~0.9998): v2 confirmed
  track mixed USDC spot with the USD strike, inflating fair_up
  (12/12 signals Up, fair-mid +0.062). v3 subtracts the rolling
  basis (median est_err of last 20 settles) from spot whenever the
  strike is the official USD priceToBeat; the est track needs no
  correction (spot and strike both USDC, basis cancels).
- outcome from Gamma closed outcomePrices, not Binance close;
- fair sigma shrinks for TWAP averaging: var factor (t_rem_min - 2/3).
Signal: gross edge>=0.05, ask in [0.30,0.70], >60s left (no tail).
Taker fee (rate 0.05, p*(1-p) per share) recorded as net_edge.
Snapshots every ~15s per window so thresholds/buckets can be re-cut
offline; bucket is floor(ask*10)/10. Fields borrowed from bi_9527zx
terminal: factor scores, threshold state, probability trace, book tilt,
multi-timeframe forecasts, price buckets."""
import asyncio, json, math, os, statistics, threading, time
from pathlib import Path
import httpx

ROOT = Path(__file__).parent
OUT = ROOT / "btc"; OUT.mkdir(exist_ok=True)
LOG = Path(os.environ.get("BTC_SHADOW_LOG") or OUT / "shadow.jsonl")
PROXY = "socks5://127.0.0.1:1080"
SYMBOL = "BTCUSDC"
# v6 (2026-12-29): 15m, edge>=0.10, trend-aligned only, ask>=0.40; judge 100 settled
# v5 stopped at 182 settled ROI +2.1% (trend subset +14%, counter-trend -21.6%, ask<0.4 -17.5%)
EDGE_MIN, P_LO, P_HI, TAIL_S = 0.10, 0.40, 0.70, 60
FEE_RATE = 0.05

def phi(x): return 0.5 * (1 + math.erf(x / math.sqrt(2)))

def log(rec):
    rec.setdefault("v", 6)
    rec["ts"] = time.time()
    with LOG.open("a") as f: f.write(json.dumps(rec) + "\n")

# v6 live $1 execution test (user decision 2026-12-29): FAK ~$1.10/order,
# price cap ask+0.02, daily-loss cap $5, stop after 50 placed.
# STOPPED by user 2026-12-31 10:21 CST ("BTC 实盘停掉") at placed 14/50:
# no new live orders; shadow recording continues. Do not re-enable
# without an explicit user decision. live_settle stays callable so any
# pre-existing open position would still be booked (none open at stop).
LIVE_ENABLED = False
LIVE_STATE = OUT / "live_state.json"
_live_client = None
class LiveStateCorrupt(RuntimeError):
    """live_state.json exists but is unreadable/invalid: refuse live orders.

    Codex audit 2026-12-29 H2: the old bare-except returned a fresh
    placed=0 state, so a corrupt file silently reset the 50-placed and
    $5 daily-loss caps. Only a MISSING file initializes fresh."""
def live_state():
    try:
        raw = LIVE_STATE.read_text()
    except FileNotFoundError:
        return {"placed": 0, "daily_pnl": {}, "positions": {}}
    try:
        st = json.loads(raw)
    except Exception as e:
        raise LiveStateCorrupt(f"{LIVE_STATE} unreadable: {e}") from e
    if (not isinstance(st, dict)
            or not isinstance(st.get("placed"), int) or st["placed"] < 0
            or not isinstance(st.get("daily_pnl"), dict)
            or not isinstance(st.get("positions"), dict)):
        raise LiveStateCorrupt(f"{LIVE_STATE} invalid schema: {str(st)[:120]}")
    return st
def save_live(st):
    # Atomic replace so a crash mid-write cannot truncate the caps state.
    tmp = LIVE_STATE.with_suffix(".json.tmp")
    with tmp.open("w") as f:
        f.write(json.dumps(st)); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, LIVE_STATE)
def live_client():
    global _live_client
    if _live_client is None:
        import sys as _sys
        _sys.path.insert(0, str(ROOT / "src"))
        from soccer_signal_pipeline.config import load_settings
        from soccer_signal_pipeline.live_trading import LiveTrader
        settings = load_settings(ROOT / "config" / "default.yaml")
        _live_client = LiveTrader(settings.live, OUT). _get_client()
    return _live_client
LIVE_AMOUNT_USDC = 1.10
def live_buy(slug, side, token, ask, _client=None, _sleep=None):
    if not LIVE_ENABLED:
        log({"type": "live_skip", "slug": slug, "why": "live_disabled_user"}); return
    import datetime as _dt
    try:
        st = live_state()
    except LiveStateCorrupt as e:
        log({"type": "live_error", "slug": slug,
             "err": f"live state corrupt, refusing order: {e}"[:200]}); return
    today = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d")
    if st["placed"] >= 50:
        log({"type": "live_skip", "slug": slug, "why": "trial_50_done"}); return
    if st["daily_pnl"].get(today, 0) <= -5:
        log({"type": "live_skip", "slug": slug, "why": "daily_loss_cap"}); return
    if slug in st["positions"]:
        log({"type": "live_skip", "slug": slug, "why": "already_position"}); return
    # Amount-based market buy, NOT share-based limit order: the venue
    # rejects market buys whose maker amount (shares x cap) has >2
    # decimals ("invalid amounts", 2026-12-29 first live attempt).
    # MarketOrderArgsV2 amount=1.10 keeps maker at exactly $1.10 (2dp)
    # and the builder rounds taker shares to 4dp. shares_est is only
    # for the unknown-fill fallback record, never sent to the venue.
    amount = LIVE_AMOUNT_USDC
    shares_est = round(amount / ask, 4)
    cap = round(min(ask + 0.02, 0.72), 2)
    sleep = _sleep or time.sleep
    try:
        from py_clob_client_v2.clob_types import MarketOrderArgsV2, OrderType, PartialCreateOrderOptions
        client = _client or live_client()
        resp = None; last = None
        for route in ("position_id", "token_id"):
            try:
                resp = client.create_and_post_market_order(
                    MarketOrderArgsV2(**{route: token, "amount": amount,
                                         "price": cap, "side": "BUY",
                                         "order_type": OrderType.FAK}),
                    PartialCreateOrderOptions(version=2, neg_risk=None),
                    order_type=OrderType.FAK)
                if isinstance(resp, dict) and (resp.get("orderID") or resp.get("orderId")): break
                last = RuntimeError(f"no order id: {resp!r}")
            except Exception as e:
                last = e
                if not any(x in str(e).lower() for x in ("signature", "version", "invalid order")): break
        if not (isinstance(resp, dict) and (resp.get("orderID") or resp.get("orderId"))):
            raise RuntimeError(str(last))
        oid = resp.get("orderID") or resp.get("orderId")
        # Actual fill price is the point of this test: capture it from the
        # post response (taking/making amounts) or get_order, never assume
        # the cap. Retry get_order: a single 1s check can miss the match
        # and would drop the position (daily-loss cap + redeem tracking).
        matched = None; fill_price = None
        try:
            taking = float(resp.get("takingAmount") or 0)
            making = float(resp.get("makingAmount") or 0)
            if taking > 0 and making > 0:
                matched, fill_price = taking, round(making / taking, 4)
        except Exception: pass
        for _ in range(5):
            if matched is not None: break
            sleep(2.0)
            try:
                o = client.get_order(oid)
                if isinstance(o, dict):
                    m = o.get("size_matched", o.get("sizeMatched"))
                    if m is not None:
                        matched = float(m)
                        # o["price"] is the limit (cap), not avg fill: skip.
            except Exception: pass
        st = live_state(); st["placed"] += 1
        fill_unknown = matched is None
        if matched or fill_unknown:
            # Unknown fill: record at estimated size/cap (conservative for
            # the daily-loss cap) rather than losing the position entirely.
            st["positions"][slug] = {"side": side,
                "shares": matched if matched else shares_est, "cap": cap, "ask": ask,
                "amount": amount,
                "fill_price": fill_price, "fill_unknown": fill_unknown,
                "token": token, "order_id": oid}
        save_live(st)
        log({"type": "live_order", "slug": slug, "side": side, "ask": ask, "cap": cap,
             "fill_price": fill_price, "fill_unknown": fill_unknown,
             "slippage_vs_ask": round(fill_price - ask, 4) if fill_price else None,
             "amount": amount, "shares_req_est": shares_est,
             "shares_filled": matched, "order_id": oid, "placed": st["placed"]})
    except Exception as e:
        log({"type": "live_error", "slug": slug, "err": str(e)[:200]})
def live_settle(slug, outcome):
    import datetime as _dt
    try:
        st = live_state()
    except LiveStateCorrupt as e:
        log({"type": "live_error", "slug": slug,
             "err": f"live state corrupt, settle not booked: {e}"[:200]}); return
    pos = st["positions"].pop(slug, None)
    if not pos: return
    won = pos["side"] == outcome
    if not pos.get("fill_price") and pos.get("token"):
        try:
            from py_clob_client_v2.clob_types import TradeParams
            for tr in live_client().get_trades(TradeParams(asset_id=pos["token"])) or []:
                if pos.get("order_id") in (tr.get("taker_order_id"), tr.get("order_id")):
                    pos["fill_price"] = float(tr["price"]); break
        except Exception: pass
    entry = pos.get("fill_price") or pos["cap"]
    fee = FEE_RATE * entry * (1 - entry) * pos["shares"]
    pnl = round(pos["shares"] * ((1 - entry) if won else -entry) - fee, 4)
    today = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d")
    st["daily_pnl"][today] = round(st["daily_pnl"].get(today, 0) + pnl, 4)
    save_live(st)
    log({"type": "live_settle", "slug": slug, "side": pos["side"], "won": won,
         "shares": pos["shares"], "cap": pos["cap"], "ask": pos.get("ask"),
         "fill_price": pos.get("fill_price"), "fill_unknown": pos.get("fill_unknown", False),
         "pnl": pnl, "pnl_basis": "fill_price" if pos.get("fill_price") else "cap_assumed",
         "daily_pnl": st["daily_pnl"][today]})

def prior_signals():
    """slug -> signal rec, so a restart mid-window does not re-signal."""
    out = {}
    try:
        for line in LOG.read_text().splitlines():
            try: r = json.loads(line)
            except Exception: continue
            if r.get("type") in ("signal", "signal_est", "signal_v4", "signal_v4_est"):
                out[(r["type"], r["slug"])] = r
    except FileNotFoundError:
        pass
    return out

class Feed:
    def __init__(self):
        self.c = httpx.Client(proxy=PROXY, timeout=10, trust_env=False)
        self.g = self.c
        self.prices = []  # (ts, price)
        self.sigma_1m = 0.001
    def btc(self):
        r = self.c.get("https://api.binance.com/api/v3/ticker/price",
                       params={"symbol": SYMBOL}); r.raise_for_status()
        p = float(r.json()["price"]); self.prices.append((time.time(), p))
        self.prices = self.prices[-3600:]
        return p
    def refresh_sigma(self):
        r = self.c.get("https://api.binance.com/api/v3/klines",
                       params={"symbol": SYMBOL, "interval": "1m", "limit": 120})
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
                       params={"symbol": SYMBOL, "interval": "1m",
                               "startTime": start*1000, "limit": 1})
        k = r.json(); return float(k[0][1]) if k else None
    def twap_est(self, start):
        """Estimate the Chainlink 60s TWAP strike from BTCUSDC 1s closes
        over [start-60, start). Gamma priceToBeat only appears ~2min
        after window start, so early signals use this estimate and are
        logged separately as signal_est."""
        r = self.c.get("https://api.binance.com/api/v3/klines",
                       params={"symbol": SYMBOL, "interval": "1s",
                               "startTime": (start-60)*1000, "limit": 60})
        closes = [float(k[4]) for k in r.json()]
        return sum(closes)/len(closes) if len(closes) >= 30 else None
    def event(self, slug):
        d = self.g.get("https://gamma-api.polymarket.com/events",
                       params={"slug": slug}).json()
        return d[0] if d else None
    def market(self, tf, start):
        slug = f"btc-updown-{tf//60}m-{start}"
        e = self.event(slug)
        if not e: return None
        m = e["markets"][0]
        ptb = (e.get("eventMetadata") or {}).get("priceToBeat")
        return slug, json.loads(m["clobTokenIds"]), ptb
    def resolution(self, slug):
        e = self.event(slug)
        if not e: return None
        m = e["markets"][0]
        if not m.get("closed"): return None
        prices = json.loads(m["outcomePrices"])
        return "Up" if float(prices[0]) > 0.5 else "Down"
    def book(self, token):
        r = self.c.get("https://clob.polymarket.com/book", params={"token_id": token})
        r.raise_for_status(); b = r.json()
        bids = sorted(((float(x["price"]), float(x["size"])) for x in b.get("bids", [])), reverse=True)
        asks = sorted((float(x["price"]), float(x["size"])) for x in b.get("asks", []))
        return bids, asks


# --- PolyBolt Pyth BTC/USD spot (free with CLOB creds): measure its basis
# vs the Chainlink TWAP strike/final to see if it beats BTCUSDC spot.
PYTH = {}  # epoch second -> value
def _pyth_thread():
    async def run():
        import websockets
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).parent / ".env")
        while True:
            try:
                async with websockets.connect("wss://ws-live-v2.polymarket.com/ws",
                        proxy="socks5h://127.0.0.1:1080", open_timeout=30) as ws:
                    await ws.send(json.dumps({"op": "auth", "rid": "a1", "auth": {
                        "apiKey": os.environ["CLOB_API_KEY"],
                        "secret": os.environ["CLOB_API_SECRET"],
                        "passphrase": os.environ["CLOB_API_PASSPHRASE"]}}))
                    await ws.send(json.dumps({"op": "subscribe", "rid": "s1",
                        "channel": "price.crypto",
                        "filter": {"symbol": "btcusd", "provider": "pyth"}}))
                    async for m in ws:
                        d = json.loads(m)
                        pl = d.get("payload") or {}
                        for pt in pl.get("data") or [pl]:
                            if pt.get("timestamp") and pt.get("value"):
                                PYTH[int(pt["timestamp"]) // 1000] = float(pt["value"])
                        if len(PYTH) > 3600:
                            cut = int(time.time()) - 1800
                            for k in [k for k in PYTH if k < cut]:
                                del PYTH[k]
            except Exception:
                time.sleep(10)
    asyncio.run(run())

def pyth_twap60(end_ts):
    """Mean of Pyth 1s values over [end-60, end); None if <30 samples."""
    vals = [PYTH[t] for t in range(int(end_ts) - 60, int(end_ts)) if t in PYTH]
    return round(sum(vals) / len(vals), 2) if len(vals) >= 30 else None

def main():
    threading.Thread(target=_pyth_thread, daemon=True).start()
    f = Feed(); f.refresh_sigma(); last_sigma = time.time()
    seen_signals = prior_signals()
    windows = {}   # (tf,start) -> dict
    pending = {}   # slug -> dict awaiting Gamma resolution
    # Recover settlements lost to a restart/VM replacement: any signalled
    # window already ended with no settle record goes back to pending.
    settled = set()
    try:
        for line in LOG.read_text().splitlines():
            try: r = json.loads(line)
            except Exception: continue
            if r.get("type") == "settle": settled.add(r["slug"])
    except FileNotFoundError:
        pass
    for (typ, slug), sig in seen_signals.items():
        tf = sig["tf"]; start = int(slug.rsplit("-", 1)[1])
        if slug in settled or start + tf > time.time(): continue
        p = pending.setdefault(slug, {"tf": tf, "slug": slug, "ptb": sig.get("ptb"),
                                      "est": sig.get("est"), "open": None,
                                      "signal": None, "signal_est": None, "signal_v4": None, "signal_v4_est": None,
                                      "end": start + tf})
        p[typ] = sig
    basis_errs = []
    try:
        for line in LOG.read_text().splitlines():
            try: r = json.loads(line)
            except Exception: continue
            if r.get("type") == "settle" and r.get("est_err") is not None:
                basis_errs.append(r["est_err"])
    except FileNotFoundError:
        pass
    basis = lambda: statistics.median(basis_errs[-20:]) if len(basis_errs) >= 3 else 0.0
    log({"type": "start", "v": 6, "symbol": SYMBOL, "sigma_1m": f.sigma_1m,
         "basis": round(basis(), 2), "basis_n": len(basis_errs),
         "prior_signals": len(seen_signals)})
    last_hb = 0.0
    while True:
        try:
            now = time.time(); price = f.btc()
            if now - last_sigma > 300: f.refresh_sigma(); last_sigma = now
            if now - last_hb >= 60:
                last_hb = now
                log({"type": "heartbeat", "price": price, "sigma_1m": f.sigma_1m,
                     "windows": len(windows), "pending_settle": len(pending)})
            for tf in (900,):
                start = int(now)//tf*tf; key = (tf, start)
                if key not in windows:
                    mk = f.market(tf, start)
                    if not mk: continue
                    slug, tokens, ptb = mk
                    windows[key] = {"open": f.window_open(start) or price,
                                    "slug": slug, "tokens": tokens, "ptb": ptb,
                                    "est": f.twap_est(start),
                                    "signal": seen_signals.get(("signal", slug)),
                                    "signal_est": seen_signals.get(("signal_est", slug)),
                                    "signal_v4": seen_signals.get(("signal_v4", slug)),
                                    "signal_v4_est": seen_signals.get(("signal_v4_est", slug)),
                                    "trace": [], "last_snap": 0.0,
                                    "first_seen_off": round(now - start, 1)}
                    log({"type": "window_open", "tf": tf, "slug": slug,
                         "open": windows[key]["open"], "ptb": ptb,
                         "est": windows[key]["est"],
                         "first_seen_off": windows[key]["first_seen_off"]})
                w = windows[key]; t_rem = start + tf - now
                if t_rem <= 0: continue
                if w["ptb"] is None:  # strike appears at/after window start
                    mk = f.market(tf, start)
                    if mk and mk[2] is not None:
                        w["ptb"] = mk[2]
                        log({"type": "ptb", "tf": tf, "slug": w["slug"], "ptb": w["ptb"]})
                if w["ptb"] is not None:
                    strike, strike_source = w["ptb"], "ptb"
                elif w["est"] is not None:
                    strike, strike_source = w["est"], "usdc_twap60_est"
                else:
                    strike, strike_source = w["open"], "binance_open"
                # Final TWAP averages the last 60s: effective variance
                # sigma^2 * (t_rem_min - 2/3) while t_rem > 60s.
                var_min = max(t_rem/60 - 2/3, 0.05)
                sigma = f.sigma_1m * math.sqrt(var_min)
                adj = price - basis() if strike_source == "ptb" else price
                z = math.log(adj/strike) / sigma if sigma else 0
                fair_up = phi(z)
                factors = {"mom_1m": f.momentum(60), "mom_5m": f.momentum(300), "z": z}
                if int(now) % 10 < 2:
                    w["trace"].append([round(now), round(fair_up, 4)])
                books = {}
                for side, tok in (("Up", w["tokens"][0]), ("Down", w["tokens"][1])):
                    bids, asks = f.book(tok)
                    books[side] = (bids, asks)
                if now - w["last_snap"] >= 30:
                    w["last_snap"] = now
                    snap = {"type": "snapshot", "tf": tf, "slug": w["slug"],
                            "t_rem": round(t_rem), "price": price,
                            "strike": strike, "ptb": w["ptb"],
                            "fair_up": round(fair_up, 4), "basis": round(basis(), 2),
                            "sigma_1m": f.sigma_1m}
                    for side in ("Up", "Down"):
                        bids, asks = books[side]
                        snap[side.lower() + "_bid"] = bids[0][0] if bids else None
                        snap[side.lower() + "_ask"] = asks[0][0] if asks else None
                        snap[side.lower() + "_ask_sz"] = asks[0][1] if asks else None
                    log(snap)
                # Two tracks, never mixed: signal_est on the estimated
                # strike before priceToBeat appears (~2min in), then
                # signal on the official strike. One of each per window.
                sig_type = "signal" if w["ptb"] is not None else "signal_est"
                if not w[sig_type] and t_rem >= TAIL_S:
                    for side, fair in (("Up", fair_up), ("Down", 1-fair_up)):
                        bids, asks = books[side]
                        if not asks: continue
                        ask, ask_sz = asks[0]; bid = bids[0][0] if bids else 0
                        depth_bid = sum(s for _, s in bids[:5]); depth_ask = sum(s for _, s in asks[:5])
                        tilt = depth_bid/(depth_bid+depth_ask) if depth_bid+depth_ask else 0.5
                        edge = fair - ask
                        fee = FEE_RATE * ask * (1 - ask)
                        if edge >= EDGE_MIN and P_LO <= ask <= P_HI and (side == "Up") == (factors["mom_5m"] > 0):
                            rec = {"type": sig_type, "tf": tf, "slug": w["slug"],
                                   "side": side, "ask": ask, "bid": bid,
                                   "fair": round(fair, 4), "edge": round(edge, 4),
                                   "fee_ps": round(fee, 4),
                                   "net_edge": round(edge - fee, 4),
                                   "t_rem": round(t_rem), "price": price,
                                   "strike": strike, "ptb": w["ptb"],
                                   "strike_source": strike_source, "est": w["est"],
                                   "sigma_1m": f.sigma_1m, "basis": round(basis(), 2), "tilt": round(tilt, 3),
                                   "depth_imbalance": round((sum(q for _, q in bids[:5]) - sum(q for _, q in asks[:5]))
                                                            / max(sum(q for _, q in bids[:5]) + sum(q for _, q in asks[:5]), 1e-9), 4),
                                   "ask_sz": ask_sz,
                                   "factors": {k: round(v, 6) for k, v in factors.items()},
                                   "trend_aligned": (side == "Up") == (factors["mom_5m"] > 0),
                                   "pullback": (side == "Up" and factors["mom_5m"] > 0 and factors["mom_1m"] < 0)
                                               or (side == "Down" and factors["mom_5m"] < 0 and factors["mom_1m"] > 0),
                                   "bucket": int(ask*10)/10, "trace": w["trace"][-30:]}
                            w[sig_type] = rec
                            log(rec)
                            if sig_type == "signal":
                                live_buy(w["slug"], side, w["tokens"][0] if side == "Up" else w["tokens"][1], ask)
                            break
            # move finished windows to pending, settle from Gamma
            for key in [k for k in windows if k[1]+k[0] <= now]:
                tf, start = key; w = windows.pop(key)
                pending[w["slug"]] = {"tf": tf, "slug": w["slug"], "ptb": w["ptb"],
                                      "est": w["est"], "open": w["open"],
                                      "signal": w["signal"],
                                      "signal_est": w["signal_est"],
                                      "signal_v4": w["signal_v4"],
                                      "signal_v4_est": w["signal_v4_est"],
                                      "end": start + tf}
            for slug in list(pending):
                p = pending[slug]
                outcome = f.resolution(slug)
                if outcome is None:
                    if now - p["end"] > 900:
                        log({"type": "settle_unresolved", "tf": p["tf"], "slug": slug})
                        del pending[slug]
                    continue
                if p["ptb"] is None:
                    e = f.event(slug)
                    if e: p["ptb"] = (e.get("eventMetadata") or {}).get("priceToBeat")
                _ps = pyth_twap60(p["end"] - p["tf"]); _pe = pyth_twap60(p["end"])
                _fin = None
                _e = f.event(slug)
                if _e: _fin = (_e.get("eventMetadata") or {}).get("finalPrice")
                rec = {"type": "settle", "tf": p["tf"], "slug": slug,
                       "pyth_twap_start": _ps, "pyth_twap_end": _pe, "final": _fin,
                       "pyth_basis_start": round(_ps - p["ptb"], 2) if _ps and p["ptb"] else None,
                       "pyth_basis_end": round(_pe - _fin, 2) if _pe and _fin else None,
                       "ptb": p["ptb"], "est": p.get("est"),
                       "est_err": round(p["est"] - p["ptb"], 2)
                                  if p.get("est") is not None and p["ptb"] is not None else None,
                       "outcome": outcome, "source": "gamma"}
                for name, sig in (("", p["signal"]), ("_est", p.get("signal_est")), ("_v4", p.get("signal_v4")), ("_v4_est", p.get("signal_v4_est"))):
                    rec["signalled" + name] = bool(sig)
                    if sig:
                        won = sig["side"] == outcome
                        rec.update({"side" + name: sig["side"], "ask" + name: sig["ask"],
                                    "won" + name: won,
                                    "pnl_ps" + name: round((1 - sig["ask"] if won else -sig["ask"])
                                                - sig.get("fee_ps", FEE_RATE*sig["ask"]*(1-sig["ask"])), 4)})
                log(rec)
                live_settle(slug, outcome)
                if rec.get("est_err") is not None:
                    med = statistics.median(basis_errs[-20:]) if len(basis_errs) >= 5 else rec["est_err"]
                    if abs(rec["est_err"] - med) <= 15:  # reject sampling outliers
                        basis_errs.append(rec["est_err"])
                del pending[slug]
        except Exception as e:
            log({"type": "error", "err": str(e)[:200]})
            time.sleep(5)
        time.sleep(2)

if __name__ == "__main__":
    main()
