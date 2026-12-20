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
import subprocess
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


def is_exact_score_any_other(title: str, slug: str = "") -> bool:
    low = (title or "").lower()
    return "exact score" in low and "any other" in low


def is_specific_exact_score(title: str, slug: str = "") -> bool:
    """Concrete scoreline market (``Exact Score: Everton 1 - 5
    Sunderland?``), as opposed to Any Other / Exact Margin.

    0xf2f66c's 0.95->0.99 main line (2026-12-20 14:23 CST fills:
    Ipswich 5-0, Hull 4-3, Everton 1-5, Coventry 4-3, all No @0.95)
    lives here. Live ``lottery_orders.side_ok`` deliberately admits
    only Any Other / Exact Margin No, so these tokens never entered
    the shadow pool and every fill classified not_in_pool_unknown.
    Shadow selection admits the No side as its own probe template;
    live side_ok semantics are unchanged (no live orders)."""
    low = (title or "").lower()
    if "exact margin" in low or "any other" in low:
        return False
    if "exact score" in low:
        return True
    s = slug or ""
    return "-exact-score-" in s and "any-other" not in s


def bucket_of(meta: dict) -> str:
    """Sub-bucket for lead-time/timeout stats; never pool rhythms.

    Both touchdown O/U templates share the bucket (user 2026-12-20):
    player "Passing Touchdowns O/U 0.5" and team "Titans Total
    Touchdowns: O/U 2.5" -- the latter has a colon, so match the
    template words, not "Total Touchdowns O/U". It used to fall into
    plain "ou" and pool with unrelated totals rhythms.
    """
    title = (meta.get("title") or "").lower()
    if "exact margin" in title or meta.get("sports_market_type") == "exact_margin":
        # Own sub-bucket (1288 Tie sample 2026-12-20): exit at 0.97,
        # never pooled with exact-score/0.98 rhythms.
        return "exact_margin_tie" if "tie" in title else "exact_margin_002"
    if "passing touchdowns" in title or "total touchdowns" in title:
        return "ou_touchdown_under"
    # Specific scoreline / Any Other are separate probe rhythms
    # (0.95 maker vs 0.02 lottery); never pool them as "exact_score".
    if is_specific_exact_score(meta.get("title") or "",
                               meta.get("slug") or ""):
        return "exact_score_specific"
    if is_exact_score_any_other(meta.get("title") or "",
                                meta.get("slug") or ""):
        return "exact_score_any_other"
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
    if kind == "exact_score" and is_specific_exact_score(title, slug):
        # Own probe template: 0.94-0.97 maker band, statistically
        # isolated from Any Other and from the 0.02 target pool.
        return 3, "probe_exact_score_specific", "probe"
    if (slug or "").startswith("nfl-") and "2h spread" in low:
        return 0, "nfl_2h_spread", "target"
    if ("passing touchdowns" in low or "total touchdowns" in low) \
            and outcome == "Under":
        return 1, "ou_touchdown_under", "target"
    return 2, f"target_{kind or 'unknown'}", "target"


def shadow_side_ok(title: str, outcome: str, slug: str = "",
                   kind: str | None = None) -> bool:
    """Shadow-pool side selection. Identical to live ``side_ok``
    except specific Exact Score markets, whose No side enters the
    probe pool for observation (0xf2f66c 0.95->0.99 line). The Yes
    side never enters. This does NOT change live side_ok: the
    paused lottery line still cannot hang these markets."""
    if kind == "exact_score" and is_specific_exact_score(title, slug):
        return outcome == "No"
    from lottery_orders import side_ok
    return side_ok(title, outcome, slug)


def subscription_batches(tokens: list, size: int = SUBSCRIBE_BATCH) -> list:
    return [tokens[i:i + size] for i in range(0, len(tokens), size)]


EXIT_BAND = (0.90, 0.99)            # general exit SELL monitoring
EXACT_MARGIN_EXIT_BAND = (0.94, 0.99)


def is_exact_margin(kind=None, meta=None) -> bool:
    meta = meta or {}
    return (meta.get("sports_market_type") == "exact_margin"
            or "exact margin" in (meta.get("title") or "").lower())


def exit_band(side, price, kind=None, meta=None) -> bool:
    """Exit SELL monitoring band (user 2026-12-20, 1288 sample):
    he exited Exact Margin Tie at 0.97, outside the old hard-coded
    SELL 0.98-0.99 band, so no exit increment could ever be seen.
    General exit band 0.90-0.99; exact_margin 0.94-0.99. Monitoring
    only -- a level in band is not assumed to be his sell order."""
    if side != "SELL":
        return False
    lo, hi = (EXACT_MARGIN_EXIT_BAND if is_exact_margin(kind, meta)
              else EXIT_BAND)
    return lo - 1e-9 <= price <= hi + 1e-9


def maker_band(side, price, kind, meta=None) -> bool:
    """Exact-score maker profile (user 2026-12-20): his 0.97 buys are
    resting BUY bids, so watch BUY 0.94-0.97 increments; SELL side
    is the widened exit band above. Market eligibility never
    depends on an ask existing (ask=null is the norm)."""
    if side == "SELL":
        return exit_band(side, price, kind, meta)
    if kind != "exact_score":
        return False
    if side == "BUY":
        return 0.94 <= price <= 0.97
    return False


def target_band(side, price, kind=None, meta=None) -> bool:
    """Only price bands we ever signal on; all other book levels are
    discarded at seed/change time so 28k books do not bloat state."""
    return (side == "BUY" and price == WATCH_PRICE) or \
        maker_band(side, price, kind, meta)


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


def should_log_band(template, side, price) -> bool:
    """Log gate by template/band. Specific Exact Score probe tokens
    (7,108 added 2026-12-20) carry hunter-mirror BUY 0.02 levels on
    every scoreline (~600 signals/min, 61% of specific-template
    rows) -- that is not 0xf2f66c's profile (he buys No @0.95) and
    it floods ws_signals / the per-shard log limiter. Suppress only
    the lottery_002 log row for this template: pool subscription,
    bid_002 census, maker BUY 0.94-0.97 and exit SELL logging all
    stay. Any Other 0.02 logging is unchanged (his lottery line)."""
    if template == "probe_exact_score_specific" \
            and side == "BUY" and price == WATCH_PRICE:
        return False
    return True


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
                  kind=None, meta=None) -> None:
        # Target bands only (28k pool): stock levels seed silently,
        # empty books still count as seeded (empty_book, not dead).
        for side, rows in (("BUY", bids), ("SELL", asks)):
            for row in rows or []:
                try:
                    price = float(row["price"])
                    if not target_band(side, price, kind, meta):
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
            # Seeded book with level absent = 0 baseline, so the
            # first increment is genuinely new (e.g. 0.97 exit ask
            # appearing after an empty-ask snapshot). Unseeded
            # first sighting may be stock: baseline only.
            return size if token in self.seeded else None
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
CENSUS_PATH = os.path.join(ROOT, "lottery", "bid_002_census.jsonl")
REGISTRY_SNAPSHOT_PATH = os.path.join(ROOT, "lottery",
                                      "bid_002_registry.json")
WALLET_FILLS_PATH = os.path.join(ROOT, "lottery", "wallet_fills.jsonl")
CENSUS_BAND = (0.01, 0.03)   # census band; core level is 0.02
CENSUS_INTERVAL_S = 300



def _quantiles(values):
    if not values:
        return None
    v = sorted(values)
    def q(p):
        return round(v[min(len(v) - 1, int(p * len(v)))], 2)
    return {"n": len(v), "min": round(v[0], 2), "p25": q(0.25),
            "median": q(0.5), "p75": q(0.75), "p90": q(0.9),
            "max": round(v[-1], 2)}


class Bid002Registry:
    """0.02 bid census / reverse-coverage audit (user 2026-12-20).

    Aggregate book data cannot say WHOSE 0.02 bid it is, but it can
    census how many markets currently carry a 0.01-0.03 BUY level,
    how big, how long it lives, and whether it is eaten or
    cancelled. Census ONLY: an entry never triggers a shadow fill
    (queue-ahead + eaten-through logic in shadow_sim still owns
    that) and never identifies a wallet (Data API 60s poll does).

    Canonical entries are pooled tokens. Complement tokens are
    read-only: a complement BUY in band is a real bid on the other
    outcome (recorded, is_complement=True, excluded from the
    canonical market count); a complement SELL @0.97-0.99 is the
    SAME economic level as pooled BUY @0.01-0.03, so it updates the
    canonical entry and only increments complement_equivalent_obs
    -- never a second strategy leg. outcome/outcome_index recorded
    so the equivalent leg is never mistaken for another order.

    Baseline: a level present in the first book snapshot is
    baseline_existing (left-censored: it may have rested long
    before subscription); its lifetime is reported separately and
    never pooled with post-seed lifetimes. Eaten vs cancelled:
    price_change alone cannot tell; a taker SELL trade in band
    (last_trade_price) shortly before the level zeroes marks it
    eaten, otherwise cancelled.
    """

    def __init__(self):
        self.started_ts = time.time()
        self.entries: dict[tuple, dict] = {}   # (token, price) -> entry
        self.history: list[dict] = []          # completed episodes
        self.complement_equivalent_obs = 0
        self.complement_band_obs = 0
        self.trades_in_band = 0

    @staticmethod
    def in_band(price) -> bool:
        return CENSUS_BAND[0] - 1e-9 <= price <= CENSUS_BAND[1] + 1e-9

    def _new(self, token, price, size, meta, now, baseline,
             is_complement, outcome, outcome_index):
        e = {"token_id": token,
             "condition_id": meta.get("condition_id") or meta.get("slug"),
             "slug": meta.get("slug"), "outcome": outcome,
             "outcome_index": outcome_index,
             "side": "BUY", "price": price, "size": size,
             "first_seen": now, "last_change": now,
             "baseline_seeded": bool(baseline),
             "baseline_existing": bool(baseline),
             "peak_size": size, "status": "active",
             "is_complement": bool(is_complement),
             "pool": meta.get("pool"), "template": meta.get("template"),
             "bucket": bucket_of(meta) if meta else None,
             "liquidity_prior": meta.get("liquidity_prior"),
             "last_trade_ts": None, "eaten_volume": 0.0,
             "ended_ts": None}
        self.entries[(token, price)] = e
        return e

    def apply_level(self, token, price, size, meta=None, now=None,
                    baseline=False, is_complement=False,
                    outcome=None, outcome_index=None):
        """One aggregate BUY level observation in census band."""
        if not self.in_band(price):
            return None
        now = time.time() if now is None else now
        meta = meta or {}
        price = round(price, 4)
        e = self.entries.get((token, price))
        if e is None or e["status"] != "active":
            if size <= 0:
                return None
            return self._new(token, price, size, meta, now, baseline,
                             is_complement,
                             outcome if outcome is not None
                             else meta.get("outcome"),
                             outcome_index if outcome_index is not None
                             else meta.get("outcome_index"))
        if size == e["size"]:
            return e  # same aggregate re-reported (direct+mirror dup)
        e["size"] = size
        e["last_change"] = now
        e["peak_size"] = max(e["peak_size"], size)
        if size <= 0:
            eaten = (e["last_trade_ts"] is not None
                     and now - e["last_trade_ts"] <= 120)
            e["status"] = "eaten" if eaten else "cancelled"
            e["ended_ts"] = now
            e["lifetime_s"] = round(now - e["first_seen"], 2)
            self.history.append(dict(e))
            if len(self.history) > 20000:
                self.history = self.history[-20000:]
        return e

    def seed_book(self, token, bids, meta=None, now=None,
                  is_complement=False, outcome=None,
                  outcome_index=None):
        for row in bids or []:
            try:
                price, size = float(row["price"]), float(row["size"])
            except (KeyError, TypeError, ValueError):
                continue
            if self.in_band(price) and size > 0:
                self.apply_level(token, price, size, meta, now,
                                 baseline=True,
                                 is_complement=is_complement,
                                 outcome=outcome,
                                 outcome_index=outcome_index)

    def on_trade(self, token, price, side, size, now=None):
        """Taker SELL in band eats the bid; stamps the entry so a
        following zeroing is eaten, not cancelled. Census only."""
        now = time.time() if now is None else now
        if side != "SELL" or not self.in_band(price):
            return
        self.trades_in_band += 1
        e = self.entries.get((token, round(price, 4)))
        if e is not None and e["status"] == "active":
            e["last_trade_ts"] = now
            e["eaten_volume"] += size

    def active(self, core_only=False, canonical_only=True):
        return [e for e in self.entries.values()
                if e["status"] == "active" and e["size"] > 0
                and (not core_only or e["price"] == WATCH_PRICE)
                and (not canonical_only or not e["is_complement"])]

    def target_fill_ratio(self, fills):
        """Wallet BUY fills @~0.02: did a registry 0.02 entry for
        that token exist before trade_ts (WS saw it first), and was
        it still active at fill time? Identity stays Data API's;
        this only measures pre-fill book visibility."""
        seen = active_at = total = excluded_pre = 0
        preexisting = incremental = 0
        depth_before = []
        for f in fills:
            try:
                price, trade_ts = float(f["price"]), float(f["trade_ts"])
            except (KeyError, TypeError, ValueError):
                continue
            if f.get("side") != "BUY" or price > 0.021:
                continue
            if trade_ts < self.started_ts:
                # Registry did not exist yet (e.g. Bengals 13:03);
                # counting it would fake a 0% visibility ratio.
                excluded_pre += 1
                continue
            total += 1
            token = str(f.get("token") or "")
            eps = [e for e in list(self.entries.values()) + self.history
                   if e["token_id"] == token
                   and e["price"] == WATCH_PRICE
                   and not e["is_complement"]]
            live = [e for e in eps if e["first_seen"] <= trade_ts
                    and (e["ended_ts"] is None
                         or e["ended_ts"] >= trade_ts)]
            if any(e["first_seen"] <= trade_ts for e in eps):
                seen += 1
            if live:
                active_at += 1
                depth_before.append(max(e["peak_size"] for e in live))
                # Split (user 2026-12-20): baseline stock eaten
                # (1288 sample) vs a post-seed increment we saw
                # arrive. A fill can be both if episodes overlap.
                if any(e["baseline_existing"] for e in live):
                    preexisting += 1
                if any(not e["baseline_existing"] for e in live):
                    incremental += 1
        return {"target_buy_fills": total,
                "fills_excluded_pre_registry": excluded_pre,
                "seen_before_fill": seen,
                "active_at_fill": active_at,
                "target_fill_in_registry_ratio":
                    round(seen / total, 4) if total else None,
                "active_at_fill_ratio":
                    round(active_at / total, 4) if total else None,
                "preexisting_baseline_fills": preexisting,
                "incremental_fills": incremental,
                "preexisting_ratio":
                    round(preexisting / total, 4) if total else None,
                "incremental_ratio":
                    round(incremental / total, 4) if total else None,
                "depth_002_before_fill": _quantiles(depth_before)}

    def aggregate(self, pool_size=None, fills=None, now=None):
        now = time.time() if now is None else now
        core = self.active(core_only=True)
        band = self.active()
        comp = [e for e in self.entries.values()
                if e["status"] == "active" and e["is_complement"]]
        markets = {e["condition_id"] for e in core}
        by = lambda key: {k: sum(1 for e in core if e.get(key) == k)
                          for k in sorted({str(e.get(key)) for e in core})}
        done = [e for e in self.history if not e["baseline_existing"]]
        done_base = [e for e in self.history if e["baseline_existing"]]
        rec = {
            "event": "bid_002_census", "ts": now,
            "pool_tokens": pool_size,
            "markets_with_bid_002_active": len(markets),
            "tokens_with_bid_002_active": len(core),
            "share_of_pool": (round(len(core) / pool_size, 4)
                              if pool_size else None),
            "band_001_003_active_tokens": len(band),
            "band_by_price": {str(p): sum(1 for e in band
                                          if e["price"] == p)
                              for p in (0.01, 0.02, 0.03)},
            "core_size_dist": _quantiles([e["size"] for e in core]),
            "core_peak_size_dist": _quantiles(
                [e["peak_size"] for e in core]),
            "core_baseline_existing": sum(
                1 for e in core if e["baseline_existing"]),
            "core_by_pool": by("pool"),
            "core_by_template": by("template"),
            "core_by_liquidity_prior": by("liquidity_prior"),
            "complement_active_tokens": len(comp),
            "complement_core_002_active": sum(
                1 for e in comp if e["price"] == WATCH_PRICE),
            "complement_equivalent_obs": self.complement_equivalent_obs,
            "complement_band_obs": self.complement_band_obs,
            "trades_in_band": self.trades_in_band,
            "completed_episodes": len(self.history),
            "002_bid_lifetime_dist": _quantiles(
                [e["lifetime_s"] for e in done
                 if e["price"] == WATCH_PRICE]),
            "lifetime_baseline_existing_dist": _quantiles(
                [e["lifetime_s"] for e in done_base
                 if e["price"] == WATCH_PRICE]),
            "ended_by_status": {
                st: sum(1 for e in self.history if e["status"] == st)
                for st in ("cancelled", "eaten")},
            "census_only": True,
        }
        rec.update(self.target_fill_ratio(fills or []))
        return rec


def load_wallet_buy_fills(path=WALLET_FILLS_PATH, tail_bytes=5_000_000):
    fills, seen = [], set()
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - tail_bytes))
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("event") != "fill" or rec.get("side") != "BUY":
                    continue
                key = (rec.get("tx_hash"), rec.get("token"),
                       rec.get("side"), rec.get("size"),
                       rec.get("price"))
                if key in seen:
                    continue
                seen.add(key)
                if rec.get("trade_ts") is None:
                    rec["trade_ts"] = rec.get("ts")
                fills.append(rec)
    except OSError:
        pass
    return fills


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
    >2000 liquidity both enter for observation. shadow_side_ok
    picks the non-adverse side (= live side_ok, plus specific
    Exact Score No as probe; Yes never enters). Probe pool
    (exact-score Any Other + specific scorelines / UFC futures)
    statistically isolated; no token cap by default. Specific
    scorelines carry kind="exact_score" (market_kind title rule)
    and sportsMarketType="soccer_exact_score" (enumerated), so
    maker_band BUY 0.94-0.97 / exit SELL band apply to them.
    """
    from lottery_orders import market_kind, parse_dt, parse_list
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
            if not shadow_side_ok(title, outcome, slug, kind):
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
                "condition_id": (m.get("conditionId")
                                 or m.get("condition_id") or slug),
                "outcome_index": idx,
                "complement_outcome_index": 1 - idx,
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


POOL_ALERTS_PATH = os.path.join(ROOT, "lottery", "pool_alerts.jsonl")
POOL_SHRINK_ALERT_RATIO = 0.80   # new < 80% of prev -> alert
SCAN_PAGE_RETRIES = 3


def _get_json_retry(http, url, params, retries=SCAN_PAGE_RETRIES,
                    sleep_fn=time.sleep):
    """One Gamma page with retries. A single read timeout used to
    abort the whole day slice (2026-12-20 14:35 CST restart: day=0
    offset=200 timed out, pool silently halved 28,068 -> 14,864,
    ou_touchdown_under 135 -> 6). Retry, then raise so the caller
    marks the scan incomplete instead of trusting a truncated pool."""
    last = None
    for attempt in range(retries):
        try:
            return http.get_json(url, params)
        except Exception as exc:  # noqa: BLE001 - retry any page error
            last = exc
            if attempt + 1 < retries:
                sleep_fn(2.0 * (attempt + 1))
    raise last


def scan_shadow_markets(http, stats: dict | None = None,
                        sleep_fn=time.sleep) -> list[dict]:
    """Gamma /events fanout: every market of every sports event in
    the 6h-14d window, tagged with parent game_id/event start.

    Replaces the slug/title/liquidity-capped /markets scan for the
    shadow pool (user 2026-12-20): no liquidity_num_max, no volume
    ordering (zero-volume thin books are the habitat), pagination by
    endDate ascending. UFC champion futures (outside window) pulled
    by event slug as probe. Read-only.

    ``stats`` (optional out-param): pages_failed / failed_pages /
    complete. A page that still fails after retries truncates its
    day slice, so the scan is incomplete and load_universe must
    merge the previous pool rather than silently shrink coverage.
    """
    from datetime import timedelta
    if stats is not None:
        stats.update({"pages_failed": 0, "failed_pages": [],
                      "complete": True})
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

    def _add(events):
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
                events = _get_json_retry(
                    http, f"{GAMMA_API}/events",
                    {**day_params, "offset": str(offset)},
                    sleep_fn=sleep_fn)
            except Exception as exc:
                print(f"shadow scan day={day} offset={offset} failed "
                      f"after retries: {exc} (scan INCOMPLETE)",
                      flush=True)
                if stats is not None:
                    stats["pages_failed"] += 1
                    stats["failed_pages"].append(
                        {"day": day, "offset": offset,
                         "error": str(exc)[:200]})
                    stats["complete"] = False
                break
            if not isinstance(events, list) or not events:
                break
            _add(events)
    try:
        _add(_get_json_retry(
            http, f"{GAMMA_API}/events",
            {"slug": "who-will-become-a-ufc-champion-in-2026"},
            sleep_fn=sleep_fn))
    except Exception as exc:
        print(f"champion futures scan failed after retries: {exc} "
              f"(scan INCOMPLETE)", flush=True)
        if stats is not None:
            stats["pages_failed"] += 1
            stats["failed_pages"].append(
                {"day": "ufc_futures", "offset": 0,
                 "error": str(exc)[:200]})
            stats["complete"] = False
    print(f"shadow scan: {len(found)} markets from event fanout"
          f"{'' if not stats or stats['complete'] else ' INCOMPLETE'}",
          flush=True)
    return found


def merge_prev_pool(new: dict, prev: dict, now: float) -> dict:
    """Union with previous pool after an incomplete scan: keep prev
    tokens still outside the 6h window (probe futures end far out;
    end_ts=None kept). New meta wins. Observation only -- a token
    that closed meanwhile just sits quiet until the next complete
    scan prunes it; silently losing half the pool is worse."""
    merged = dict(new)
    for tok, meta in (prev or {}).items():
        if tok in merged:
            continue
        end_ts = (meta or {}).get("end_ts")
        if end_ts is not None and end_ts < now + WINDOW_MIN_HOURS * 3600:
            continue
        merged[tok] = meta
    return merged


def pool_shrink_check(prev_n: int, new_n: int, final_n: int,
                      complete: bool, failed_pages=None,
                      alerts_path: str | None = POOL_ALERTS_PATH,
                      now: float | None = None) -> dict | None:
    """Alert (journal + pool_alerts.jsonl) when a rescan shrinks the
    pool by >20% or was incomplete. Returns the alert rec or None.
    Coverage must never shrink silently (28,068 -> 14,864 incident)."""
    now = time.time() if now is None else now
    shrunk = bool(prev_n and new_n < POOL_SHRINK_ALERT_RATIO * prev_n)
    if not shrunk and complete:
        return None
    rec = {"event": "pool_shrink_alert", "ts": now,
           "prev_pool_tokens": prev_n, "scanned_pool_tokens": new_n,
           "final_pool_tokens": final_n,
           "shrink_ratio": (round(new_n / prev_n, 4) if prev_n else None),
           "scan_complete": complete,
           "failed_pages": failed_pages or [],
           "merged_prev_pool": final_n > new_n}
    print(f"POOL_ALERT {rec}", flush=True)
    if alerts_path:
        try:
            with open(alerts_path, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            pass
    return rec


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
    """Fresh scan; persisted snapshot, then state, as fallbacks.

    Incomplete scan (a Gamma page failed after retries) merges the
    previous pool instead of replacing it with the truncated scan;
    a >20% shrink alerts even when the scan claims completeness."""
    try:
        prev = json.load(open(TOKENS_PATH))["tokens"]
    except Exception:
        prev = {}
    try:
        from copy_trader import Http
        stats: dict = {}
        toks = tokens_from_markets(
            scan_shadow_markets(Http(), stats=stats))
        if toks:
            scanned_n = len(toks)
            if not stats.get("complete", True) and prev:
                toks = merge_prev_pool(toks, prev, time.time())
            pool_shrink_check(len(prev), scanned_n, len(toks),
                              stats.get("complete", True),
                              stats.get("failed_pages"))
            stamp_first_seen(toks, prev, time.time())
            with open(TOKENS_PATH, "w") as f:
                json.dump({"ts": time.time(), "tokens": toks}, f)
            return toks
        print("scan returned no tokens, using fallback", flush=True)
    except Exception as exc:
        print(f"scan failed ({exc}), using fallback", flush=True)
    if prev:
        return prev
    return tokens_from_state()


ROTATE_BYTES = 20 * 1024 * 1024  # keep repo pushes under GitHub limits


def _rotate_out() -> None:
    try:
        if os.path.getsize(OUT) < ROTATE_BYTES:
            return
    except OSError:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    archive = OUT.replace(".jsonl", f"-{stamp}.jsonl")
    try:
        os.rename(OUT, archive)
    except OSError:
        return
    # gzip in background; archive stays in repo, just compressed
    subprocess.Popen(["gzip", "-f", archive],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def log_signal(rec: dict) -> None:
    _rotate_out()
    with open(OUT, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print("SIGNAL", rec, flush=True)


async def heartbeat(ws):
    # CLOB market channel keepalive is a text PING every 10s.
    while True:
        await asyncio.sleep(10)
        await ws.send("PING")


SHARD_SIZE = 3000  # one WS conn died ~16k snapshots (2026-12-20)



def _census_book(registry, toks, comp, raw_token, bids, asks):
    """Baseline seed census from a book snapshot (either leg)."""
    if raw_token in toks:
        registry.seed_book(raw_token, bids, toks[raw_token])
    elif raw_token in comp:
        pooled = comp[raw_token]
        meta = toks[pooled]
        # Complement BUY band = real bid on other outcome, read-only.
        registry.seed_book(raw_token, bids, meta, is_complement=True,
                           outcome=meta.get("complement_outcome"),
                           outcome_index=meta.get(
                               "complement_outcome_index"))
        # Complement SELL 0.97-0.99 == pooled BUY 0.01-0.03: same
        # level, update canonical entry, count observation only.
        for row in asks or []:
            try:
                price, size = float(row["price"]), float(row["size"])
            except (KeyError, TypeError, ValueError):
                continue
            mirrored = round(1.0 - price, 4)
            if registry.in_band(mirrored) and size > 0:
                registry.complement_equivalent_obs += 1
                registry.apply_level(pooled, mirrored, size, meta,
                                     baseline=True)


def _census_change(registry, toks, comp, raw_token, side, price, size,
                   seeded=None):
    if raw_token in toks:
        if side == "BUY":
            # Unseeded first sighting may be stock: baseline, not new.
            registry.apply_level(raw_token, price, size,
                                 toks[raw_token],
                                 baseline=seeded is not None
                                 and raw_token not in seeded)
    elif raw_token in comp:
        pooled = comp[raw_token]
        meta = toks[pooled]
        if side == "BUY" and registry.in_band(price):
            registry.complement_band_obs += 1
            registry.apply_level(
                raw_token, price, size, meta, is_complement=True,
                baseline=seeded is not None and pooled not in seeded,
                outcome=meta.get("complement_outcome"),
                outcome_index=meta.get("complement_outcome_index"))
        elif side == "SELL":
            mirrored = round(1.0 - price, 4)
            if registry.in_band(mirrored):
                registry.complement_equivalent_obs += 1
                registry.apply_level(
                    pooled, mirrored, size, meta,
                    baseline=seeded is not None and pooled not in seeded)


def _census_trade(registry, toks, comp, ev):
    raw_token = ev.get("asset_id")
    try:
        price = float(ev.get("price") or 0)
        size = float(ev.get("size") or 0)
    except (TypeError, ValueError):
        return
    side = ev.get("side")
    if raw_token in toks:
        registry.on_trade(raw_token, price, side, size)
    elif raw_token in comp:
        if side == "SELL":
            registry.on_trade(raw_token, price, side, size)
        elif side == "BUY":
            # Taker BUY complement @0.98 eats pooled BUY @0.02.
            registry.on_trade(comp[raw_token], round(1.0 - price, 4),
                              "SELL", size)


async def _census_loop(registry: Bid002Registry, pool_size: int):
    """Periodic census aggregate + active-entry snapshot. Census
    only: writes stats, triggers nothing."""
    await asyncio.sleep(90)  # let shards seed baselines first
    while True:
        try:
            rec = registry.aggregate(pool_size=pool_size,
                                     fills=load_wallet_buy_fills())
            with open(CENSUS_PATH, "a") as f:
                f.write(json.dumps(rec) + "\n")
            # Core 0.02 entries only, compact: full band snapshot
            # was 33MB at first census (51k band entries) and would
            # churn git auto-sync every 5 minutes.
            core = [e for e in registry.active(canonical_only=False)
                    if e["price"] == WATCH_PRICE]
            snap = {"ts": rec["ts"], "aggregate": rec,
                    "active_core_entries": core}
            with open(REGISTRY_SNAPSHOT_PATH, "w") as f:
                json.dump(snap, f)
            print("CENSUS", {k: rec[k] for k in (
                "markets_with_bid_002_active",
                "tokens_with_bid_002_active", "share_of_pool",
                "band_by_price", "complement_core_002_active",
                "ended_by_status",
                "target_fill_in_registry_ratio")}, flush=True)
        except Exception as exc:
            print("census failed", exc, flush=True)
        await asyncio.sleep(CENSUS_INTERVAL_S)


async def run_session(toks: dict, proxy) -> None:
    items = list(toks.items())
    shards = [dict(items[i:i + SHARD_SIZE])
              for i in range(0, len(items), SHARD_SIZE)]
    print(f"monitoring {len(toks)} tokens in {len(shards)} shards",
          flush=True)
    registry = Bid002Registry()  # global across shards, census only
    await asyncio.gather(
        _census_loop(registry, len(toks)),
        *(_run_shard(shard, proxy, delay=idx * 2.0, registry=registry)
          for idx, shard in enumerate(shards)))


async def _run_shard(toks: dict, proxy, delay: float = 0.0,
                     registry: Bid002Registry | None = None) -> None:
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
                        if registry is not None:
                            _census_book(registry, toks, comp, _tok,
                                         _bids, _asks)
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
                                          (toks.get(_tok) or {}).get("kind"),
                                          toks.get(_tok))
                        if len(tracker.seeded) % 100 == 0:
                            print(f"baseline seeded "
                                  f"{len(tracker.seeded)}/{len(toks)}",
                                  flush=True)
                    elif etype == "last_trade_price":
                        if registry is not None:
                            _census_trade(registry, toks, comp, ev)
                    elif etype == "price_change":
                        for ch in ev.get("price_changes") or []:
                            token = ch.get("asset_id")
                            try:
                                price = float(ch.get("price") or 0)
                                size = float(ch.get("size") or 0)
                            except (TypeError, ValueError):
                                continue
                            side = ch.get("side")
                            if registry is not None:
                                _census_change(registry, toks, comp,
                                               token, side, price, size,
                                               seeded=tracker.seeded)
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
                                               meta.get("kind"), meta):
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
                                                  meta.get("kind"), meta)
                            is_exit = exit_band(side, price,
                                                meta.get("kind"), meta)
                            if delta is None or abs(delta) < MIN_DELTA \
                                    or not (is_watch or is_maker):
                                continue
                            if not should_log_band(
                                    meta.get("template"), side, price):
                                stats["probe_specific_002_suppressed"] = \
                                    stats.get(
                                        "probe_specific_002_suppressed",
                                        0) + 1
                                continue
                            # Baseline never signals: token must have
                            # a seeded book snapshot first.
                            if token not in tracker.seeded:
                                stats["unseeded_dropped"] += 1
                                continue
                            # Maker-band (0.94-0.97 exact-score BUY)
                            # increments are watch too: his ~1400-share
                            # 0.95 bid must not fall into the 1/10
                            # crc sample (it did before 2026-12-20 --
                            # is_maker was never passed here).
                            if not should_log_delta(
                                    token, delta, size - delta, size,
                                    is_watch or is_maker or is_exit):
                                stats["sampled_out"] += 1
                                continue
                            _prio = bool(delta > 0 and (
                                (is_watch and fingerprint_match(delta))
                                or (is_maker and not is_exit
                                    and delta >= 80)))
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
                                         else "exit_090_099" if is_exit
                                         else "exact_score_maker"),
                                "exit_band": ([0.94, 0.99] if is_exact_margin(
                                    meta.get("kind"), meta)
                                    else [0.90, 0.99]) if is_exit else None,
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
