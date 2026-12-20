"""Shadow monitor: Polymarket market WebSocket book/price_change events.

Records *changes* (delta_size) of the 0.02 bid level on thin-book
markets matching the target wallets' profile, so we can measure how
much earlier than a wallet fill the resting order appears, and whether
the delta matches the size fingerprint (user spec 2026-12-20):

  step 1  wallet fill sizes at 0.02: ileon/fowler fixed tiers
          250/300/350, 0xf2f66c fixed 1302, tmills-149 recent fills
          concentrated 100-130 (residual fills, not fixed size).
  step 2  here: every 0.02 level delta, same distribution stats.
  step 3  joint filter: size match alone is a low-grade signal; only
          size + liquidity + time-to-game inside the validated range
          upgrades it. Size is one filter, never the sole trigger.

price_change `size` is the aggregate size at the price level, not the
new order's size -- the previous version logged it raw, so one resting
100-share level re-reported on every book touch looked like repeated
100-share orders (verified in ws_signals.jsonl 2026-12-20: identical
134 x3, 100 x4). We track the level per token, seed it from the
initial `book` snapshot without signalling, and only log deltas.

Token universe comes from a fresh eligible-market scan (same scan the
lottery line used), NOT from open orders in state.json: after the
2026-12-20 full cancel there are zero open orders, so the old loader
would monitor 0 tokens after any restart. The scanned universe is
persisted to lottery/ws_tokens.json as fallback and rescanned every
30 minutes. Read-only: places no orders.
"""
import asyncio
import json
import os
import time
from datetime import datetime, timezone

import websockets

ROOT = os.path.dirname(os.path.abspath(__file__))
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
OUT = os.path.join(ROOT, "lottery", "ws_signals.jsonl")
TOKENS_PATH = os.path.join(ROOT, "lottery", "ws_tokens.json")
STATE_PATH = os.path.join(ROOT, "lottery", "state.json")

WATCH_PRICE = 0.02
MIN_DELTA = 10.0          # ignore dust level wiggles in the distribution
FINGERPRINT_TIERS = (250.0, 300.0, 350.0, 1302.0)   # ileon/fowler/0xf2f66c
TMILLS_RANGE = (100.0, 130.0)                       # tmills recent fills
MAX_TOKENS = 500
RESCAN_SECONDS = 1800


def fingerprint_match(delta: float) -> str | None:
    """Which wallet size fingerprint a level delta matches, if any."""
    for tier in FINGERPRINT_TIERS:
        if abs(delta - tier) <= 1.0:
            return f"tier_{int(tier)}"
    if TMILLS_RANGE[0] <= delta <= TMILLS_RANGE[1]:
        return "tmills_100_130"
    return None


def bucket_of(meta: dict) -> str:
    """Sub-bucket for lead-time/timeout stats; never pool rhythms."""
    if "Passing Touchdowns O/U" in (meta.get("title") or ""):
        return "ou_touchdown_under"
    return meta.get("kind") or "unknown"


def maker_band(side, price, kind) -> bool:
    """Exact-score maker profile (user 2026-12-20): his 0.97 buys are
    resting BUY bids, so watch BUY 0.94-0.97 / SELL 0.98-0.99 level
    increments. Market eligibility never depends on an ask existing
    (ask=null is the norm); ask_missing is a historical diagnostic
    code only, never a live filter."""
    if kind != "exact_score":
        return False
    if side == "BUY":
        return 0.94 <= price <= 0.97
    if side == "SELL":
        return 0.98 <= price <= 0.99
    return False


def liquidity_tier(liq) -> str:
    """Stratification label (user 2026-12-20): distinguish strategy
    failure from market selection. <=50 = thin books he actually
    fills in; above that hunters/MM already crowd the level."""
    if liq is None:
        return "unknown"
    return "low" if float(liq) <= 50.0 else "high"


def grade(delta: float, meta: dict, now: float | None = None) -> str:
    """Joint filter (step 3): size is never the sole trigger."""
    if not fingerprint_match(delta):
        return "low"
    now = time.time() if now is None else now
    liq = meta.get("liquidity")
    end_ts = meta.get("end_ts")
    thin = liq is not None and liq <= 2000.0
    # >6h to game start (his hang window), <14d (scan window)
    timed = end_ts is not None and 6 * 3600 < end_ts - now < 14 * 86400
    return "high" if (thin and timed) else "medium"


class LevelTracker:
    """Aggregate size at (token, side, price); emits signed deltas."""

    def __init__(self):
        self.levels: dict[tuple, float] = {}
        self.seeded: set[str] = set()

    def seed_book(self, token: str, bids: list, asks: list) -> None:
        for side, rows in (("BUY", bids), ("SELL", asks)):
            for row in rows or []:
                try:
                    self.levels[(token, side, float(row["price"]))] = \
                        float(row["size"])
                except (KeyError, TypeError, ValueError):
                    continue
        self.seeded.add(token)

    def apply_change(self, token: str, side: str, price: float,
                     size: float) -> float | None:
        """Return delta vs previous level, or None for a first sighting
        (baseline only -- an unseen level reported by price_change may
        have rested there long before we subscribed)."""
        key = (token, side, price)
        prev = self.levels.get(key)
        self.levels[key] = size
        if prev is None:
            return None
        return size - prev


REJECTED_PATH = os.path.join(ROOT, "lottery", "rejected_sample.jsonl")


def tokens_from_markets(markets: list[dict], limit: int = MAX_TOKENS) -> dict:
    """Eligible thin-book side_ok tokens, thinnest liquidity first."""
    from lottery_orders import market_kind, parse_dt, parse_list, side_ok
    toks: dict[str, dict] = {}
    rejected = []
    for m in markets:
        tokens = parse_list(m.get("clobTokenIds"))
        outcomes = parse_list(m.get("outcomes"))
        if len(tokens) != 2 or len(outcomes) != 2:
            continue
        title = m.get("question") or ""
        slug = m.get("slug") or ""
        # gameStartTime is the event start; endDate can be the
        # settlement deadline on non-sports markets. Prefer start,
        # fall back to endDate, and record which one was used.
        start = parse_dt(m.get("gameStartTime"))
        end = start or parse_dt(m.get("endDate"))
        for token, outcome in zip(tokens, outcomes):
            if not side_ok(title, outcome, slug):
                # Sample rejections so classifier regressions (e.g.
                # touchdown titles) are visible instead of silent
                # coverage holes (user 2026-12-20).
                if len(rejected) < 200:
                    rejected.append({
                        "ts": time.time(), "slug": slug, "title": title,
                        "outcome": outcome, "kind": market_kind(title),
                        "rejected_reason": "side_not_ok"})
                continue
            toks[token] = {
                "slug": slug, "title": title, "outcome": outcome,
                "kind": market_kind(title),
                "liquidity": float(m.get("liquidity") or 0),
                "end_ts": end.timestamp() if end else None,
                "time_source": "gameStartTime" if start else "endDate",
            }
    ordered = sorted(toks.items(), key=lambda kv: kv[1]["liquidity"])
    try:
        with open(REJECTED_PATH, "w") as f:  # latest scan only, no bloat
            for rec in rejected:
                f.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    return dict(ordered[:limit])


def tokens_from_state(limit: int = MAX_TOKENS) -> dict:
    """Fallback: tokens we previously hung on (any status)."""
    try:
        state = json.load(open(STATE_PATH))
    except Exception:
        return {}
    toks = {}
    for o in state.get("orders", {}).values():
        if o.get("side") == "BUY" and o.get("token_id"):
            toks[o["token_id"]] = {"slug": o.get("slug"), "title": o.get("title"),
                                   "outcome": o.get("outcome"), "kind": None,
                                   "liquidity": None, "end_ts": None}
    return dict(list(toks.items())[:limit])


def load_universe() -> dict:
    """Fresh scan; persisted snapshot, then state, as fallbacks."""
    try:
        from copy_trader import Http
        from lottery_orders import scan_markets
        toks = tokens_from_markets(scan_markets(Http()))
        if toks:
            with open(TOKENS_PATH, "w") as f:
                json.dump({"ts": time.time(), "tokens": toks}, f)
            return toks
        print("scan returned no tokens, using fallback", flush=True)
    except Exception as exc:
        print(f"scan failed ({exc}), using fallback", flush=True)
    try:
        saved = json.load(open(TOKENS_PATH))["tokens"]
        if saved:
            return saved
    except Exception:
        pass
    return tokens_from_state()


def log_signal(rec: dict) -> None:
    with open(OUT, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print("SIGNAL", rec, flush=True)


async def heartbeat(ws):
    # CLOB market channel keepalive is a text PING every 10s.
    while True:
        await asyncio.sleep(10)
        await ws.send("PING")


async def run_session(toks: dict, proxy) -> None:
    tracker = LevelTracker()
    async with websockets.connect(WS_URL, proxy=proxy,
                                  ping_interval=None) as ws:
        await ws.send(json.dumps({"assets_ids": list(toks),
                                  "type": "market"}))
        print(f"monitoring {len(toks)} tokens", flush=True)
        hb = asyncio.create_task(heartbeat(ws))
        deadline = time.time() + RESCAN_SECONDS
        try:
            while time.time() < deadline:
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
                    etype = ev.get("event_type")
                    if etype == "book":
                        tracker.seed_book(ev.get("asset_id"),
                                          ev.get("bids"), ev.get("asks"))
                    elif etype == "price_change":
                        for ch in ev.get("price_changes") or []:
                            token = ch.get("asset_id")
                            try:
                                price = float(ch.get("price") or 0)
                                size = float(ch.get("size") or 0)
                            except (TypeError, ValueError):
                                continue
                            delta = tracker.apply_change(
                                token, ch.get("side"), price, size)
                            meta = toks.get(token, {})
                            is_watch = (ch.get("side") == "BUY"
                                        and price == WATCH_PRICE)
                            is_maker = maker_band(ch.get("side"), price,
                                                  meta.get("kind"))
                            if delta is None or abs(delta) < MIN_DELTA \
                                    or not (is_watch or is_maker):
                                continue
                            rec = {
                                "ts": time.time(), "event": "level_delta",
                                "slug": meta.get("slug"),
                                "title": meta.get("title"),
                                "outcome": meta.get("outcome"),
                                "kind": meta.get("kind"),
                                "bucket": bucket_of(meta),
                                "side": ch.get("side"),
                                "band": ("lottery_002" if is_watch
                                         else "exact_score_maker"),
                                "price": price, "size": size,
                                "prev_size": size - delta,
                                "delta_size": round(delta, 2),
                                "liquidity": meta.get("liquidity"),
                                "liquidity_tier": liquidity_tier(
                                    meta.get("liquidity")),
                                # Complete only if the book snapshot
                                # seeded this token before the delta;
                                # otherwise the level may predate our
                                # subscription (30-min rescan window)
                                # and the signal must stay out of the
                                # recall denominator.
                                "coverage_complete": token in tracker.seeded,
                                "time_source": meta.get("time_source"),
                                "event_ts": ev.get("timestamp"),
                                "hours_to_end": (
                                    round((meta["end_ts"] - time.time()) / 3600, 1)
                                    if meta.get("end_ts") else None),
                            }
                            if delta > 0 and is_watch:
                                rec["fingerprint"] = fingerprint_match(delta)
                                rec["grade"] = grade(delta, meta)
                            log_signal(rec)
        finally:
            hb.cancel()


async def main():
    # Read-only public market data: egress proxy works, HK SOCKS
    # tunnel times out on the WS handshake (verified 2026-12-20).
    proxy = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
             or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy"))
    while True:
        try:
            toks = await asyncio.to_thread(load_universe)
            if not toks:
                print("empty token universe, retry in 60s", flush=True)
                await asyncio.sleep(60)
                continue
            await run_session(toks, proxy)
        except Exception as exc:
            print("reconnect", exc, flush=True)
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
