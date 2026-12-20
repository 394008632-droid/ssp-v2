"""Three-layer shadow simulation of the 0.02/0.98 lottery strategy.

Layer 1: market WS price_change listener (0.02 BUY / exit SELL
0.90-0.99 signals, exact_margin 0.94-0.99; 1288 sample exited
0.97, outside the old 0.98-0.99 band).
Layer 2: simulated queue fills - buy fills only when a taker SELL trade
<=0.02 eats the level; the FIXED 0.98 shadow sell fills only when a
taker BUY >=0.98 eats its queue. Actual exit prints 0.90-0.97 are
recorded as distribution observations, never booked as 0.98 fills.
Unfilled within window = timeout position, never assumed sold.
Layer 3: sim_trades.jsonl records + stats.
Read-only, no orders.

Audit boundary (user 2026-12-20): a simulated buy fill is only
PENDING_AUDIT until the Data API confirms a target wallet actually
bought that token in the window (wallet_fills.jsonl, source=
data_api). Sell-side monitoring never pauses during audit: a 0.98
exit that fills first is recorded as provisional_exit and merged
into the books only on confirmation. Cash/realized move only for
CONFIRMED_SHADOW_POSITION; unconfirmed within AUDIT_TIMEOUT_S is a
FALSE_POSITIVE, counted separately, never booked as profit. The sim
is systematically optimistic until this reconciliation says
otherwise.
"""
import asyncio
import json
import random
import os
import time

import websockets

BASE = os.path.dirname(__file__)
OUT = os.path.join(BASE, "lottery", "sim_trades.jsonl")
WALLET_FILLS = os.path.join(BASE, "lottery", "wallet_fills.jsonl")
PROXY = os.environ.get("https_proxy") or os.environ.get("ALL_PROXY")
SIGNAL_MIN_SIZE = 80          # layer-1 threshold
FINGERPRINT = {100, 105, 107, 250, 300, 350, 1302}
SELL_WINDOW = 3600            # 1h max hold in sim
AUDIT_TIMEOUT_S = 900         # Data API confirmation window (15m)
AUDIT_MATCH_EARLY_S = 300     # his fill may predate our signal sighting
START_CASH = 98.0             # real account constraint
KILL_DRAWDOWN = 0.20          # stop new signals at -20% equity
SUBSCRIBE_BATCH = 100
SHARD_SIZE = 3000  # one WS conn died ~16k snapshots (2026-12-20)
SUBSCRIBE_GAP_S = 0.2
SHADOW_SHARES = 100.0     # fixed shadow size (user 2026-12-20)
# Cash caliber: START_CASH $98, each shadow buy 100x0.02=$2, so at
# most 49 concurrent. WHAT 49 COUNTS (clarified 2026-12-20): the
# COMBINED count of (a) pending = shadow ORDER SLOTS (0.02 signals
# queueing for a taker sell, no cash reserved yet) plus (b)
# positions = PENDING_AUDIT (cash reserved, unbooked) + CONFIRMED
# (cash deducted). It is neither positions-only nor slots-only; a
# pending signal that never fills still occupies a slot until it
# disappears/times out. Excess signals are cash_cap_rejected with
# both counts logged, never silently queued into fake exposure.
MAX_CONCURRENT = int(START_CASH // (SHADOW_SHARES * 0.02))

PENDING_AUDIT = "PENDING_AUDIT"
CONFIRMED = "CONFIRMED_SHADOW_POSITION"
FALSE_POSITIVE = "FALSE_POSITIVE"


def bucket_of(meta):
    """Sub-bucket for exit/timeout stats (user 2026-12-20): never pool
    ou_touchdown_under with NFL 2H Spread / Exact Score rhythms.
    Both touchdown templates count: "Passing Touchdowns O/U 0.5" and
    team "Titans Total Touchdowns: O/U 2.5" (colon -- match words)."""
    title = ((meta or {}).get("title") or "").lower()
    if "exact margin" in title or (meta or {}).get(
            "sports_market_type") == "exact_margin":
        return "exact_margin_tie" if "tie" in title else "exact_margin_002"
    if "passing touchdowns" in title or "total touchdowns" in title:
        return "ou_touchdown_under"
    # Specific scoreline / Any Other probe buckets stay separate
    # from each other and from exact_margin (ws_monitor.bucket_of).
    if "exact score" in title and "any other" not in title:
        return "exact_score_specific"
    if "exact score" in title and "any other" in title:
        return "exact_score_any_other"
    return (meta or {}).get("kind") or "unknown"


EXIT_BAND = (0.90, 0.99)
EXACT_MARGIN_EXIT_BAND = (0.94, 0.99)
FIXED_EXIT_PRICE = 0.98


def exit_band(price, meta=None) -> bool:
    meta = meta or {}
    exact = (meta.get("sports_market_type") == "exact_margin"
             or "exact margin" in (meta.get("title") or "").lower())
    lo, hi = EXACT_MARGIN_EXIT_BAND if exact else EXIT_BAND
    return lo - 1e-9 <= price <= hi + 1e-9


_LOG_FH = None


def log(rec):
    global _LOG_FH
    if _LOG_FH is None:
        _LOG_FH = open(OUT, "a")
    _LOG_FH.write(json.dumps(rec) + "\n")
    _LOG_FH.flush()
    print(rec, flush=True)


class Sim:
    def __init__(self, meta=None, log_fn=None):
        self.pending = {}
        self.positions = {}
        self.cash = START_CASH
        self.realized = 0.0
        self.killed = False
        self.meta = meta or {}
        self.seeded = set()   # tokens whose book snapshot we have seen
        self.epochs = {}
        self.sell_levels = {}  # token -> aggregate 0.98 SELL size (baseline-seeded)
        # token -> {price: SELL size in exit band}. Per-token dict is
        # load-bearing: the old flat (token, price) dict was scanned
        # in full on EVERY book snapshot (~175k keys x 35k books =
        # ~18ms/book, ~54s CPU per 3000-token shard reseed), which
        # saturated the event loop, delayed pong handling past the
        # 20s keepalive timeout and caused a reconnect/reseed flood
        # (169 reconnects/30min, ~95% of one core, 2026-12-20).
        self.exit_levels = {}
        # Precomputed exact-margin tokens: exit_band() lowercasing
        # the title on every SELL price_change is wasted work.
        self._exact_tokens = {
            tok for tok, m in self.meta.items()
            if m.get("sports_market_type") == "exact_margin"
            or "exact margin" in (m.get("title") or "").lower()}
        # Signal-completeness counters (printed every 5 min).
        self.stats = {"msgs": 0, "books": 0, "price_changes": 0,
                      "trades": 0, "reconnects": 0,
                      "voided_pending_reconnect": 0}
        # Fixed-0.98 vs actual-exit distribution (user 2026-12-20):
        # never assume 0.98 fills because he exited at 0.97.
        self.exit_stats = {"fixed_098_fills": 0, "fixed_098_timeouts": 0,
                           "actual_exit_price_counts": {},
                           "below_098_exit_observed": 0}
        self.buy_levels = {}   # token -> aggregate 0.02 BUY size (baseline-seeded)
        self.false_positives = 0
        self.suppressed_unseeded = 0
        self.audit_consumed = set()  # wallet-fill keys already matched
        # Complement translation by mirrored price band, not static
        # YES/NO (user 2026-12-20): complement SELL @0.98 is the
        # pooled BUY @0.02 level, complement BUY @0.98 trade is a
        # taker SELL @0.02 eating our bid, etc. Only complements of
        # pooled tokens whose complement is not itself pooled.
        self.comp_map = {m["complement_token"]: tok
                         for tok, m in self.meta.items()
                         if m.get("complement_token")
                         and m["complement_token"] not in self.meta}
        self.complement_mirror_used = 0
        self.audit_buffer = []   # recent data_api buys, re-matched each
        # reconcile: his confirmation may arrive before our sim fill
        self._log = log_fn or log

    def _canonical(self, token, side, price):
        """(token, side, price) in pooled terms, or None if unknown.
        Complement events are mirrored (opposite side, 1-price);
        the caller's target-band check then decides keep/skip."""
        if token in self.comp_map:
            self.complement_mirror_used += 1
            return (self.comp_map[token],
                    "SELL" if side == "BUY" else "BUY",
                    round(1.0 - price, 10))
        if self.meta and token not in self.meta:
            return None
        return token, side, price

    def _exit_band_price(self, token, price):
        lo = 0.94 if token in self._exact_tokens else 0.90
        return lo - 1e-9 <= price <= 0.99 + 1e-9

    def on_book(self, token, asks=None, bids=None):
        if token in self.comp_map:
            target = self.comp_map[token]
            if target in self.seeded:
                return  # direct book already seeded; mirror is dup
            def _mir(rows):
                out = []
                for r in rows or []:
                    try:
                        out.append({"price": str(round(
                            1 - float(r["price"]), 10)),
                            "size": r["size"]})
                    except (KeyError, TypeError, ValueError):
                        continue
                return out
            self.complement_mirror_used += 1
            return self.on_book(target, asks=_mir(bids),
                                bids=_mir(asks))
        if self.meta and token not in self.meta:
            return  # unknown token: no state pollution
        self.seeded.add(token)
        # Baseline-seed the 0.98 SELL / 0.02 BUY levels: pre-existing
        # size is queue ahead (sell) or a resting order that predates
        # us (buy) -- never a fresh signal (user 2026-12-20).
        # Absent level in the snapshot is a 0 baseline, so the first
        # increment afterwards counts as exit/entry first-seen.
        self.sell_levels[token] = 0.0
        self.buy_levels[token] = 0.0
        levels = {}
        self.exit_levels[token] = levels
        for row in asks or []:
            try:
                price, size = float(row["price"]), float(row["size"])
                if price == 0.98:
                    self.sell_levels[token] = size
                if self._exit_band_price(token, price):
                    # Baseline stock: seeded silently, an increment
                    # afterwards is exit first-seen; stock itself is
                    # baseline_existing_exit, not a fresh sell order.
                    levels[round(price, 4)] = size
            except (KeyError, TypeError, ValueError):
                continue
        for row in bids or []:
            try:
                if float(row["price"]) == 0.02:
                    self.buy_levels[token] = float(row["size"])
            except (KeyError, TypeError, ValueError):
                continue

    def reset_token_baseline(self, token, reason):
        """Reconnect/epoch/seq-gap: first book snapshot afterwards is
        a forced baseline. Clear seeded + level baselines and void
        the pending signal (its queue state came from the old book);
        positions keep being monitored, but stock 0.02/0.98 levels
        re-seed silently instead of firing (user 2026-12-20)."""
        self.seeded.discard(token)
        self.sell_levels.pop(token, None)
        self.buy_levels.pop(token, None)
        self.exit_levels.pop(token, None)
        voided = self.pending.pop(token, None)
        self._log({"event": "baseline_reset", "token": token,
                   "reason": reason, "voided_pending": bool(voided),
                   "ts": time.time()})
        return bool(voided)

    def reset_all_baselines(self, reason):
        voided = len(self.pending)
        self.pending.clear()
        self.seeded.clear()
        self.sell_levels.clear()
        self.buy_levels.clear()
        self.exit_levels.clear()
        self._log({"event": "baseline_reset_all", "reason": reason,
                   "voided_pending": voided, "ts": time.time()})

    def reset_shard_baselines(self, tokens, reason):
        """Shard disconnect: queue state for its tokens is stale and
        events during the gap are unobservable, so seeded/pending
        must not carry over as coverage_complete. Bulk version of
        reset_token_baseline with ONE log record (3000 per-token
        records would flood the log on every reconnect). Positions
        keep being monitored; only pending slots are voided."""
        voided = 0
        for token in tokens:
            self.seeded.discard(token)
            self.sell_levels.pop(token, None)
            self.buy_levels.pop(token, None)
            self.exit_levels.pop(token, None)
            if self.pending.pop(token, None) is not None:
                voided += 1
        self.stats["voided_pending_reconnect"] += voided
        self._log({"event": "baseline_reset_shard", "reason": reason,
                   "tokens": len(tokens), "voided_pending": voided,
                   "seeded_remaining": len(self.seeded),
                   "ts": time.time()})
        return voided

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
        voided = self.reset_token_baseline(token, "epoch_change")
        self._log({"event": "resync_epoch", "token": token,
                   "old_epoch": prev, "new_epoch": epoch,
                   "voided_pending": voided, "ts": time.time()})
        return True

    def on_seq_gap(self, token):
        self.reset_token_baseline(token, "seq_gap")

    def on_price_change(self, token, ch):
        price = float(ch.get("price") or 0)
        size = float(ch.get("size") or 0)
        canon = self._canonical(token, ch.get("side"), price)
        if canon is None:
            return  # unknown token, no meta
        token, side, price = canon
        # Price-band skip: only 0.02 BUY / exit-band SELL (0.90-0.99,
        # exact_margin 0.94-0.99, pooled terms) keep state.
        meta = self.meta.get(token, {})
        if side == "SELL" and self._exit_band_price(token, price):
            key = round(price, 4)
            levels = self.exit_levels.setdefault(token, {})
            # Seeded snapshot absent level = 0 baseline (first
            # increment counts); unseeded first sighting = stock.
            prev = levels.get(key, 0.0 if token in self.seeded else None)
            levels[key] = size
            if price == 0.98:
                self.sell_levels[token] = size
            # Background exit baseline: log only big increments on
            # tokens we hold/pend, else count (28k pool flood).
            if size >= 50 and prev is not None and size - prev >= 50 \
                    and (token in self.positions
                         or token in self.pending):
                self._log({"event": "sell_level_exit", "token": token,
                           "price": price,
                           "size": size, "prev_size": prev,
                           "delta_size": round(size - prev, 2),
                           "slug": meta.get("slug"),
                           "pool": meta.get("pool"),
                           "bucket": bucket_of(meta),
                           "ts": time.time()})
            pos = self.positions.get(token)
            if pos is not None and prev is not None and size > prev:
                seen = pos.setdefault("exit_levels_seen", {})
                seen[str(price)] = seen.get(str(price), 0.0) + (size - prev)
                if pos.get("exit_first_seen_ts") is None:
                    # First exit-band SELL increment after our buy
                    # fill (any price 0.90-0.99): exit_lead_time is
                    # measured from here. Baseline stock never counts.
                    pos["exit_first_seen_ts"] = time.time()
                    pos["exit_first_seen_price"] = price
                    self._log({"event": "exit_first_seen", "token": token,
                               "price": price,
                               "slug": meta.get("slug"),
                               "pool": meta.get("pool"),
                               "bucket": bucket_of(meta),
                               "position_state": pos.get("state"),
                               "size": size,
                               "delta_size": round(size - prev, 2),
                               "ts": pos["exit_first_seen_ts"]})
        if price == 0.02 and side == "BUY":
            prev_buy = self.buy_levels.get(token)
            self.buy_levels[token] = size
            if size == 0 and token in self.pending:
                sig = self.pending.pop(token)
                eaten = sig.get("ahead", sig["size"]) <= 0
                self._log({"event": "signal_disappeared", "token": token,
                           "slug": sig.get("slug"),
                           "bucket": sig.get("bucket"),
                           "reason": "被吃穿" if eaten else "撤单归零",
                           "ts": time.time()})
            elif size >= SIGNAL_MIN_SIZE and token not in self.pending \
                    and token not in self.positions \
                    and (prev_buy is None or size > prev_buy):
                if token not in self.seeded or prev_buy == size:
                    # No baseline snapshot yet, or the resting level
                    # is merely being re-reported unchanged: stock
                    # 0.02 size never fires a signal (2026-12-20).
                    self.suppressed_unseeded += 1
                    return
                if len(self.pending) + len(self.positions) \
                        >= MAX_CONCURRENT:
                    self.cash_cap_rejected = getattr(
                        self, "cash_cap_rejected", 0) + 1
                    if self.cash_cap_rejected == 1 or \
                            self.cash_cap_rejected % 100 == 0:
                        self._log({
                            "event": "cash_cap_rejected",
                            "cap": MAX_CONCURRENT,
                            "cap_kind": "pending_slots_plus_positions",
                            "pending_slots": len(self.pending),
                            "positions": len(self.positions),
                            "rejected_total": self.cash_cap_rejected,
                            "slug": self.meta.get(token, {}).get("slug"),
                            "ts": time.time()})
                    return
                meta = self.meta.get(token, {})
                now = time.time()
                self.pending[token] = {
                    "signal_ts": now, "first_seen_ts": now, "size": size,
                    "slug": meta.get("slug"), "bucket": bucket_of(meta),
                    "pool": meta.get("pool"),
                    "coverage_complete": token in self.seeded,
                    "baseline_seeded": token in self.seeded,
                    "fingerprint": round(size) in FINGERPRINT}
                liq = meta.get("liquidity")
                self._log({"event": "signal", "token": token, "size": size,
                           "fingerprint": round(size) in FINGERPRINT,
                           "coverage_complete": token in self.seeded,
                           "baseline_seeded": token in self.seeded,
                           "first_seen_ts": now,
                           "liquidity": liq,
                           "liquidity_tier": ("unknown" if liq is None else
                                              "low" if liq <= 50 else "high"),
                           "slug": meta.get("slug"),
                           "outcome": meta.get("outcome"),
                           "pool": meta.get("pool"),
                           "bucket": bucket_of(meta),
                           "kind": meta.get("kind"),
                           "ts": now})

    def _reserved_cash(self):
        """Cost of PENDING_AUDIT buys: not booked, but reserved so
        the cash constraint still bounds total exposure."""
        return sum(pos["shares"] * 0.02 for pos in self.positions.values()
                   if pos.get("state") == PENDING_AUDIT)

    def on_trade(self, token, price, side, size, now=None):
        now = time.time() if now is None else now
        canon = self._canonical(token, side, price)
        if canon is None:
            return
        token, side, price = canon
        if side == "SELL" and price <= 0.02 and token in self.pending:
            sig = self.pending[token]
            sig["ahead"] = sig.get("ahead", sig["size"]) - size
            if sig["ahead"] > 0:
                return  # queue ahead not eaten yet
            self.pending.pop(token)
            fill = min(-sig["ahead"], sig["size"], SHADOW_SHARES)
            if fill <= 0:
                self._log({"event": "signal_unfilled", "token": token,
                           "reason": "排队未轮到", "ts": now})
                return
            cost = fill * 0.02
            if self.killed or cost > self.cash - self._reserved_cash():
                self._log({"event": "signal_rejected", "token": token,
                           "reason": "kill开关" if self.killed else "现金不足",
                           "ts": now})
                return
            # PENDING_AUDIT: no cash/realized booking until the Data
            # API confirms a target wallet bought this token. Sell
            # monitoring starts immediately regardless.
            # Our 0.98 sell joins BEHIND the existing 0.98 SELL
            # aggregate; a taker BUY must eat that queue first.
            # Assuming instant fill at his rhythm overstates exits
            # (user 2026-12-20 queue-risk point).
            sell_ahead = self.sell_levels.get(token, 0.0)
            self.positions[token] = {
                "state": PENDING_AUDIT,
                "signal_ts": sig["signal_ts"],
                "first_seen_ts": sig.get("first_seen_ts", sig["signal_ts"]),
                "buy_ts": now,
                "shares": fill, "fingerprint": sig["fingerprint"],
                "slug": sig.get("slug"), "bucket": sig.get("bucket"),
                "pool": sig.get("pool"),
                "coverage_complete": sig.get("coverage_complete"),
                "baseline_seeded": sig.get("baseline_seeded"),
                "sell_ahead": sell_ahead, "exit_first_seen_ts": None,
                "exit_first_seen_price": None, "exit_levels_seen": {},
                "actual_exit_prices_seen": {},
                "provisional_exit": None}
            self._log({"event": "sim_buy_fill", "token": token,
                       "state": PENDING_AUDIT,
                       "slug": sig.get("slug"), "bucket": sig.get("bucket"),
                       "pool": sig.get("pool"),
                       "shares": fill, "shadow_shares_fixed":
                       SHADOW_SHARES, "cash_caliber": START_CASH,
                       "sell_ahead_098": sell_ahead,
                       "wait_s": round(now - sig["signal_ts"], 1),
                       "ts": now})
        elif side == "BUY" and 0.90 <= price < 0.98 \
                and token in self.positions:
            # Actual exit distribution: he may leave at 0.97/0.96/
            # 0.95 while our fixed 0.98 sell still rests. Record it,
            # book nothing -- fixed-0.98 fill rate stays honest.
            pos = self.positions[token]
            counts = pos.setdefault("actual_exit_prices_seen", {})
            counts[str(price)] = counts.get(str(price), 0.0) + size
            self.exit_stats["below_098_exit_observed"] += 1
            ac = self.exit_stats["actual_exit_price_counts"]
            ac[str(price)] = ac.get(str(price), 0) + 1
            self._log({"event": "exit_below_098_observed",
                       "token": token, "price": price, "size": size,
                       "slug": pos.get("slug"),
                       "bucket": pos.get("bucket"),
                       "pool": pos.get("pool"),
                       "fixed_exit_price": FIXED_EXIT_PRICE,
                       "exit_first_seen_price":
                           pos.get("exit_first_seen_price"),
                       "exit_levels_seen": pos.get("exit_levels_seen"),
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
            sold = min(size, pos["shares"])
            if pos.get("state") == PENDING_AUDIT:
                # Exit filled before audit confirmation: record it,
                # book nothing. Merged on confirm, discarded if the
                # buy turns out a false positive.
                prev = pos.get("provisional_exit") or {"shares": 0.0}
                first_seen = pos.get("exit_first_seen_ts")
                pos["provisional_exit"] = {
                    "shares": prev["shares"] + sold, "ts": now,
                    "hold_s": round(now - pos["buy_ts"], 1),
                    "exit_first_seen_ts": first_seen,
                    "exit_lead_time_s": (None if first_seen is None
                                         else round(now - first_seen, 1)),
                    "instant_fill_unobservable": first_seen is None}
                self._log({"event": "provisional_exit", "token": token,
                           "state": PENDING_AUDIT,
                           "slug": pos.get("slug"),
                           "bucket": pos.get("bucket"),
                           "pool": pos.get("pool"),
                           "shares": sold,
                           "provisional_shares_total":
                               pos["provisional_exit"]["shares"],
                           "instant_fill_unobservable":
                               first_seen is None,
                           "ts": now})
                return
            self._book_sell(token, pos, sold, now)

    def _book_sell(self, token, pos, sold, now, provisional_merged=False):
        """Book a confirmed exit: cash/realized move only here."""
        hold = now - pos["buy_ts"]
        self.exit_stats["fixed_098_fills"] += 1
        ac = self.exit_stats["actual_exit_price_counts"]
        ac["0.98"] = ac.get("0.98", 0) + 1
        self.cash += sold * 0.98
        self.realized += sold * 0.96
        first_seen = pos.get("exit_first_seen_ts")
        remaining = pos["shares"] - sold
        if remaining > 0:
            pos["shares"] = remaining
        else:
            self.positions.pop(token, None)
        self._log({"event": "sim_sell_fill", "token": token,
                   "state": CONFIRMED,
                   "slug": pos.get("slug"), "bucket": pos.get("bucket"),
                   "pool": pos.get("pool"),
                   "shares": sold, "remaining_shares": max(remaining, 0),
                   "hold_s": round(hold, 1),
                   "within_10m": hold <= 600, "within_30m": hold <= 1800,
                   "exit_first_seen_ts": first_seen,
                   "exit_lead_time_s": (None if first_seen is None
                                        else round(now - first_seen, 1)),
                   "exit_signal_missed": first_seen is None,
                   # No exit_first_seen: the 0.98 level filled before
                   # we ever saw it rest -- unobservable, distinct
                   # from a missed subscription (user 2026-12-20).
                   "instant_fill_unobservable": first_seen is None,
                   "provisional_merged": provisional_merged,
                   "fixed_exit_price": FIXED_EXIT_PRICE,
                   "exit_first_seen_price":
                       pos.get("exit_first_seen_price"),
                   "exit_levels_seen": pos.get("exit_levels_seen"),
                   "actual_exit_prices_seen":
                       pos.get("actual_exit_prices_seen"),
                   "exit_stats": dict(self.exit_stats),
                   "pnl": round(sold * 0.96, 2), "ts": now})

    def reconcile_wallet_fills(self, fills, now=None):
        """Confirm PENDING_AUDIT positions against Data API fills.

        Match: source=data_api BUY on the same token, price ~0.02,
        trade_ts within [first_seen - AUDIT_MATCH_EARLY_S,
        buy_ts + AUDIT_TIMEOUT_S]. Each fill confirms at most one
        position. Returns the number confirmed."""
        now = time.time() if now is None else now
        for fill in fills:
            if fill.get("source") == "data_api" \
                    and fill.get("side") == "BUY":
                self.audit_buffer.append(fill)
        self.audit_buffer = [
            f for f in self.audit_buffer
            if (f.get("trade_ts") or 0) > now - AUDIT_TIMEOUT_S - 600]
        confirmed = 0
        for fill in list(self.audit_buffer):
            token = fill.get("token")
            pos = self.positions.get(token)
            if pos is None or pos.get("state") != PENDING_AUDIT:
                continue
            key = (fill.get("tx_hash") or
                   f"{token}|{fill.get('trade_ts')}|{fill.get('size')}")
            if key in self.audit_consumed:
                continue
            try:
                price = float(fill.get("price"))
                trade_ts = float(fill.get("trade_ts"))
            except (TypeError, ValueError):
                continue
            if price > 0.021:
                continue
            if not (pos["first_seen_ts"] - AUDIT_MATCH_EARLY_S
                    <= trade_ts <= pos["buy_ts"] + AUDIT_TIMEOUT_S):
                continue
            self.audit_consumed.add(key)
            pos["state"] = CONFIRMED
            self.cash -= pos["shares"] * 0.02
            confirmed += 1
            self._log({"event": "sim_audit_confirmed", "token": token,
                       "state": CONFIRMED,
                       "slug": pos.get("slug"),
                       "bucket": pos.get("bucket"),
                       "pool": pos.get("pool"),
                       "wallet": fill.get("wallet"),
                       "shares": pos["shares"],
                       "coverage_complete": pos.get("coverage_complete"),
                       "first_seen_ts": pos["first_seen_ts"],
                       "trade_ts": trade_ts,
                       # How long his resting order was visible to us
                       # before his fill (user 2026-12-20).
                       "entry_lead_time_s": round(
                           trade_ts - pos["first_seen_ts"], 1),
                       "audit_lag_s": fill.get("audit_lag_s"),
                       "ts": now})
            prov = pos.get("provisional_exit")
            if prov:
                pos["provisional_exit"] = None
                self._book_sell(token, pos,
                                min(prov["shares"], pos["shares"]),
                                prov["ts"], provisional_merged=True)
        return confirmed

    def sweep_audit_timeouts(self, now=None):
        """PENDING_AUDIT past the window with no Data API match is a
        FALSE_POSITIVE: counted separately, never booked."""
        now = time.time() if now is None else now
        expired = 0
        for token, pos in list(self.positions.items()):
            if pos.get("state") != PENDING_AUDIT:
                continue
            if now - pos["buy_ts"] > AUDIT_TIMEOUT_S:
                self.positions.pop(token)
                self.false_positives += 1
                expired += 1
                self._log({"event": "sim_false_positive", "token": token,
                           "state": FALSE_POSITIVE,
                           "slug": pos.get("slug"),
                           "bucket": pos.get("bucket"),
                           "pool": pos.get("pool"),
                           "shares": pos["shares"],
                           "coverage_complete":
                               pos.get("coverage_complete"),
                           "had_provisional_exit":
                               bool(pos.get("provisional_exit")),
                           "false_positives_total": self.false_positives,
                           "reason": "data_api未确认目标钱包买入",
                           "ts": now})
        return expired

    def sweep_timeouts(self, now=None):
        now = time.time() if now is None else now
        self.sweep_audit_timeouts(now)
        for token, pos in list(self.positions.items()):
            if pos.get("state") != CONFIRMED:
                continue  # pending-audit handled above; no booking
            if now - pos["buy_ts"] > SELL_WINDOW:
                self.exit_stats["fixed_098_timeouts"] += 1
                self.positions.pop(token)
                self.realized -= pos["shares"] * 0.02
                self._log({"event": "sim_timeout_unsold", "token": token,
                           "state": CONFIRMED,
                           "slug": pos.get("slug"),
                           "bucket": pos.get("bucket"),
                           "pool": pos.get("pool"),
                           "shares": pos["shares"],
                           "sell_ahead_remaining": pos.get("sell_ahead"),
                           "exit_first_seen_ts":
                               pos.get("exit_first_seen_ts"),
                           "timeout_action":
                               "record_only_no_reprice_sim",
                           "fixed_exit_price": FIXED_EXIT_PRICE,
                           "exit_first_seen_price":
                               pos.get("exit_first_seen_price"),
                           "exit_levels_seen": pos.get("exit_levels_seen"),
                           "actual_exit_prices_seen":
                               pos.get("actual_exit_prices_seen"),
                           "exit_stats": dict(self.exit_stats),
                           "reason": "0.98无对手方",
                           "loss": round(pos["shares"] * 0.02, 2),
                           "ts": now})
        equity = self.cash + sum(
            p["shares"] * 0.02 for p in self.positions.values()
            if p.get("state") == CONFIRMED)
        if not self.killed and equity < START_CASH * (1 - KILL_DRAWDOWN):
            self.killed = True
            self._log({"event": "kill_switch", "equity": round(equity, 2),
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



class WalletFillReader:
    """Incremental wallet_fills.jsonl reader for audit reconcile."""

    def __init__(self, path=WALLET_FILLS):
        self.path = path
        self.offset = 0

    def read_new(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.offset:  # truncated/rotated: start over
            self.offset = 0
        if size == self.offset:
            return []
        fills = []
        with open(self.path) as f:
            f.seek(self.offset)
            for line in f:
                try:
                    fills.append(json.loads(line))
                except Exception:
                    continue
            self.offset = f.tell()
        return fills


async def heartbeat(ws):
    # CLOB market channel keepalive is a text PING every 10s (same
    # as ws_monitor). The old protocol ping_interval=20 with no
    # text PING got 1008 "no ping received" closes and 1011
    # keepalive ping timeouts (169 reconnects/30min, 2026-12-20).
    while True:
        await asyncio.sleep(10)
        await ws.send("PING")


async def main():
    meta = load_tokens()
    sim = Sim(meta)
    tokens = list(meta)  # no cap (user 2026-12-20)
    reader = WalletFillReader()
    reader.read_new()  # skip history; audit only new confirmations
    print("shadow sim tokens", len(tokens), flush=True)
    shards = [tokens[i:i + SHARD_SIZE]
              for i in range(0, len(tokens), SHARD_SIZE)]
    print(f"shadow sim shards {len(shards)}", flush=True)
    sim.reset_all_baselines("reconnect")

    async def sweep_loop():
        ticks = 0
        while True:
            await asyncio.sleep(30)
            ticks += 1
            sim.sweep_timeouts()
            sim.reconcile_wallet_fills(reader.read_new())
            if ticks % 10 == 0:  # every 5 min: completeness stats
                print("shadow stats", sim.stats,
                      "seeded", len(sim.seeded), "/", len(tokens),
                      "pending", len(sim.pending),
                      "positions", len(sim.positions),
                      "suppressed_unseeded", sim.suppressed_unseeded,
                      flush=True)

    async def run_shard(shard, delay):
        await asyncio.sleep(delay)
        attempt = 0
        while True:
            hb = None
            try:
                async with websockets.connect(
                        "wss://ws-subscriptions-clob.polymarket.com/ws/market",
                        proxy=PROXY, ping_interval=None) as ws:
                    for i in range(0, len(shard), SUBSCRIBE_BATCH):
                        batch = shard[i:i + SUBSCRIBE_BATCH]
                        if i == 0:
                            await ws.send(json.dumps(
                                {"assets_ids": batch, "type": "market"}))
                        else:
                            await ws.send(json.dumps(
                                {"operation": "subscribe",
                                 "assets_ids": batch}))
                        await asyncio.sleep(SUBSCRIBE_GAP_S)
                    hb = asyncio.create_task(heartbeat(ws))
                    seqs = {}
                    while True:
                        raw = await ws.recv()
                        attempt = 0  # healthy: reset backoff
                        if raw in ("PONG", "PING"):
                            continue
                        sim.stats["msgs"] += 1
                        try:
                            events = json.loads(raw)
                        except Exception:
                            continue
                        if isinstance(events, dict):
                            events = [events]
                        for ev in events:
                            seq = ev.get("seq") or ev.get("epoch_seq")
                            token0 = ev.get("asset_id")
                            if sim.on_epoch(token0, ev.get("epoch")):
                                seqs.pop(token0, None)
                            if seq is not None and token0:
                                last = seqs.get(token0)
                                if last is not None and seq > last + 1:
                                    log({"event": "seq_gap",
                                         "token": token0,
                                         "last": last, "got": seq,
                                         "ts": time.time()})
                                    sim.on_seq_gap(token0)
                                seqs[token0] = max(seq, last or seq)
                            token = token0
                            if ev.get("event_type") == "book":
                                sim.stats["books"] += 1
                                sim.on_book(token, ev.get("asks"),
                                            ev.get("bids"))
                            elif ev.get("event_type") == "price_change":
                                for ch in ev.get("price_changes") or []:
                                    sim.stats["price_changes"] += 1
                                    sim.on_price_change(
                                        ch.get("asset_id") or token, ch)
                            elif ev.get("event_type") == "last_trade_price":
                                sim.stats["trades"] += 1
                                sim.on_trade(token,
                                             float(ev.get("price") or 0),
                                             ev.get("side"),
                                             float(ev.get("size") or 0))
            except Exception as exc:
                sim.stats["reconnects"] += 1
                print("shard reconnect", exc, flush=True)
                # Gap events are unobservable: void stale pending
                # slots and force baseline re-seed on reconnect
                # instead of carrying coverage_complete across.
                sim.reset_shard_baselines(shard, "shard_reconnect")
                attempt += 1
                backoff = min(60.0, 5.0 * 2 ** min(attempt, 4))
                await asyncio.sleep(backoff + random.uniform(0, 2))
            finally:
                if hb is not None:
                    hb.cancel()

    await asyncio.gather(sweep_loop(), *(
        run_shard(shard, idx * 2.0) for idx, shard in enumerate(shards)))


if __name__ == "__main__":
    asyncio.run(main())
