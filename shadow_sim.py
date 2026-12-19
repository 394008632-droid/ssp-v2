"""Three-layer shadow simulation of the 0.02/0.98 lottery strategy.

Layer 1: market WS price_change listener (0.02 BUY / 0.98 SELL signals,
threshold-filtered).
Layer 2: simulated queue fills - buy fills only when a taker SELL trade
<=0.02 eats the level; sell fills only when a taker BUY >=0.98 eats it.
Unfilled within window = timeout position, never assumed sold.
Layer 3: sim_trades.jsonl records + stats.
Read-only, no orders.
"""
import asyncio
import json
import os
import time

import websockets

BASE = os.path.dirname(__file__)
OUT = os.path.join(BASE, "lottery", "sim_trades.jsonl")
PROXY = os.environ.get("https_proxy") or os.environ.get("ALL_PROXY")
SIGNAL_MIN_SIZE = 80          # layer-1 threshold
FINGERPRINT = {100, 105, 107, 250, 300, 350, 1302}
SELL_WINDOW = 3600            # 1h max hold in sim
START_CASH = 98.0             # real account constraint
KILL_DRAWDOWN = 0.20          # stop new signals at -20% equity


def log(rec):
    with open(OUT, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(rec, flush=True)


class Sim:
    def __init__(self):
        self.pending = {}
        self.positions = {}
        self.cash = START_CASH
        self.realized = 0.0
        self.killed = False

    def on_price_change(self, token, ch):
        price = float(ch.get("price") or 0)
        size = float(ch.get("size") or 0)
        if price == 0.98 and ch.get("side") == "SELL" and size >= 50:
            log({"event": "sell_level_098", "token": token,
                 "size": size, "ts": time.time()})
        if price == 0.02 and ch.get("side") == "BUY" and size == 0 \
                and token in self.pending:
            sig = self.pending.pop(token)
            eaten = sig.get("ahead", sig["size"]) <= 0
            log({"event": "signal_disappeared", "token": token,
                 "reason": "被吃穿" if eaten else "撤单归零",
                 "ts": time.time()})
        if price == 0.02 and ch.get("side") == "BUY" and \
                size >= SIGNAL_MIN_SIZE and token not in self.pending:
            self.pending[token] = {
                "signal_ts": time.time(), "size": size,
                "fingerprint": round(size) in FINGERPRINT}
            log({"event": "signal", "token": token, "size": size,
                 "fingerprint": round(size) in FINGERPRINT,
                 "ts": time.time()})

    def on_trade(self, token, price, side, size):
        now = time.time()
        if side == "SELL" and price <= 0.02 and token in self.pending:
            sig = self.pending[token]
            sig["ahead"] = sig.get("ahead", sig["size"]) - size
            if sig["ahead"] > 0:
                return  # queue ahead not eaten yet
            self.pending.pop(token)
            fill = min(-sig["ahead"], sig["size"])
            if fill <= 0:
                log({"event": "signal_unfilled", "token": token,
                     "reason": "排队未轮到", "ts": now})
                return
            cost = fill * 0.02
            if self.killed or cost > self.cash:
                log({"event": "signal_rejected", "token": token,
                     "reason": "kill开关" if self.killed else "现金不足",
                     "ts": now})
                return
            self.cash -= cost
            self.positions[token] = {
                "signal_ts": sig["signal_ts"], "buy_ts": now,
                "shares": fill, "fingerprint": sig["fingerprint"]}
            log({"event": "sim_buy_fill", "token": token,
                 "shares": fill, "wait_s": round(now - sig["signal_ts"], 1),
                 "ts": now})
        elif side == "BUY" and price >= 0.98 and token in self.positions:
            pos = self.positions.pop(token)
            sold = min(size, pos["shares"])
            hold = now - pos["buy_ts"]
            self.cash += sold * 0.98
            self.realized += sold * 0.96
            log({"event": "sim_sell_fill", "token": token,
                 "shares": sold, "hold_s": round(hold, 1),
                 "within_10m": hold <= 600, "within_30m": hold <= 1800,
                 "pnl": round(sold * 0.96, 2), "ts": now})

    def sweep_timeouts(self):
        now = time.time()
        for token, pos in list(self.positions.items()):
            if now - pos["buy_ts"] > SELL_WINDOW:
                self.positions.pop(token)
                self.realized -= pos["shares"] * 0.02
                log({"event": "sim_timeout_unsold", "token": token,
                     "shares": pos["shares"],
                     "reason": "0.98无对手方",
                     "loss": round(pos["shares"] * 0.02, 2), "ts": now})
        equity = self.cash + sum(p["shares"] * 0.02
                                 for p in self.positions.values())
        if not self.killed and equity < START_CASH * (1 - KILL_DRAWDOWN):
            self.killed = True
            log({"event": "kill_switch", "equity": round(equity, 2),
                 "ts": now})


def load_tokens():
    try:
        state = json.load(open(os.path.join(BASE, "lottery", "state.json")))
        toks = [o["token_id"] for o in state["orders"].values()
                if o.get("token_id")]
        return list(dict.fromkeys(toks))[:500]
    except Exception:
        return []


async def main():
    sim = Sim()
    tokens = load_tokens()
    print("shadow sim tokens", len(tokens), flush=True)
    while True:
        try:
            async with websockets.connect(
                    "wss://ws-subscriptions-clob.polymarket.com/ws/market",
                    proxy=PROXY, ping_interval=20) as ws:
                await ws.send(json.dumps(
                    {"assets_ids": tokens, "type": "market"}))
                while True:
                    raw = await asyncio.wait_for(ws.recv(), 120)
                    events = json.loads(raw)
                    if isinstance(events, dict):
                        events = [events]
                    for ev in events:
                        seq = ev.get("seq") or ev.get("epoch_seq")
                        token0 = ev.get("asset_id")
                        if seq is not None and token0:
                            seqs = getattr(main, "_seqs", {})
                            last = seqs.get(token0)
                            if last is not None and seq > last + 1:
                                log({"event": "seq_gap", "token": token0,
                                     "last": last, "got": seq,
                                     "ts": time.time()})
                            seqs[token0] = max(seq, last or seq)
                            main._seqs = seqs
                        token = ev.get("asset_id")
                        if ev.get("event_type") == "price_change":
                            for ch in ev.get("price_changes") or []:
                                sim.on_price_change(
                                    ch.get("asset_id") or token, ch)
                        elif ev.get("event_type") == "last_trade_price":
                            sim.on_trade(token,
                                         float(ev.get("price") or 0),
                                         ev.get("side"),
                                         float(ev.get("size") or 0))
                    sim.sweep_timeouts()
        except Exception as exc:
            print("reconnect", exc, flush=True)
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
