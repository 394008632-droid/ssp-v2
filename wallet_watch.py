"""Fast wallet fill watcher via Polymarket RTDS activity stream.

Filters trades for target wallets in real time (seconds, vs 5-min
polling), logs fills, and on a buy immediately watches that token's
market WS for the 0.98 sell order appearing (two-way validation).
Read-only.

Keepalive notes (verified against RTDS docs 2026-12-20): both RTDS
and the CLOB market channel want a *text* "PING" (RTDS every 5s, CLOB
every 10s), not WebSocket ping frames. RTDS also freezes silently --
socket open, no data -- so the activity stream (busy, many msgs/sec)
is reconnected after 60s of silence; without that, a frozen socket
looks exactly like "the wallets did nothing".
"""
import asyncio
import json
import os
import time

import websockets

TARGETS = {
    "0xe188937db643232f8056e608ebbcb76c6c8ea504": "tmills-149",
    "0xf2f66c6ed29409218707967fbc50bca2c7437697": "0xf2f66c",
    "0x9e44cd59b3ef04e8754483584d7677a894411608": "ileon-415",
    "0x3249f802f0804702b23276ff7deed9e08df344c7": "fowlerantonio-392",
}
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "lottery", "wallet_fills.jsonl")
PROXY = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
         or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy"))
SILENCE_SECONDS = 60


def log(rec):
    rec["ts"] = time.time()
    with open(OUT, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(rec, flush=True)


async def heartbeat(ws, interval):
    while True:
        await asyncio.sleep(interval)
        await ws.send("PING")


async def watch_sell(token, wallet, buy_ts):
    """Watch market WS for a NEW >=0.98 ask level appearing.

    price_change size is the aggregate level size, so seed from the
    initial book snapshot and trigger only on an increase (delta);
    a pre-existing 0.98 level is not his sell order. A quiet thin
    book may send nothing for minutes -- recv timeouts must not end
    the watch before the 15-minute window does.
    """
    levels: dict[float, float] = {}
    try:
        async with websockets.connect(
                "wss://ws-subscriptions-clob.polymarket.com/ws/market",
                proxy=PROXY, ping_interval=None) as ws:
            await ws.send(json.dumps({"assets_ids": [token],
                                      "type": "market"}))
            hb = asyncio.create_task(heartbeat(ws, 10))
            try:
                while time.time() - buy_ts < 900:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), 60)
                    except asyncio.TimeoutError:
                        continue
                    if raw in ("PONG", "PING"):
                        continue
                    try:
                        events = json.loads(raw)
                    except Exception:
                        continue
                    if isinstance(events, dict):
                        events = [events]
                    for ev in events:
                        if ev.get("event_type") == "book":
                            for row in ev.get("asks") or []:
                                try:
                                    levels[float(row["price"])] = \
                                        float(row["size"])
                                except (KeyError, TypeError, ValueError):
                                    continue
                        elif ev.get("event_type") == "price_change":
                            for ch in ev.get("price_changes") or []:
                                if ch.get("side") != "SELL":
                                    continue
                                try:
                                    price = float(ch.get("price") or 0)
                                    size = float(ch.get("size") or 0)
                                except (TypeError, ValueError):
                                    continue
                                prev = levels.get(price)
                                levels[price] = size
                                if prev is None or price < 0.98:
                                    continue
                                if size - prev >= 50:
                                    log({"event": "sell_order_seen",
                                         "wallet": wallet, "token": token,
                                         "price": price, "size": size,
                                         "delta_size": round(size - prev, 2),
                                         "secs_after_buy": round(
                                             time.time() - buy_ts, 1)})
                                    return
            finally:
                hb.cancel()
    except Exception as exc:
        log({"event": "sell_watch_error", "wallet": wallet,
             "error": str(exc)})


async def main():
    while True:
        try:
            async with websockets.connect(
                    "wss://ws-live-data.polymarket.com", proxy=PROXY,
                    ping_interval=None) as ws:
                await ws.send(json.dumps(
                    {"action": "subscribe", "subscriptions": [
                        {"topic": "activity", "type": "trades"}]}))
                print("watching", list(TARGETS.values()), flush=True)
                hb = asyncio.create_task(heartbeat(ws, 5))
                # RTDS health: count ALL activity messages, not just
                # target fills, so "no target trade" is distinguishable
                # from a frozen stream (user 2026-12-20). First
                # heartbeat after 60s, then every 5 minutes.
                msg_count = 0
                target_count = 0
                last_hb = time.time() - 240
                try:
                    while True:
                        # Activity stream is busy; 60s silence = frozen
                        # socket, reconnect instead of waiting forever.
                        raw = await asyncio.wait_for(ws.recv(),
                                                     SILENCE_SECONDS)
                        if not raw.strip() or raw in ("PONG", "PING"):
                            continue
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        msg_count += 1
                        if time.time() - last_hb >= 300:
                            last_hb = time.time()
                            log({"event": "rtds_heartbeat",
                                 "msgs_total": msg_count,
                                 "target_fills_total": target_count})
                        p = msg.get("payload") or {}
                        wallet = (p.get("proxyWallet")
                                  or p.get("proxy_wallet") or "").lower()
                        if wallet in TARGETS:
                            target_count += 1
                            rec = {"event": "fill",
                                   "wallet": TARGETS[wallet],
                                   "side": p.get("side"),
                                   "price": p.get("price"),
                                   "size": p.get("size"),
                                   "title": p.get("title"),
                                   "outcome": p.get("outcome"),
                                   "slug": p.get("slug"),
                                   "token": p.get("asset")}
                            log(rec)
                            if p.get("side") == "BUY" and p.get("asset"):
                                asyncio.create_task(watch_sell(
                                    p["asset"], TARGETS[wallet],
                                    time.time()))
                finally:
                    hb.cancel()
        except Exception as exc:
            print("reconnect", exc, flush=True)
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())

# RTDS activity appears taker-side only; maker fills of target wallets
# may never appear. data-api polling fallback lives in audit cron.
