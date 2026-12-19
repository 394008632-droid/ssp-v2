"""Fast wallet fill watcher via Polymarket RTDS activity stream.

Filters trades for target wallets in real time (seconds, vs 5-min
polling), logs fills, and on a buy immediately watches that token's
market WS for the 0.98 sell order appearing (two-way validation).
Read-only.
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
OUT = os.path.join(os.path.dirname(__file__), "lottery", "wallet_fills.jsonl")
PROXY = os.environ.get("https_proxy") or os.environ.get("ALL_PROXY")


def log(rec):
    rec["ts"] = time.time()
    with open(OUT, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(rec, flush=True)


async def watch_sell(token, wallet, buy_ts):
    """Watch market WS for a 0.98 ask appearing on this token."""
    try:
        async with websockets.connect(
                "wss://ws-subscriptions-clob.polymarket.com/ws/market",
                proxy=PROXY, ping_interval=20) as ws:
            await ws.send(json.dumps({"assets_ids": [token],
                                      "type": "market"}))
            while time.time() - buy_ts < 900:
                raw = await asyncio.wait_for(ws.recv(), 60)
                events = json.loads(raw)
                if isinstance(events, dict):
                    events = [events]
                for ev in events:
                    if ev.get("event_type") == "price_change":
                        for ch in ev.get("price_changes") or []:
                            if ch.get("side") == "SELL" and \
                                    float(ch.get("price") or 0) >= 0.98 and \
                                    float(ch.get("size") or 0) >= 50:
                                log({"event": "sell_order_seen",
                                     "wallet": wallet, "token": token,
                                     "price": ch["price"],
                                     "size": ch["size"],
                                     "secs_after_buy": round(
                                         time.time() - buy_ts, 1)})
                                return
    except Exception as exc:
        log({"event": "sell_watch_error", "wallet": wallet,
             "error": str(exc)})


async def main():
    while True:
        try:
            async with websockets.connect(
                    "wss://ws-live-data.polymarket.com", proxy=PROXY,
                    ping_interval=20) as ws:
                await ws.send(json.dumps(
                    {"action": "subscribe", "subscriptions": [
                        {"topic": "activity", "type": "trades"}]}))
                print("watching", list(TARGETS.values()), flush=True)
                async for raw in ws:
                    if not raw.strip():
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    p = msg.get("payload") or {}
                    wallet = (p.get("proxyWallet") or "").lower()
                    if wallet in TARGETS:
                        rec = {"event": "fill",
                               "wallet": TARGETS[wallet],
                               "side": p.get("side"), "price": p.get("price"),
                               "size": p.get("size"),
                               "title": p.get("title"),
                               "outcome": p.get("outcome"),
                               "slug": p.get("slug"),
                               "token": p.get("asset")}
                        log(rec)
                        if p.get("side") == "BUY" and p.get("asset"):
                            asyncio.create_task(watch_sell(
                                p["asset"], TARGETS[wallet], time.time()))
        except Exception as exc:
            print("reconnect", exc, flush=True)
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
