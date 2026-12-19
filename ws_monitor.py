"""Shadow monitor: Polymarket market WebSocket book/price_change events.

Detects new bids at 0.02 with size 80-200 (tmills-149 fingerprint) on
thin-book markets we cover, logs them with timestamp so we can measure
how much earlier than his fill the signal appears. Read-only: places
no orders.
"""
import asyncio
import json
import os
import time

import websockets

WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
OUT = os.path.join(os.path.dirname(__file__), "lottery", "ws_signals.jsonl")


def load_tokens(limit=500):
    state = json.load(open(os.path.join(os.path.dirname(__file__),
                                        "lottery", "state.json")))
    toks = {}
    for o in state["orders"].values():
        if o["status"] == "open" and o["side"] == "BUY":
            toks[o["token_id"]] = (o["slug"], o["title"], o["outcome"])
    return dict(list(toks.items())[:limit])


async def main():
    toks = load_tokens()
    print(f"monitoring {len(toks)} tokens", flush=True)
    # Read-only public market data: egress proxy works, HK SOCKS
    # tunnel times out on the WS handshake (verified 2026-12-20).
    proxy = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
             or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy"))
    async with websockets.connect(WS_URL, proxy=proxy,
                                  ping_interval=20) as ws:
        await ws.send(json.dumps({"assets_ids": list(toks),
                                  "type": "market"}))
        async for raw in ws:
            try:
                events = json.loads(raw)
            except Exception:
                continue
            if isinstance(events, dict):
                events = [events]
            for ev in events:
                etype = ev.get("event_type")
                if etype == "price_change":
                    for ch in ev.get("price_changes") or []:
                        price = float(ch.get("price") or 0)
                        size = float(ch.get("size") or 0)
                        if ch.get("side") == "BUY" and price == 0.02 \
                                and 80 <= size <= 200:
                            slug, title, outcome = toks.get(
                                ch.get("asset_id"), ("?", "?", "?"))
                            rec = {"ts": time.time(), "slug": slug,
                                   "title": title, "outcome": outcome,
                                   "price": price, "size": size}
                            with open(OUT, "a") as f:
                                f.write(json.dumps(rec) + "\n")
                            print("SIGNAL", rec, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
