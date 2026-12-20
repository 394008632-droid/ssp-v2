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


def bucket_of(meta):
    """Sub-bucket for exit/timeout stats (user 2026-12-20): never pool
    ou_touchdown_under with NFL 2H Spread / Exact Score rhythms."""
    title=(meta or {}).get("title") or ""
    if "Passing Touchdowns O/U" in title:
        return "ou_touchdown_under"
    return (meta or {}).get("kind") or "unknown"


def log(rec):
    with open(OUT, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(rec, flush=True)


class Sim:
    def __init__(self, meta=None):
        self.pending = {}
        self.positions = {}
        self.cash = START_CASH
        self.realized = 0.0
        self.killed = False
        self.meta = meta or {}
        self.seeded = set()   # tokens whose book snapshot we have seen
        self.epochs = {}
        self.sell_levels = {}  # token -> aggregate 0.98 SELL size (baseline-seeded)

    def on_book(self, token, asks=None):
        self.seeded.add(token)
        # Baseline-seed the 0.98 SELL level: pre-existing size is
        # queue ahead of our future sell, never a "new" exit signal.
        for row in asks or []:
            try:
                if float(row["price"]) == 0.98:
                    self.sell_levels[token] = float(row["size"])
            except (KeyError, TypeError, ValueError):
                continue

    def on_epoch(self, token, epoch):
        """Epoch change: reset seq cursor AND void the pending sim
        order for that token -- its ahead-queue state came from the
        old epoch's book and cannot be carried over (user 2026-12-20).
        Returns True if a resync happened."""
        if epoch is None or not token:
            return False
        prev = self.epochs.get(token)
        self.epochs[token] = epoch
        if prev is None or prev == epoch:
            return False
        self.seeded.discard(token)
        voided = self.pending.pop(token, None)
        log({"event": "resync_epoch", "token": token,
             "old_epoch": prev, "new_epoch": epoch,
             "voided_pending": bool(voided), "ts": time.time()})
        return True

    def on_price_change(self, token, ch):
        price = float(ch.get("price") or 0)
        size = float(ch.get("size") or 0)
        if price == 0.98 and ch.get("side") == "SELL":
            prev = self.sell_levels.get(token)
            self.sell_levels[token] = size
            meta = self.meta.get(token, {})
            if size >= 50:
                log({"event": "sell_level_098", "token": token,
                     "size": size, "prev_size": prev,
                     "delta_size": (None if prev is None
                                    else round(size - prev, 2)),
                     "slug": meta.get("slug"), "bucket": bucket_of(meta),
                     "ts": time.time()})
            pos = self.positions.get(token)
            if pos is not None and prev is not None and size > prev \
                    and pos.get("exit_first_seen_ts") is None:
                # First 0.98 SELL increment after our buy fill:
                # exit_lead_time is measured from here to the taker
                # BUY that fills us (user 2026-12-20). Baseline size
                # seeded from the book snapshot never counts.
                pos["exit_first_seen_ts"] = time.time()
                log({"event": "exit_first_seen", "token": token,
                     "slug": meta.get("slug"), "bucket": bucket_of(meta),
                     "size": size, "delta_size": round(size - prev, 2),
                     "ts": pos["exit_first_seen_ts"]})
        if price == 0.02 and ch.get("side") == "BUY" and size == 0 \
                and token in self.pending:
            sig = self.pending.pop(token)
            eaten = sig.get("ahead", sig["size"]) <= 0
            log({"event": "signal_disappeared", "token": token,
                 "slug": sig.get("slug"), "bucket": sig.get("bucket"),
                 "reason": "被吃穿" if eaten else "撤单归零",
                 "ts": time.time()})
        if price == 0.02 and ch.get("side") == "BUY" and \
                size >= SIGNAL_MIN_SIZE and token not in self.pending:
            meta = self.meta.get(token, {})
            self.pending[token] = {
                "signal_ts": time.time(), "size": size,
                "slug": meta.get("slug"), "bucket": bucket_of(meta),
                "coverage_complete": token in self.seeded,
                "fingerprint": round(size) in FINGERPRINT}
            liq = meta.get("liquidity")
            log({"event": "signal", "token": token, "size": size,
                 "fingerprint": round(size) in FINGERPRINT,
                 "coverage_complete": token in self.seeded,
                 "liquidity": liq,
                 "liquidity_tier": ("unknown" if liq is None else
                                    "low" if liq <= 50 else "high"),
                 "slug": meta.get("slug"), "outcome": meta.get("outcome"),
                 "bucket": bucket_of(meta), "kind": meta.get("kind"),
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
            # Our 0.98 sell joins BEHIND the existing 0.98 SELL
            # aggregate; a taker BUY must eat that queue first.
            # Assuming instant fill at his rhythm overstates exits
            # (user 2026-12-20 queue-risk point).
            sell_ahead = self.sell_levels.get(token, 0.0)
            self.positions[token] = {
                "signal_ts": sig["signal_ts"], "buy_ts": now,
                "shares": fill, "fingerprint": sig["fingerprint"],
                "slug": sig.get("slug"), "bucket": sig.get("bucket"),
                "coverage_complete": sig.get("coverage_complete"),
                "sell_ahead": sell_ahead, "exit_first_seen_ts": None}
            log({"event": "sim_buy_fill", "token": token,
                 "slug": sig.get("slug"), "bucket": sig.get("bucket"),
                 "shares": fill, "sell_ahead_098": sell_ahead,
                 "wait_s": round(now - sig["signal_ts"], 1),
                 "ts": now})
        elif side == "BUY" and price >= 0.98 and token in self.positions:
            pos = self.positions[token]
            ahead = pos.get("sell_ahead", 0.0)
            if ahead > 0:
                eaten = min(ahead, size)
                pos["sell_ahead"] = ahead - eaten
                size -= eaten
                if size <= 0:
                    return  # taker flow only ate the queue ahead of us
            self.positions.pop(token)
            sold = min(size, pos["shares"])
            hold = now - pos["buy_ts"]
            self.cash += sold * 0.98
            self.realized += sold * 0.96
            first_seen = pos.get("exit_first_seen_ts")
            log({"event": "sim_sell_fill", "token": token,
                 "slug": pos.get("slug"), "bucket": pos.get("bucket"),
                 "shares": sold, "hold_s": round(hold, 1),
                 "within_10m": hold <= 600, "within_30m": hold <= 1800,
                 "exit_first_seen_ts": first_seen,
                 "exit_lead_time_s": (None if first_seen is None
                                      else round(now - first_seen, 1)),
                 "exit_signal_missed": first_seen is None,
                 "pnl": round(sold * 0.96, 2), "ts": now})

    def sweep_timeouts(self):
        now = time.time()
        for token, pos in list(self.positions.items()):
            if now - pos["buy_ts"] > SELL_WINDOW:
                self.positions.pop(token)
                self.realized -= pos["shares"] * 0.02
                log({"event": "sim_timeout_unsold", "token": token,
                     "slug": pos.get("slug"), "bucket": pos.get("bucket"),
                     "shares": pos["shares"],
                     "sell_ahead_remaining": pos.get("sell_ahead"),
                     "exit_first_seen_ts": pos.get("exit_first_seen_ts"),
                     "timeout_action": "record_only_no_reprice_sim",
                     "reason": "0.98无对手方",
                     "loss": round(pos["shares"] * 0.02, 2), "ts": now})
        equity = self.cash + sum(p["shares"] * 0.02
                                 for p in self.positions.values())
        if not self.killed and equity < START_CASH * (1 - KILL_DRAWDOWN):
            self.killed = True
            log({"event": "kill_switch", "equity": round(equity, 2),
                 "ts": now})


def load_tokens():
    """Fresh-scan universe persisted by ws_monitor (lottery/ws_tokens.json).
    The old loader read open orders from state.json; after the
    2026-12-20 full cancel that is a stale, shrinking set and the sim
    would silently monitor the wrong markets. State is last fallback."""
    try:
        saved = json.load(open(os.path.join(
            BASE, "lottery", "ws_tokens.json")))["tokens"]
        if saved:
            return saved
    except Exception:
        pass
    try:
        state = json.load(open(os.path.join(BASE, "lottery", "state.json")))
        return {o["token_id"]: {} for o in state["orders"].values()
                if o.get("token_id")}
    except Exception:
        return {}


async def main():
    meta = load_tokens()
    sim = Sim(meta)
    tokens = list(meta)[:500]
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
                        if sim.on_epoch(token0, ev.get("epoch")):
                            getattr(main, "_seqs", {}).pop(token0, None)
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
                        if ev.get("event_type") == "book":
                            sim.on_book(token, ev.get("asks"))
                        elif ev.get("event_type") == "price_change":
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
