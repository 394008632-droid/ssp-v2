"""Fast wallet fill watcher: RTDS activity stream + Data API polling.

Filters trades for target wallets in real time (seconds, vs 5-min
polling), logs fills, and on a buy immediately watches that token's
market WS for the exit sell order appearing in 0.90-0.99
(exact_margin 0.94-0.99; 1288 sample exited 0.97).
Read-only.

RTDS activity appears taker-side only; maker fills of target wallets
may never appear there (0 target fills captured while heartbeat was
healthy, 2026-12-20). So a Data API v2 poll every 60s runs alongside
(user decision 2026-12-20; the old comment claimed an audit-cron
fallback, but that is 5 minutes and not a fill feed). Each wallet
keeps its own cursor/seen state persisted to
lottery/wallet_poll_state.json -- never a shared global cursor, one
busy wallet must not advance another's watermark. First run only
seeds: history is marked seen, never re-reported. New fills land in
lottery/wallet_fills.jsonl with source=data_api, trade_ts and
audit_lag_s (polled_at - trade_ts); a fill RTDS already reported is
deduped, not double-logged.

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
ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "lottery", "wallet_fills.jsonl")
POLL_STATE_PATH = os.path.join(ROOT, "lottery", "wallet_poll_state.json")
DATA_API = "https://data-api.polymarket.com"
PROXY = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
         or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy"))
SILENCE_SECONDS = 60
POLL_SECONDS = 60
POLL_LIMIT = 100
SEEN_KEEP = 500             # dedupe keys kept per wallet
BACKOFF_BASE_S = 60
BACKOFF_MAX_S = 900
RTDS_DEDUPE_WINDOW_S = 300


def log(rec):
    rec.setdefault("ts", time.time())
    with open(OUT, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(rec, flush=True)


# -- pure polling logic (unit-tested) ----------------------------------------

def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def dedupe_key(row: dict) -> str:
    """tx_hash+token_id+side+size+price (user spec 2026-12-20)."""
    tx = row.get("transaction_hash") or row.get("transactionHash") or ""
    token = row.get("token_id") or row.get("asset") or ""
    size, price = _num(row.get("size")), _num(row.get("price"))
    return "|".join([str(tx), str(token), str(row.get("side") or ""),
                     f"{size:g}" if size is not None else "",
                     f"{price:g}" if price is not None else ""])


def audit_lag_s(polled_at: float, trade_ts: float) -> float:
    return round(polled_at - trade_ts, 1)


def backoff_delay(failures: int) -> float:
    """Exponential backoff on 429/failure; never retry in a tight loop."""
    if failures <= 0:
        return 0.0
    return float(min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** (failures - 1)))


class RtdsDedupe:
    """Fills RTDS already reported, for cross-source dedupe.

    RTDS payloads carry no tx_hash, so match on
    wallet+token+side+size+price within a time window, consuming the
    match once: a genuinely repeated identical fill (fixed-tier
    wallets) still reports if RTDS only saw one of them.
    """

    def __init__(self):
        self.entries: list[dict] = []

    def add(self, wallet, token, side, size, price, ts):
        self.entries.append({"wallet": wallet, "token": str(token or ""),
                             "side": side, "size": _num(size),
                             "price": _num(price), "ts": ts})
        self.entries = self.entries[-200:]

    def match_and_consume(self, wallet, token, side, size, price,
                          trade_ts, window=RTDS_DEDUPE_WINDOW_S) -> bool:
        size, price = _num(size), _num(price)
        for i, e in enumerate(self.entries):
            if e["wallet"] == wallet and e["token"] == str(token or "") \
                    and e["side"] == side and e["size"] == size \
                    and e["price"] == price \
                    and abs(trade_ts - e["ts"]) <= window:
                del self.entries[i]
                return True
        return False


def fresh_wallet_state() -> dict:
    return {"seeded": False, "cursor_ts": None, "seen": [],
            "failures": 0, "next_poll_at": 0.0, "last_polled_at": None,
            "deduped_rtds": 0, "reported": 0}


class WalletPoller:
    """Per-wallet Data API cursor/seen state; pure, no I/O."""

    def __init__(self, state: dict | None = None):
        self.state = state or {}
        for addr in TARGETS:
            self.state.setdefault(addr, fresh_wallet_state())

    def process_rows(self, addr: str, rows: list[dict], polled_at: float,
                     rtds: RtdsDedupe | None = None) -> list[dict]:
        """Rows ascending by timestamp (v2 endpoint order normalized
        in fetch). Returns new fill records to log; first call for a
        wallet only seeds cursor/seen and reports nothing."""
        st = self.state.setdefault(addr, fresh_wallet_state())
        rows = sorted(rows, key=lambda r: _num(r.get("timestamp")) or 0)
        st["last_polled_at"] = polled_at
        if not st["seeded"]:
            st["seen"] = [dedupe_key(r) for r in rows][-SEEN_KEEP:]
            stamps = [_num(r.get("timestamp")) for r in rows]
            stamps = [s for s in stamps if s is not None]
            st["cursor_ts"] = max(stamps) if stamps else polled_at
            st["seeded"] = True
            return []
        seen = set(st["seen"])
        fresh = []
        for row in rows:
            key = dedupe_key(row)
            if key in seen:
                continue
            seen.add(key)
            st["seen"].append(key)
            trade_ts = _num(row.get("timestamp")) or polled_at
            if st["cursor_ts"] is None or trade_ts > st["cursor_ts"]:
                st["cursor_ts"] = trade_ts
            token = row.get("token_id") or row.get("asset")
            if rtds is not None and rtds.match_and_consume(
                    TARGETS[addr], token, row.get("side"),
                    row.get("size"), row.get("price"), trade_ts):
                st["deduped_rtds"] += 1
                continue  # RTDS already reported this exact fill
            st["reported"] += 1
            fresh.append({
                "event": "fill", "source": "data_api",
                "wallet": TARGETS[addr], "side": row.get("side"),
                "price": row.get("price"), "size": row.get("size"),
                "title": row.get("title"), "outcome": row.get("outcome"),
                "slug": row.get("slug"), "token": token,
                "tx_hash": (row.get("transaction_hash")
                            or row.get("transactionHash")),
                "trade_ts": trade_ts, "polled_at": polled_at,
                "audit_lag_s": audit_lag_s(polled_at, trade_ts),
                "ts": polled_at})
        st["seen"] = st["seen"][-SEEN_KEEP:]
        return fresh


def load_poll_state(path: str = POLL_STATE_PATH) -> dict:
    try:
        with open(path) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def save_poll_state(state: dict, path: str = POLL_STATE_PATH) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def fetch_wallet_activity(http, wallet: str,
                          limit: int = POLL_LIMIT) -> list[dict]:
    """Data API v2 activity, same endpoint/shape copy_trader uses;
    returned ascending by timestamp."""
    payload = http.get_json(f"{DATA_API}/v2/activity",
                            {"user": wallet, "limit": limit,
                             "type": "TRADE"})
    rows = payload.get("data", []) if isinstance(payload, dict) else payload
    return sorted(rows or [], key=lambda r: _num(r.get("timestamp")) or 0)


async def heartbeat(ws, interval):
    while True:
        await asyncio.sleep(interval)
        await ws.send("PING")


EXIT_BAND = (0.90, 0.99)
EXACT_MARGIN_EXIT_BAND = (0.94, 0.99)


def exit_band_for(title=None, slug=None):
    if "exact margin" in (title or "").lower() or \
            "exact-margin" in (slug or ""):
        return EXACT_MARGIN_EXIT_BAND
    return EXIT_BAND


async def watch_sell(token, wallet, buy_ts, title=None, slug=None):
    """Watch market WS for a NEW exit-band ask level appearing.

    Band 0.90-0.99 (exact_margin 0.94-0.99): the 1288 Exact Margin
    Tie exit printed 0.97, invisible to the old >=0.98 watch.
    price_change size is the aggregate level size, so seed from the
    initial book snapshot and trigger only on an increase (delta);
    a pre-existing level is baseline_existing_exit, logged once,
    not his fresh sell order. Every band price is watched (no
    early return on the first increment) so 0.97/0.96/0.95 prints
    are not masked by an earlier 0.98 wiggle. A quiet thin book
    may send nothing for minutes -- recv timeouts must not end
    the watch before the 15-minute window does.
    """
    lo, hi = exit_band_for(title, slug)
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
                            baseline = {}
                            for row in ev.get("asks") or []:
                                try:
                                    p, sz = float(row["price"]), \
                                        float(row["size"])
                                except (KeyError, TypeError, ValueError):
                                    continue
                                levels[p] = sz
                                if lo <= p <= hi and sz > 0:
                                    baseline[str(p)] = sz
                            if baseline:
                                log({"event":
                                     "sell_baseline_existing_exit",
                                     "wallet": wallet, "token": token,
                                     "slug": slug,
                                     "exit_band": [lo, hi],
                                     "levels": baseline,
                                     "secs_after_buy": round(
                                         time.time() - buy_ts, 1)})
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
                                if prev is None or not (lo <= price <= hi):
                                    continue
                                if size - prev >= 50:
                                    log({"event": "sell_order_seen",
                                         "wallet": wallet, "token": token,
                                         "slug": slug,
                                         "exit_band": [lo, hi],
                                         "price": price, "size": size,
                                         "delta_size": round(size - prev, 2),
                                         "secs_after_buy": round(
                                             time.time() - buy_ts, 1)})
            finally:
                hb.cancel()
    except Exception as exc:
        log({"event": "sell_watch_error", "wallet": wallet,
             "error": str(exc)})


async def poll_loop(rtds: RtdsDedupe):
    """60s Data API v2 poll per wallet, independent cursors/backoff."""
    from copy_trader import Http  # SOCKS-tunnel HTTP, as copy_trader
    poller = WalletPoller(load_poll_state())
    from miss_reason import MissReasonChecker
    miss_checker = MissReasonChecker()
    http = None
    print("data_api poll every", POLL_SECONDS, "s for",
          list(TARGETS.values()), flush=True)
    while True:
        now = time.time()
        for addr, name in TARGETS.items():
            st = poller.state[addr]
            if now < st.get("next_poll_at", 0):
                continue
            try:
                if http is None:
                    http = await asyncio.to_thread(Http)
                rows = await asyncio.to_thread(
                    fetch_wallet_activity, http, addr)
            except Exception as exc:
                st["failures"] = st.get("failures", 0) + 1
                delay = backoff_delay(st["failures"])
                st["next_poll_at"] = time.time() + delay
                log({"event": "data_api_poll_error", "wallet": name,
                     "failures": st["failures"], "retry_in_s": delay,
                     "rate_limited": "429" in str(exc),
                     "error": f"{type(exc).__name__}: {exc}"})
                save_poll_state(poller.state)
                continue
            was_seeded = st["seeded"]
            polled_at = time.time()
            fresh = poller.process_rows(addr, rows, polled_at, rtds)
            st["failures"] = 0
            st["next_poll_at"] = polled_at + POLL_SECONDS
            if not was_seeded:
                log({"event": "data_api_seeded", "wallet": name,
                     "cursor_ts": st["cursor_ts"],
                     "history_marked_seen": len(st["seen"])})
            for rec in fresh:
                log(rec)
                if rec.get("side") == "BUY":
                    # Coverage-gap closure: set-difference vs pool.
                    print(miss_checker.check(rec), flush=True)
                if rec.get("side") == "BUY" and rec.get("token"):
                    asyncio.create_task(watch_sell(
                        rec["token"], name, polled_at,
                        rec.get("title"), rec.get("slug")))
            save_poll_state(poller.state)
        await asyncio.sleep(5)


async def main():
    rtds = RtdsDedupe()
    asyncio.create_task(poll_loop(rtds))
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
                            trade_ts = _num(p.get("timestamp"))
                            rec = {"event": "fill", "source": "rtds",
                                   "wallet": TARGETS[wallet],
                                   "side": p.get("side"),
                                   "price": p.get("price"),
                                   "size": p.get("size"),
                                   "title": p.get("title"),
                                   "outcome": p.get("outcome"),
                                   "slug": p.get("slug"),
                                   "token": p.get("asset"),
                                   "tx_hash": (p.get("transactionHash")
                                               or p.get(
                                                   "transaction_hash")),
                                   "trade_ts": trade_ts}
                            log(rec)
                            # So the Data API poll dedupes this fill
                            # instead of double-logging it.
                            rtds.add(TARGETS[wallet], p.get("asset"),
                                     p.get("side"), p.get("size"),
                                     p.get("price"),
                                     trade_ts or time.time())
                            if p.get("side") == "BUY" and p.get("asset"):
                                asyncio.create_task(watch_sell(
                                    p["asset"], TARGETS[wallet],
                                    time.time(), p.get("title"),
                                    p.get("slug")))
                finally:
                    hb.cancel()
        except Exception as exc:
            print("reconnect", exc, flush=True)
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
