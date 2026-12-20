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
MAX_TOKENS = 100000  # no cap (user 2026-12-20)
RESCAN_SECONDS = 1800
SUBSCRIBE_BATCH = 100       # assets_ids per subscribe message (snapshot flood)
SUBSCRIBE_GAP_S = 0.2
LOG_MAX_PER_MIN = 300      # hard cap on ws_signals rows/minute
LOG_SAMPLE_MOD = 10        # non-fingerprint deltas sampled 1/10
PROBE_RESERVE = 50          # slots kept for probe pool (exact-score/UFC)
TARGET_WINDOW_DAYS = 14     # target pool: started or >14d out never enters
WINDOW_MIN_HOURS = 6        # event_start_time window (user 2026-12-20)
GAMMA_API = "https://gamma-api.polymarket.com"

# sportsMarketType enumeration (verified live 2026-12-20 on Gamma
# /markets + /events fanout): derivative types only. Moneyline
# variants excluded (rational favourite flow, adverse at 0.02).
# Unknown/new types are NOT hard-rejected by title: they enter via
# the kind fallback in tokens_from_markets and surface in rejected
# sampling / miss_reason reconciliation instead of vanishing.
SHADOW_MARKET_TYPES = frozenset({
    "spreads", "first_half_spreads", "second_half_spreads",
    "q1_spreads", "q2_spreads", "q3_spreads", "q4_spreads",
    "totals", "first_half_totals", "second_half_totals",
    "q1_totals", "q2_totals", "q3_totals", "q4_totals",
    "team_totals", "first_half_team_totals", "second_half_team_totals",
    "soccer_team_totals", "soccer_first_half_team_totals",
    "exact_margin", "soccer_exact_score", "soccer_halftime_result",
    "both_teams_to_score", "both_teams_to_score_first_half",
    "total_corners", "soccer_team_total_corners",
    "soccer_first_half_total_corners", "soccer_first_to_score",
    "soccer_player_goals", "soccer_player_goals_plus_assists",
    "soccer_anytime_goalscorer",
    "anytime_touchdowns", "two_plus_touchdowns",
    "passing_touchdowns", "team_touchdowns",
    "passing_yards", "rushing_yards", "receiving_yards", "receptions",
    "map_handicap",
})
# Pattern fallback for enumerated families with suffixes
# (round_handicap_game_1, round_over_under_game_2, ...).
SHADOW_TYPE_PREFIXES = ("round_handicap", "round_over_under",
                        "soccer_player_", "player_")


def shadow_type_ok(sports_market_type) -> bool:
    t = (sports_market_type or "").strip()
    return t in SHADOW_MARKET_TYPES or t.startswith(SHADOW_TYPE_PREFIXES)


def liquidity_prior(liq) -> str:
    """50/2000 historical profile as prior label only (user
    2026-12-20): never a hard reject; zero liquidity is allowed."""
    try:
        v = float(liq or 0)
    except (TypeError, ValueError):
        return "unknown"
    if v <= 0:
        return "zero"
    if v <= 50.0:
        return "le_50"
    if v <= 2000.0:
        return "le_2000"
    return "gt_2000"



def fingerprint_match(delta: float) -> str | None:
    """Which wallet size fingerprint a level delta matches, if any."""
    for tier in FINGERPRINT_TIERS:
        if abs(delta - tier) <= 1.0:
            return f"tier_{int(tier)}"
    if TMILLS_RANGE[0] <= delta <= TMILLS_RANGE[1]:
        return "tmills_100_130"
    return None


def bucket_of(meta: dict) -> str:
    """Sub-bucket for lead-time/timeout stats; never pool rhythms.

    Both touchdown O/U templates share the bucket (user 2026-12-20):
    player "Passing Touchdowns O/U 0.5" and team "Titans Total
    Touchdowns: O/U 2.5" -- the latter has a colon, so match the
    template words, not "Total Touchdowns O/U". It used to fall into
    plain "ou" and pool with unrelated totals rhythms.
    """
    title = (meta.get("title") or "").lower()
    if "passing touchdowns" in title or "total touchdowns" in title:
        return "ou_touchdown_under"
    return meta.get("kind") or "unknown"


def template_of(title: str, slug: str, kind: str | None,
                outcome: str) -> tuple[int, str, str]:
    """(rank, template, pool) for token-universe ordering.

    Template first, then time-to-game (user 2026-12-20): zero-volume
    thin books in his historical templates must not be squeezed out
    of the 500 cap by a liquidity sort. Exact Score Any Other and
    UFC champion futures are validation probes (pool="probe"),
    statistically isolated from the target pool; a reserve of slots
    keeps them subscribed without letting them crowd out targets.
    """
    title = title or ""
    low = title.lower()
    if kind == "champion_futures":
        return 3, "probe_ufc_futures", "probe"
    if kind == "exact_score" and "any other" in low:
        return 3, "probe_exact_score_any_other", "probe"
    if (slug or "").startswith("nfl-") and "2h spread" in low:
        return 0, "nfl_2h_spread", "target"
    if ("passing touchdowns" in low or "total touchdowns" in low) \
            and outcome == "Under":
        return 1, "ou_touchdown_under", "target"
    return 2, f"target_{kind or 'unknown'}", "target"


def subscription_batches(tokens: list, size: int = SUBSCRIBE_BATCH) -> list:
    return [tokens[i:i + size] for i in range(0, len(tokens), size)]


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


def target_band(side, price, kind) -> bool:
    """Only price bands we ever signal on; all other book levels are
    discarded at seed/change time so 28k books do not bloat state."""
    return (side == "BUY" and price == WATCH_PRICE) or \
        maker_band(side, price, kind)


def should_log_delta(token, delta, prev_size, size, is_watch) -> bool:
    """Log-rate policy: fingerprint/tmills positive increments always;
    any watch increment >=80 always (his size scale -- an aggregated
    delta like 111+50 must not be sampled away, 2026-12-20 audit);
    smaller positive increments sampled 1/10 (crc32, stable across
    restarts unlike hash()); negative only a full disappearance of
    a >=80 level. Baseline (unseeded) never reaches here."""
    if delta > 0:
        if is_watch and (fingerprint_match(delta) or delta >= 80):
            return True
        import zlib
        return (zlib.crc32(str(token).encode()) % LOG_SAMPLE_MOD) == 0
    return prev_size >= 80 and size == 0


def mirror_event(side, price):
    """Complement-token event -> pooled-token terms: opposite side,
    price 1-p. Complement skip is by mirrored price band, never by
    static YES/NO outcome (user 2026-12-20): a complement SELL @0.98
    IS the pooled BUY @0.02 level; anything whose mirror falls
    outside the target band is skipped, inside is translated and
    deduped by the level tracker (same aggregate size -> delta 0)."""
    return ("SELL" if side == "BUY" else "BUY"), round(1.0 - price, 10)


def complement_map(toks: dict) -> dict:
    """complement_token -> pooled token, only when the complement is
    not itself pooled (both-pooled markets handle each side direct)."""
    return {m["complement_token"]: tok for tok, m in toks.items()
            if m.get("complement_token")
            and m["complement_token"] not in toks}


def stamp_first_seen(toks: dict, prev: dict, now: float) -> dict:
    """Preserve each token's first pool-entry time across rescans so
    miss_reason can tell 'in pool at fill' from 'added later'
    (Bengals 13:03 fill vs 13:54 enumeration expansion)."""
    for tok, meta in toks.items():
        old = (prev.get(tok) or {}).get("first_seen_ts")
        meta["first_seen_ts"] = old if old else now
    return toks


class LogLimiter:
    """Per-minute hard cap; suppressed counted, never silently lost."""
    def __init__(self, max_per_min=LOG_MAX_PER_MIN):
        self.max_per_min = max_per_min
        self.window = None
        self.count = 0
        self.suppressed = 0

    def allow(self, now=None, priority=False) -> bool:
        """Priority (fingerprint watch increments) bypasses the cap:
        target-band fingerprint signals are never dropped to log
        limiting; the cap only sheds sampled/background rows."""
        if priority:
            self.bypassed = getattr(self, "bypassed", 0) + 1
            return True
        now = time.time() if now is None else now
        window = int(now // 60)
        if window != self.window:
            self.window, self.count = window, 0
        if self.count >= self.max_per_min:
            self.suppressed += 1
            return False
        self.count += 1
        return True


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

    def seed_book(self, token: str, bids: list, asks: list,
                  kind=None) -> None:
        # Target bands only (28k pool): stock levels seed silently,
        # empty books still count as seeded (empty_book, not dead).
        for side, rows in (("BUY", bids), ("SELL", asks)):
            for row in rows or []:
                try:
                    price = float(row["price"])
                    if not target_band(side, price, kind):
                        continue
                    self.levels[(token, side, price)] = float(row["size"])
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

    def reset_baseline(self, token: str | None = None) -> None:
        """Force re-baseline after reconnect/epoch/seq gap: the first
        book snapshot afterwards re-seeds, and pre-existing 0.02/0.98
        levels must not fire as fresh signals (user 2026-12-20)."""
        if token is None:
            self.levels.clear()
            self.seeded.clear()
        else:
            self.seeded.discard(token)
            for key in [k for k in self.levels if k[0] == token]:
                del self.levels[key]


REJECTED_PATH = os.path.join(ROOT, "lottery", "rejected_sample.jsonl")


def tokens_from_markets(markets: list[dict], limit: int = MAX_TOKENS,
                        now: float | None = None,
                        rejected_path: str | None = REJECTED_PATH) -> dict:
    """Shadow pool by sportsMarketType enumeration + event fanout.

    Selection (user 2026-12-20): slug/title/hard-liquidity/endDate
    gates replaced by (1) sportsMarketType in SHADOW_MARKET_TYPES
    (kind fallback only when the field is absent, e.g. UFC futures),
    (2) event_start_time window 6h-14d from gameStartTime, else the
    parent event's startTime (fanout), else endDate, (3) liquidity
    50/2000 kept as prior/sort label, never a reject -- zero and
    >2000 liquidity both enter for observation. side_ok still picks
    the non-adverse side. Probe pool (exact-score Any Other / UFC
    futures) statistically isolated; no token cap by default.
    """
    from lottery_orders import market_kind, parse_dt, parse_list, side_ok
    now = time.time() if now is None else now
    toks: dict[str, dict] = {}
    rejected = []
    for m in markets:
        if m.get("closed"):
            continue
        tokens = parse_list(m.get("clobTokenIds"))
        outcomes = parse_list(m.get("outcomes"))
        if len(tokens) != 2 or len(outcomes) != 2:
            continue
        title = m.get("question") or ""
        slug = m.get("slug") or ""
        kind = market_kind(title)
        smt = m.get("sportsMarketType")
        if smt:
            if not shadow_type_ok(smt):
                if len(rejected) < 200:
                    rejected.append({
                        "ts": time.time(), "slug": slug, "title": title,
                        "sports_market_type": smt,
                        "rejected_reason": "type_not_enumerated"})
                continue
        elif kind not in ("spread", "ou", "player_prop", "exact_score",
                          "champion_futures"):
            continue  # no type field and no known kind: not shadow
        start = parse_dt(m.get("gameStartTime"))
        time_source = "gameStartTime"
        if start is None:
            start = parse_dt(m.get("_event_start_time"))
            time_source = "event_start_time"
        if start is None:
            start = parse_dt(m.get("endDate"))
            time_source = "endDate"
        end_ts = start.timestamp() if start else None
        is_probe_futures = kind == "champion_futures"
        if end_ts is not None and not is_probe_futures:
            if end_ts < now + WINDOW_MIN_HOURS * 3600:
                continue  # inside 6h / already started
            if end_ts > now + TARGET_WINDOW_DAYS * 86400:
                continue  # beyond 14d window
        liq = float(m.get("liquidity") or 0)
        for idx, (token, outcome) in enumerate(zip(tokens, outcomes)):
            if not side_ok(title, outcome, slug):
                if len(rejected) < 200:
                    rejected.append({
                        "ts": time.time(), "slug": slug, "title": title,
                        "outcome": outcome, "kind": kind,
                        "sports_market_type": smt,
                        "rejected_reason": "side_not_ok"})
                continue
            rank, template, pool = template_of(title, slug, kind, outcome)
            toks[token] = {
                "slug": slug, "title": title, "outcome": outcome,
                "kind": kind, "pool": pool, "template": template,
                "template_rank": rank,
                "sports_market_type": smt,
                "game_id": m.get("gameId") or m.get("_event_game_id"),
                "event_slug": m.get("_event_slug"),
                "liquidity": liq,
                "liquidity_prior": liquidity_prior(liq),
                "volume": float(m.get("volume") or 0),
                "end_ts": end_ts,
                "time_source": time_source,
                "complement_token": tokens[1 - idx],
                "complement_outcome": outcomes[1 - idx],
            }

    def sort_key(kv):
        meta = kv[1]
        return (meta["template_rank"],
                meta["end_ts"] if meta["end_ts"] is not None else float("inf"),
                meta["liquidity"], meta["slug"])

    target = sorted((kv for kv in toks.items()
                     if kv[1]["pool"] == "target"), key=sort_key)
    probe = sorted((kv for kv in toks.items()
                    if kv[1]["pool"] == "probe"), key=sort_key)
    if limit >= len(target) + len(probe):
        picked = target + probe
    else:
        probe_n = min(len(probe), PROBE_RESERVE, limit)
        target_n = min(len(target), max(0, limit - probe_n))
        picked = target[:target_n] + probe[:probe_n]
        if len(picked) < limit:
            rest = target[target_n:] + probe[probe_n:]
            picked += rest[:limit - len(picked)]
    if rejected_path:
        try:
            with open(rejected_path, "w") as f:  # latest scan, no bloat
                for rec in rejected:
                    f.write(json.dumps(rec) + "\n")
        except OSError:
            pass
    return dict(picked[:limit])


def scan_shadow_markets(http) -> list[dict]:
    """Gamma /events fanout: every market of every sports event in
    the 6h-14d window, tagged with parent game_id/event start.

    Replaces the slug/title/liquidity-capped /markets scan for the
    shadow pool (user 2026-12-20): no liquidity_num_max, no volume
    ordering (zero-volume thin books are the habitat), pagination by
    endDate ascending. UFC champion futures (outside window) pulled
    by event slug as probe. Read-only.
    """
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    params = {
        "active": "true", "closed": "false", "tag_id": "1",
        "limit": "100", "order": "endDate", "ascending": "true",
        "end_date_min": (now + timedelta(hours=WINDOW_MIN_HOURS)
                         ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_date_max": (now + timedelta(days=TARGET_WINDOW_DAYS)
                         ).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    found: list[dict] = []
    seen: set = set()
    # Gamma rejects offset >~2000 (422); slice the window by day so
    # far-out games (his 284h Bengals exact-margin) are not truncated
    # by the nearest-first pagination cap.
    for day in range(TARGET_WINDOW_DAYS + 1):
        lo = now + timedelta(hours=WINDOW_MIN_HOURS) + timedelta(days=day)
        hi = min(lo + timedelta(days=1),
                 now + timedelta(days=TARGET_WINDOW_DAYS))
        if lo >= hi:
            break
        day_params = {**params,
                      "end_date_min": lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "end_date_max": hi.strftime("%Y-%m-%dT%H:%M:%SZ")}
        for offset in range(0, 2000, 100):
            try:
                events = http.get_json(f"{GAMMA_API}/events",
                                       {**day_params, "offset": str(offset)})
            except Exception as exc:
                print(f"shadow scan day={day} offset={offset} failed: "
                      f"{exc}", flush=True)
                break
            if not isinstance(events, list) or not events:
                break
            for event in events:
                for m in event.get("markets") or []:
                    if m.get("id") in seen:
                        continue
                    seen.add(m.get("id"))
                    m["_event_game_id"] = event.get("gameId")
                    m["_event_slug"] = event.get("slug")
                    m["_event_start_time"] = (event.get("startTime")
                                              or event.get("endDate"))
                    found.append(m)
    try:
        events = http.get_json(
            f"{GAMMA_API}/events",
            {"slug": "who-will-become-a-ufc-champion-in-2026"})
        for event in events if isinstance(events, list) else []:
            for m in event.get("markets") or []:
                if m.get("id") in seen:
                    continue
                seen.add(m.get("id"))
                m["_event_game_id"] = event.get("gameId")
                m["_event_slug"] = event.get("slug")
                m["_event_start_time"] = (event.get("startTime")
                                          or event.get("endDate"))
                found.append(m)
    except Exception as exc:
        print(f"champion futures scan failed: {exc}", flush=True)
    print(f"shadow scan: {len(found)} markets from event fanout",
          flush=True)
    return found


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
        toks = tokens_from_markets(scan_shadow_markets(Http()))
        if toks:
            try:
                prev = json.load(open(TOKENS_PATH))["tokens"]
            except Exception:
                prev = {}
            stamp_first_seen(toks, prev, time.time())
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


SHARD_SIZE = 3000  # one WS conn died ~16k snapshots (2026-12-20)


async def run_session(toks: dict, proxy) -> None:
    items = list(toks.items())
    shards = [dict(items[i:i + SHARD_SIZE])
              for i in range(0, len(items), SHARD_SIZE)]
    print(f"monitoring {len(toks)} tokens in {len(shards)} shards",
          flush=True)
    await asyncio.gather(*(
        _run_shard(shard, proxy, delay=idx * 2.0)
        for idx, shard in enumerate(shards)))


async def _run_shard(toks: dict, proxy, delay: float = 0.0) -> None:
    await asyncio.sleep(delay)
    # Fresh tracker per session: reconnect forces baseline re-seed
    # from book snapshots; resting levels never re-fire as signals.
    tracker = LevelTracker()
    limiter = LogLimiter()
    comp = complement_map(toks)
    stats = {"signals": 0, "unseeded_dropped": 0,
             "complement_mirror_used": 0,
             "complement_band_skipped": 0, "sampled_out": 0}
    async with websockets.connect(WS_URL, proxy=proxy,
                                  ping_interval=None) as ws:
        # Batched subscribe (<=100/message, small gaps) so 500 book
        # snapshots don't arrive as one flood (user 2026-12-20).
        # First batch is the initial market subscribe; later batches
        # use the dynamic-subscription operation.
        for i, batch in enumerate(subscription_batches(list(toks))):
            if i == 0:
                await ws.send(json.dumps({"assets_ids": batch,
                                          "type": "market"}))
            else:
                await ws.send(json.dumps({"operation": "subscribe",
                                          "assets_ids": batch}))
            await asyncio.sleep(SUBSCRIBE_GAP_S)
        print(f"monitoring {len(toks)} tokens", flush=True)
        hb = asyncio.create_task(heartbeat(ws))
        deadline = time.time() + RESCAN_SECONDS
        last_stats = time.time()
        try:
            while time.time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), 60)
                except asyncio.TimeoutError:
                    print(f"shard stats seeded={len(tracker.seeded)}/"
                          f"{len(toks)} {stats} limiter_suppressed="
                          f"{limiter.suppressed} bypassed="
                          f"{getattr(limiter, 'bypassed', 0)}",
                          flush=True)
                    continue
                if raw in ("PONG", "PING"):
                    continue
                try:
                    events = json.loads(raw)
                except Exception:
                    continue
                if isinstance(events, dict):
                    events = [events]
                if time.time() - last_stats > 300:
                    last_stats = time.time()
                    print(f"shard stats seeded={len(tracker.seeded)}/"
                          f"{len(toks)} {stats} limiter_suppressed="
                          f"{limiter.suppressed} bypassed="
                          f"{getattr(limiter, 'bypassed', 0)}",
                          flush=True)
                for ev in events:
                    etype = ev.get("event_type")
                    if etype == "book":
                        _tok = ev.get("asset_id")
                        _bids, _asks = ev.get("bids"), ev.get("asks")
                        if _tok in comp:
                            # Mirror-seed only if direct book not yet
                            # seen; complement asks @0.98 are pooled
                            # bids @0.02 (price-band translation).
                            _tok = comp[_tok]
                            if _tok in tracker.seeded:
                                continue
                            def _mir(rows):
                                out = []
                                for r in rows or []:
                                    try:
                                        out.append({
                                            "price": str(round(
                                                1 - float(r["price"]), 10)),
                                            "size": r["size"]})
                                    except (KeyError, TypeError,
                                            ValueError):
                                        continue
                                return out
                            _bids, _asks = _mir(_asks), _mir(_bids)
                            stats["complement_mirror_used"] += 1
                        elif _tok not in toks:
                            continue  # unknown token, no meta
                        tracker.seed_book(_tok, _bids, _asks,
                                          (toks.get(_tok) or {}).get("kind"))
                        if len(tracker.seeded) % 100 == 0:
                            print(f"baseline seeded "
                                  f"{len(tracker.seeded)}/{len(toks)}",
                                  flush=True)
                    elif etype == "price_change":
                        for ch in ev.get("price_changes") or []:
                            token = ch.get("asset_id")
                            try:
                                price = float(ch.get("price") or 0)
                                size = float(ch.get("size") or 0)
                            except (TypeError, ValueError):
                                continue
                            side = ch.get("side")
                            via_complement = False
                            if token in comp:
                                # Price-band execution: translate to
                                # pooled terms, then the target-band
                                # gate below decides keep/skip.
                                token = comp[token]
                                side, price = mirror_event(side, price)
                                via_complement = True
                            elif token not in toks:
                                continue  # unknown token, no meta
                            meta = toks.get(token, {})
                            if not target_band(side, price,
                                               meta.get("kind")):
                                if via_complement:
                                    stats["complement_band_skipped"] += 1
                                continue  # keep only target-band state
                            if via_complement:
                                stats["complement_mirror_used"] += 1
                            delta = tracker.apply_change(
                                token, side, price, size)
                            is_watch = (side == "BUY"
                                        and price == WATCH_PRICE)
                            is_maker = maker_band(side, price,
                                                  meta.get("kind"))
                            if delta is None or abs(delta) < MIN_DELTA \
                                    or not (is_watch or is_maker):
                                continue
                            # Baseline never signals: token must have
                            # a seeded book snapshot first.
                            if token not in tracker.seeded:
                                stats["unseeded_dropped"] += 1
                                continue
                            if not should_log_delta(token, delta,
                                                    size - delta, size,
                                                    is_watch):
                                stats["sampled_out"] += 1
                                continue
                            _prio = bool(delta > 0 and is_watch
                                         and fingerprint_match(delta))
                            if not limiter.allow(priority=_prio):
                                continue
                            rec = {
                                "ts": time.time(), "event": "level_delta",
                                "slug": meta.get("slug"),
                                "title": meta.get("title"),
                                "outcome": meta.get("outcome"),
                                "kind": meta.get("kind"),
                                "pool": meta.get("pool"),
                                "template": meta.get("template"),
                                "bucket": bucket_of(meta),
                                "token": token,
                                "via_complement": via_complement,
                                "side": side,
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
                                "baseline_seeded": token in tracker.seeded,
                                "time_source": meta.get("time_source"),
                                "event_ts": ev.get("timestamp"),
                                "hours_to_end": (
                                    round((meta["end_ts"] - time.time()) / 3600, 1)
                                    if meta.get("end_ts") else None),
                            }
                            if delta > 0 and is_watch:
                                rec["fingerprint"] = fingerprint_match(delta)
                                rec["grade"] = grade(delta, meta)
                            stats["signals"] += 1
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
