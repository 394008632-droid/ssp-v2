#!/usr/bin/env python3
"""Copy-trade a Polymarket wallet with the SSP funder account.

Target wallet (Ryan, 2026-12-18): 0xe188937db643232f8056e608ebbcb76c6c8ea504
("tmills-149"). Its pattern over 2026-12-02..18: 336 trades, buys stale
orders in near-decided markets (median buy price 0.02, sells ~9 min later at
~0.98; also 0.97 -> 0.99 exact-score round trips). Because the cheap depth
is usually gone once his fill is visible, copying is price-guarded:

- BUY signal: market-buy (FAK limit at the cap) ~10 shares only when the
  best ask is within BUY_SLIPPAGE of his fill price (tighter for high-price
  buys). Shares are raised above 10 only to meet Polymarket's $1 minimum
  order value (Ryan's standing rule), capped at MAX_SHARES.
- SELL signal: market-sell (FAK) our whole copy position in that token only
  when the best bid is within SELL_SLIPPAGE of his fill price; otherwise
  hold for settlement (these markets are near-decided; redemption pays $1).
  Sells for tokens we never copied are ignored.

All traffic (activity polling, order books, order submission) goes through
the HK SOCKS tunnel (socks5://127.0.0.1:1080), same as the live lines.
State/ledger live in copytrade/ and are pushed to the repo by the watchdog.

Run: NO_PROXY=localhost,127.0.0.1 .venv/bin/python copy_trader.py [--once]
"""
from __future__ import annotations

import json
import math
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

# Live copy: Ronaldinfung (user decision 2026-12-23 15:44 CST) and
# bouncyotter3565 (user decision 2026-12-24 17:55 CST, after full-history
# audit: 144 settled 81W-63L +$9,461 ROI +15.6%, profit only in the
# >=$500-cost tier +$9,998, below that net -$575).
# Ronaldinfung 50 shares / bouncyotter3565 5 shares (Ronald raised
# 15->25 on 2026-12-29 after pUSD fund check, then 25->50 on
# 2027-01-01 20:56 CST at user decision "gamble bigger" after being
# shown cash $109.41 and two-straight-loss ~= -$52 math),
# main positions only (his cumulative buys on the token >= $500; small
# hedges are not copied), ask <= his + 0.02, shared exposure cap $80,
# shared daily-loss cap $50 (raised from $50/$25 with the 50-share
# decision so a second same-day Ronald trade is not cap-blocked), stop after 60 placed trial trades per
# wallet; report at 20 placed for a keep/stop decision.
# Former targets 0x45f15151 / 0x71e04ffee stay shadow-only (report
# 2026-12-23 20:00 CST); do not add them back without user decision.
# DolphinBaller subset trial (user decision 2027-01-01 10:35 CST, after
# re-audit: tracked-window main 59 settled flat5 +$39.81 but full-history
# ROI +8.7% with ~-$72.6 equal-share max drawdown, so subset only):
# 5 shares, main positions only (cum >= $500/token), trigger (his fill)
# price 0.35-0.50 only, ask <= his + 0.02, exclude markets settling
# >7 days out, hold to settlement (ignore his sells, matching the audit),
# max 20 placed, own exposure cap $12 inside the shared caps, hard stop
# (trial ends, no new buys) at cumulative realized -$8, single-day
# realized -$6, or 7 straight settled losses. Historical trades are
# re-baselined under a fresh baseline id so only new positions count.
TARGETS = {"Ronaldinfung": "0x5091f69b787e121e036d865cd1c4d55ad61e215c",
           "bouncyotter3565": "0xe46c0743f750c11a6c95e9472ffdbea825232080",
           "DolphinBaller": "0xf60aac5de7b026ab4a06670f7f182b9f05d780f4"}
# per-wallet spec: shares, max his price, min his cumulative buy USDC
TARGET_SPEC = {"Ronaldinfung": {"shares": 50.0, "max_his_price": 0.85,
                                "min_his_usdc": 500.0, "max_trial_trades": 60},
               "bouncyotter3565": {"shares": 5.0, "max_his_price": 0.85,
                                    "min_his_usdc": 500.0,
                                    "max_trial_trades": 60},
               "DolphinBaller": {"shares": 5.0, "min_his_price": 0.35,
                                 "max_his_price": 0.50,
                                 "min_his_usdc": 500.0,
                                 "max_trial_trades": 20,
                                 "max_exposure_usdc": 12.0,
                                 "max_settle_days": 7.0,
                                 "hold_to_settlement": True,
                                 "count_cum_before_price_filter": True,
                                 "stop_cum_loss_usdc": 8.0,
                                 "stop_daily_loss_usdc": 6.0,
                                 "stop_losing_streak": 7,
                                 "baseline_id": "DolphinBaller_subset_20270101"}}
TARGET_WALLET = "0xf60aac5de7b026ab4a06670f7f182b9f05d780f4"
SOCKS_PROXY = "socks5://127.0.0.1:1080"
DATA_API = "https://data-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
GAMMA_API = "https://gamma-api.polymarket.com"

BASE_SHARES = 10.0
MAX_SHARES = 100.0
MIN_ORDER_VALUE = 1.0
POLL_SECONDS = 4.0
BUY_SLIPPAGE = 0.02          # max ask above his buy price
BUY_SLIPPAGE_HIGH = 0.01     # when his buy price >= 0.90
SELL_SLIPPAGE = 0.05         # max bid below his sell price
MAX_SIGNAL_AGE_S = 600       # ignore buy signals older than this (downtime)
MAX_OPEN_EXPOSURE_USDC = 80.0
MAX_DAILY_LOSS_USDC = 50.0
MAX_HIS_PRICE = 0.65  # poor risk/reward above this, do not copy
SETTLE_CHECK_SECONDS = 600
TAKE_PROFIT_BID = 0.95       # user decision 2027-01-02: all three copy
# wallets sell the whole copy position once best bid >= 0.95 (Bucks +10.5/
# +11.5 touched 0.98 then reversed to ~0; holding risks 0.95 to gain 0.05)
TAKE_PROFIT_COOLDOWN_S = 60  # min seconds between TP attempts per token

OUT_DIR = ROOT / "copytrade_dolphin"
STATE_PATH = OUT_DIR / "state.json"
LEDGER_PATH = OUT_DIR / "ledger.jsonl"
HEARTBEAT_PATH = OUT_DIR / "heartbeat"  # touched each successful poll; watchdog liveness
CST = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(msg: str) -> None:
    print(f"{datetime.now(CST):%H:%M:%S} copytrade | {msg}", flush=True)


# -- pure sizing / guard helpers (unit-tested) ------------------------------

def buy_cap(his_price: float) -> float:
    slip = BUY_SLIPPAGE_HIGH if his_price >= 0.90 else BUY_SLIPPAGE
    return min(0.99, round(his_price + slip, 4))


def sell_floor(his_price: float) -> float:
    return max(0.01, round(his_price - SELL_SLIPPAGE, 4))


def copy_shares(ask: float, base: float = BASE_SHARES) -> float:
    if ask <= 0:
        return base
    return min(MAX_SHARES, max(base, float(math.ceil(MIN_ORDER_VALUE / ask))))


def signal_key(row: dict) -> str:
    return "|".join(str(row.get(k)) for k in
                    ("transaction_hash", "token_id", "side", "size", "timestamp"))


# -- state -------------------------------------------------------------------

class StateCorrupt(RuntimeError):
    """state.json exists but is unreadable/invalid: refuse to trade.

    Codex audit 2026-12-29 H4: the old bare-except returned None, so a
    corrupt file was treated as first start and rebuilt with empty
    positions/seen, silently resetting exposure and daily-loss guards.
    Only a MISSING file means first start (baseline)."""


def load_state() -> dict | None:
    if not STATE_PATH.exists():
        return None
    try:
        state = json.loads(STATE_PATH.read_text())
    except Exception as exc:
        raise StateCorrupt(f"{STATE_PATH} unreadable: {exc}") from exc
    if (not isinstance(state, dict)
            or not isinstance(state.get("seen"), list)
            or not isinstance(state.get("positions"), dict)):
        raise StateCorrupt(f"{STATE_PATH} invalid schema")
    return state


def save_state(state: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    state["seen"] = state["seen"][-500:]
    tmp = STATE_PATH.with_suffix(".tmp")
    with tmp.open("w") as f:
        f.write(json.dumps(state, indent=1))
        f.flush()
        import os as _os
        _os.fsync(f.fileno())
    tmp.replace(STATE_PATH)


def reserve_pending(state: dict, row: dict, side: str,
                    shares: float, limit: float) -> None:
    """Persist order intent BEFORE sending (Codex audit 2026-12-29 H3).

    Crash window: place_fak -> ledger/save. If the process dies after
    the venue fills but before save_state, restart would re-copy the
    same signal. The intent (with signal_key already in seen) is
    fsynced to state.json first; on restart an unconfirmed intent is
    never re-sent, it is parked in pending_unconfirmed for manual
    venue reconciliation. Only active when main() enables the journal
    (unit tests calling handle_buy directly must not write real state).
    """
    state["pending_intent"] = {
        "signal_key": signal_key(row), "wallet": row.get("_wallet"),
        "token_id": str(row.get("token_id")), "side": side,
        "shares": shares, "limit": limit, "slug": row.get("slug"),
        "title": row.get("title"), "reserved_at": now_iso(),
    }
    if state.get("_pending_journal"):
        save_state(state)


def clear_pending(state: dict) -> None:
    state.pop("pending_intent", None)


def reconcile_pending_on_start(state: dict) -> dict | None:
    """Park a leftover pending intent; never re-send its signal."""
    pending = state.pop("pending_intent", None)
    if not pending:
        return None
    key = pending.get("signal_key")
    if key and key not in state["seen"]:
        state["seen"].append(key)
    state.setdefault("pending_unconfirmed", []).append(pending)
    return pending


def append_ledger(entry: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with LEDGER_PATH.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def open_exposure(state: dict) -> float:
    return sum(p["shares"] * p["avg_cost"] for p in state["positions"].values())


def wallet_open_exposure(state: dict, wallet: str | None) -> float:
    return sum(p["shares"] * p["avg_cost"]
               for p in state["positions"].values()
               if p.get("wallet") == wallet)


def trial_stats(state: dict, wallet: str | None) -> dict:
    """Per-wallet trial P&L/streak bookkeeping for hard-stop specs.

    Starts empty for a fresh trial (legacy P&L of a wallet copied in an
    earlier era must not count toward the new trial's stop rules).
    """
    return state.setdefault("trial_stats_by_wallet", {}).setdefault(
        wallet, {"realized_pnl": 0.0, "daily_pnl": {}, "settled": 0,
                 "wins": 0, "losses": 0, "losing_streak": 0,
                 "stopped_reason": None})


def record_trial_result(state: dict, wallet: str | None, pnl: float) -> None:
    """Book a settled/sold copy result into the wallet's trial stats and
    latch the hard stop when a stop rule trips."""
    spec = TARGET_SPEC.get(wallet or "", {})
    if not any(k in spec for k in ("stop_cum_loss_usdc",
                                   "stop_daily_loss_usdc",
                                   "stop_losing_streak")):
        return
    stats = trial_stats(state, wallet)
    day = datetime.now(CST).strftime("%Y-%m-%d")
    stats["realized_pnl"] = round(stats["realized_pnl"] + pnl, 4)
    stats["daily_pnl"][day] = round(
        float(stats["daily_pnl"].get(day, 0.0)) + pnl, 4)
    stats["settled"] += 1
    if pnl < 0:
        stats["losses"] += 1
        stats["losing_streak"] += 1
    elif pnl > 0:
        stats["wins"] += 1
        stats["losing_streak"] = 0
    reason = trial_stop_reason(state, wallet)
    if reason and not stats.get("stopped_reason"):
        stats["stopped_reason"] = reason
        stats["stopped_at"] = now_iso()
        log(f"TRIAL HARD STOP {wallet}: {reason} "
            f"(cum ${stats['realized_pnl']:.2f}, "
            f"today ${stats['daily_pnl'][day]:.2f}, "
            f"streak {stats['losing_streak']})")


def trial_stop_reason(state: dict, wallet: str | None) -> str | None:
    spec = TARGET_SPEC.get(wallet or "", {})
    stats = (state.get("trial_stats_by_wallet") or {}).get(wallet)
    if not stats:
        return None
    if stats.get("stopped_reason"):
        return str(stats["stopped_reason"])
    day = datetime.now(CST).strftime("%Y-%m-%d")
    if ("stop_cum_loss_usdc" in spec
            and stats["realized_pnl"] <= -float(spec["stop_cum_loss_usdc"])):
        return "stop_cum_loss"
    if ("stop_daily_loss_usdc" in spec
            and float(stats["daily_pnl"].get(day, 0.0))
            <= -float(spec["stop_daily_loss_usdc"])):
        return "stop_daily_loss"
    if ("stop_losing_streak" in spec
            and stats["losing_streak"] >= int(spec["stop_losing_streak"])):
        return "stop_losing_streak"
    return None


def realized_today(state: dict) -> float:
    """Today's realized P&L counting only current target wallets.

    Legacy positions from withdrawn wallets (DolphinBaller et al.) settled
    on 2026-12-21 for -$5.88 and nearly consumed the $10 daily-loss cap,
    which would have blocked the current wallets' signals all evening.
    The cap guards the live strategy, so old-wallet P&L is excluded
    (user decision 2026-12-21). Falls back to the legacy total only when
    no per-wallet record exists for today at all.
    """
    day = datetime.now(CST).strftime("%Y-%m-%d")
    by_wallet = (state.get("realized_by_day_by_wallet") or {}).get(day)
    if by_wallet is None:
        return float(state.get("realized_by_day", {}).get(day, 0.0))
    return round(sum(float(by_wallet.get(name, 0.0)) for name in TARGETS), 4)


def add_realized(state: dict, pnl: float, wallet: str | None = None) -> None:
    day = datetime.now(CST).strftime("%Y-%m-%d")
    state.setdefault("realized_by_day", {})[day] = round(
        float(state["realized_by_day"].get(day, 0.0)) + pnl, 4)
    by_wallet = state.setdefault("realized_by_day_by_wallet", {}).setdefault(day, {})
    key = wallet or "legacy"
    by_wallet[key] = round(float(by_wallet.get(key, 0.0)) + pnl, 4)


def backfill_realized_by_wallet(state: dict) -> None:
    """Seed per-wallet realized P&L from the ledger (one-time migration).

    Placed entries carry the wallet; settled entries do not, so map
    token -> wallet from placed rows and attribute today's settlements.
    Unattributed settlements count as legacy (excluded from the cap).
    """
    if state.get("realized_by_day_by_wallet"):
        return
    day = datetime.now(CST).strftime("%Y-%m-%d")
    token_wallet: dict[str, str] = {}
    by_wallet: dict[str, float] = {}
    try:
        rows = [json.loads(l) for l in LEDGER_PATH.read_text().splitlines() if l.strip()]
    except Exception:
        rows = []
    for r in rows:
        if r.get("result") == "placed" and r.get("wallet") and r.get("token_id"):
            token_wallet[r["token_id"]] = r["wallet"]
    for r in rows:
        ts = str(r.get("ts") or "")
        try:
            local_day = datetime.fromisoformat(ts).astimezone(CST).strftime("%Y-%m-%d")
        except Exception:
            continue
        if local_day != day or r.get("est_pnl") is None:
            continue
        if r.get("action") == "settled":
            key = token_wallet.get(r.get("token_id"), "legacy")
        elif r.get("action") == "sell_signal" and r.get("result") == "placed":
            key = r.get("wallet") or "legacy"
        else:
            continue
        by_wallet[key] = round(by_wallet.get(key, 0.0) + float(r["est_pnl"]), 4)
    state["realized_by_day_by_wallet"] = {day: by_wallet}
    log(f"realized-by-wallet backfill {day}: {by_wallet} "
        f"(cap counts current targets only: ${realized_today(state):.2f})")


# -- HTTP through the HK tunnel ----------------------------------------------

class Http:
    def __init__(self) -> None:
        import httpx
        self.client = httpx.Client(proxy=SOCKS_PROXY, timeout=15.0)

    def get_json(self, url: str, params: dict | None = None):
        r = self.client.get(url, params=params)
        r.raise_for_status()
        return r.json()


def fetch_activity(http: Http, limit: int = 50, wallet: str = TARGET_WALLET) -> list[dict]:
    payload = http.get_json(f"{DATA_API}/v2/activity",
                            {"user": wallet, "limit": limit, "type": "TRADE"})
    rows = payload.get("data", []) if isinstance(payload, dict) else payload
    return sorted(rows, key=lambda r: r.get("timestamp") or 0)


def fetch_book(http: Http, token_id: str) -> dict:
    return http.get_json(f"{CLOB_API}/book", {"token_id": token_id})


def parse_gamma_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def fetch_market_end(http: Http, slug: str | None) -> datetime | None:
    """Market end/start datetime from Gamma for the settle-horizon guard.

    Open markets need closed=false (slug-only queries return [] for open
    markets, verified 2027-01-01). gameStartTime is preferred, endDate
    (= game start for sports) is the fallback. None = unverified.
    """
    if not slug:
        return None
    try:
        payload = http.get_json(f"{GAMMA_API}/markets",
                                {"slug": slug, "closed": "false"})
    except Exception:
        return None
    market = payload[0] if isinstance(payload, list) and payload else {}
    return (parse_gamma_dt(market.get("gameStartTime"))
            or parse_gamma_dt(market.get("endDate")))


def best_prices(book: dict) -> tuple[float | None, float | None, float]:
    bids = [float(b["price"]) for b in book.get("bids") or []]
    asks = [float(a["price"]) for a in book.get("asks") or []]
    tick = float(book.get("tick_size") or 0.01)
    return (max(bids) if bids else None, min(asks) if asks else None, tick)


# -- order placement ----------------------------------------------------------

class CopyTrader:
    def __init__(self, http: Http) -> None:
        self.http = http
        self._client = None

    def client(self):
        if self._client is None:
            from soccer_signal_pipeline.config import load_settings
            from soccer_signal_pipeline.live_trading import LiveTrader
            settings = load_settings(ROOT / "config" / "default.yaml")
            trader = LiveTrader(settings.live, OUT_DIR)
            self._client = trader._get_client()  # SOCKS-proxied, funder-funded
        return self._client

    def place_fak(self, token_id: str, side: str, price: float, shares: float) -> dict:
        """FAK limit order = market order with a price cap/floor.

        Activity token ids are position ids on current (v2) markets, so route
        via position_id first; fall back to token_id on a routing/signature
        rejection (a rejected order cannot have filled).
        """
        from py_clob_client_v2.clob_types import (
            OrderArgsV2, OrderType, PartialCreateOrderOptions)
        client = self.client()
        last_exc: Exception | None = None
        for route in ("position_id", "token_id"):
            kwargs = {route: token_id, "price": price, "size": round(shares, 4),
                      "side": side}
            try:
                resp = client.create_and_post_order(
                    OrderArgsV2(**kwargs),
                    PartialCreateOrderOptions(version=2, neg_risk=None),
                    order_type=OrderType.FAK,
                )
                if isinstance(resp, dict) and (resp.get("orderID") or resp.get("orderId")):
                    return {"order_id": resp.get("orderID") or resp.get("orderId"),
                            "status": resp.get("status"), "route": route, "raw": resp}
                last_exc = RuntimeError(f"no order id in response: {resp!r}")
            except Exception as exc:  # routing mismatch -> try the other route
                last_exc = exc
                if not any(s in str(exc).lower() for s in
                           ("signature", "version", "invalid order")):
                    break
        raise RuntimeError(f"placement failed: {type(last_exc).__name__}: {last_exc}")

    def filled_shares(self, order_id: str, fallback: float) -> float:
        for _ in range(3):
            try:
                time.sleep(1.0)
                resp = self.client().get_order(order_id)
                if isinstance(resp, dict):
                    matched = resp.get("size_matched", resp.get("sizeMatched"))
                    if matched is not None:
                        return float(matched)
            except Exception as exc:
                log(f"get_order failed for {order_id}: {exc}")
        log(f"get_order unknown for {order_id}; assuming full fill {fallback}")
        return fallback


# -- signal handling ----------------------------------------------------------

MODEL_LEDGERS = ("signals/live_orders.jsonl", "signals_nba/live_orders.jsonl",
                 "signals_nba_away_shadow/live_orders.jsonl",
                 "esports/signals_live/live_orders.jsonl")
DEAD_STATUSES = {"invalid", "cancelled", "canceled", "expired"}


def model_line_holds(token: str) -> bool:
    """True when a model line already has an unsettled real order on token."""
    for rel in MODEL_LEDGERS:
        path = ROOT / rel
        if not path.exists():
            continue
        try:
            for line in path.read_text().splitlines():
                if token not in line:
                    continue
                row = json.loads(line)
                if (str(row.get("token_id")) == token and row.get("order_id")
                        and row.get("realized_pnl_usdc") is None
                        and str(row.get("order_status") or "").lower() not in DEAD_STATUSES):
                    return True
        except Exception:
            continue
    return False


def trial_placed(state: dict, wallet: str | None) -> int:
    counts = state.get("trial_placed_by_wallet") or {}
    if wallet in counts:
        return int(counts[wallet])
    # legacy global counter belonged to Ronaldinfung's trial
    if wallet == "Ronaldinfung":
        return int(state.get("trial_placed", 0))
    return 0


def handle_buy(trader: CopyTrader, state: dict, row: dict) -> dict:
    token = str(row["token_id"])
    his = float(row["price"])
    age = time.time() - float(row["timestamp"])
    entry = {"ts": now_iso(), "wallet": row.get("_wallet"), "action": "buy_signal", "title": row.get("title"),
             "outcome": row.get("outcome"), "slug": row.get("slug"),
             "token_id": token, "his_price": his, "his_size": row.get("size"),
             "signal_age_s": round(age, 1)}
    if age > MAX_SIGNAL_AGE_S:
        entry["result"] = "skipped_stale_signal"
        return entry
    if state.get("pending_intent"):
        # Previous order outcome unknown (crash/error after reserve):
        # fail closed until restart reconciliation parks it.
        entry["result"] = "skipped_pending_unconfirmed"
        return entry
    spec = TARGET_SPEC.get(row.get("_wallet"), {"shares": BASE_SHARES, "max_his_price": MAX_HIS_PRICE})
    stop_reason = trial_stop_reason(state, row.get("_wallet"))
    if stop_reason:
        entry["result"] = "skipped_trial_hard_stop"
        entry["stop_reason"] = stop_reason
        return entry
    in_band = (float(spec.get("min_his_price", 0.0)) <= his
               <= float(spec["max_his_price"]))
    # Main-position filter: only copy once his cumulative buys on this
    # token reach min_his_usdc (his small opposite-side hedges stay out).
    # Subset trials count every buy toward the main threshold (the audit
    # grouped total position cost); the price band then gates the trigger
    # fill itself.
    cum = state.setdefault("his_cum_usdc", {})
    cum_key = f"{row.get('_wallet')}:{token}"
    # legacy keys were token-only (Ronaldinfung era); carry them over
    prior = float(cum.get(cum_key, cum.get(token, 0.0)
                          if row.get("_wallet") == "Ronaldinfung" else 0.0))
    if in_band or spec.get("count_cum_before_price_filter"):
        cum[cum_key] = round(prior + float(row.get("usdc_size") or 0.0), 4)
    else:
        cum[cum_key] = prior
    entry["his_cum_usdc"] = cum[cum_key]
    if not in_band:
        entry["result"] = ("skipped_outside_price_band"
                           if "min_his_price" in spec
                           else "skipped_poor_risk_reward")
        return entry
    if cum[cum_key] < float(spec.get("min_his_usdc", 0.0)):
        entry["result"] = "skipped_below_main_size"
        return entry
    if trial_placed(state, row.get("_wallet")) >= int(spec.get("max_trial_trades", 10**9)):
        entry["result"] = "skipped_trial_complete"
        return entry
    if token in state["positions"]:
        entry["result"] = "skipped_already_copied"
        return entry
    if any(p.get("slug") == row.get("slug") and row.get("slug")
           for t, p in state["positions"].items() if t != token):
        # Another copy wallet already holds the opposite outcome of this
        # market: copying would hedge ourselves and pay spread both ways.
        entry["result"] = "skipped_copy_hedge"
        return entry
    if model_line_holds(token):
        # Same token already bought by a model line: copying would stack
        # exposure, and a later copy-sell would sell the model position too
        # (tokens are fungible). Cross-line dedupe, 2026-12-21.
        entry["result"] = "skipped_cross_line_duplicate"
        return entry
    if realized_today(state) <= -MAX_DAILY_LOSS_USDC:
        entry["result"] = "skipped_daily_loss_cap"
        return entry
    if spec.get("max_settle_days"):
        end = fetch_market_end(trader.http, row.get("slug"))
        entry["market_end"] = end.isoformat() if end else None
        if end is None:
            # Fail closed: an unverified horizon could park trial capital
            # in a long-dated future the audit excluded.
            entry["result"] = "skipped_unverified_settle_date"
            return entry
        if (end - datetime.now(timezone.utc)).total_seconds() > float(
                spec["max_settle_days"]) * 86400:
            entry["result"] = "skipped_settle_too_far"
            return entry
    book = fetch_book(trader.http, token)
    _, ask, tick = best_prices(book)
    entry["ask_at_detection"] = ask
    cap = buy_cap(his)
    entry["cap"] = cap
    if ask is None or ask > cap:
        entry["result"] = "skipped_price_moved"
        return entry
    shares = copy_shares(ask, spec["shares"])
    cost = shares * ask
    if open_exposure(state) + cost > MAX_OPEN_EXPOSURE_USDC:
        entry["result"] = "skipped_exposure_cap"
        return entry
    if spec.get("max_exposure_usdc") and (
            wallet_open_exposure(state, row.get("_wallet")) + cost
            > float(spec["max_exposure_usdc"])):
        entry["result"] = "skipped_wallet_exposure_cap"
        return entry
    # +1e-9: float floor(0.47/0.01)=46 would put the FAK limit a tick
    # below the approved cap and guarantee a no-fill at ask == cap.
    limit = max(tick, math.floor(cap / tick + 1e-9) * tick)
    limit = round(min(limit, 1 - tick), 4)
    reserve_pending(state, row, "BUY", shares, limit)
    placed = trader.place_fak(token, "BUY", limit, shares)
    filled = trader.filled_shares(placed["order_id"], shares)
    clear_pending(state)
    entry.update({"result": "placed" if filled > 0 else "placed_no_fill",
                  "order_id": placed["order_id"], "status": placed["status"],
                  "limit": limit, "shares": shares, "filled_shares": filled,
                  "est_cost": round(filled * ask, 4)})
    if filled > 0:
        counts = state.setdefault("trial_placed_by_wallet", {})
        if "Ronaldinfung" not in counts and state.get("trial_placed"):
            counts["Ronaldinfung"] = int(state["trial_placed"])
        counts[row.get("_wallet")] = int(counts.get(row.get("_wallet"), 0)) + 1
        entry["trial_seq"] = counts[row.get("_wallet")]
        pos = state["positions"].get(token)
        if pos:
            total = pos["shares"] + filled
            pos["avg_cost"] = (pos["shares"] * pos["avg_cost"] + filled * ask) / total
            pos["shares"] = total
        else:
            state["positions"][token] = {
                "title": row.get("title"), "outcome": row.get("outcome"),
                "slug": row.get("slug"), "outcome_index": row.get("outcome_index"),
                "shares": filled, "avg_cost": ask, "opened_at": now_iso(),
                "wallet": row.get("_wallet")}
    return entry


def handle_sell(trader: CopyTrader, state: dict, row: dict) -> dict:
    token = str(row["token_id"])
    his = float(row["price"])
    entry = {"ts": now_iso(), "wallet": row.get("_wallet"), "action": "sell_signal", "title": row.get("title"),
             "outcome": row.get("outcome"), "slug": row.get("slug"),
             "token_id": token, "his_price": his, "his_size": row.get("size"),
             "signal_age_s": round(time.time() - float(row["timestamp"]), 1)}
    if entry["signal_age_s"] > MAX_SIGNAL_AGE_S:
        entry["result"] = "skipped_stale_signal"
        return entry
    if state.get("pending_intent"):
        entry["result"] = "skipped_pending_unconfirmed"
        return entry
    pos = state["positions"].get(token)
    if not pos or pos["shares"] <= 0:
        entry["result"] = "skipped_no_position"
        return entry
    if TARGET_SPEC.get(pos.get("wallet") or "", {}).get("hold_to_settlement"):
        # Subset audit was hold-to-settlement; his partial sells do not
        # exit our copy early.
        entry["result"] = "held_to_settlement"
        return entry
    book = fetch_book(trader.http, token)
    bid, _, tick = best_prices(book)
    entry["bid_at_detection"] = bid
    floor = sell_floor(his)
    entry["floor"] = floor
    if bid is None or bid < floor:
        entry["result"] = "held_bid_too_low"
        return entry
    shares = float(pos["shares"])
    limit = round(max(tick, math.floor(floor / tick + 1e-9) * tick), 4)
    reserve_pending(state, row, "SELL", shares, limit)
    placed = trader.place_fak(token, "SELL", limit, shares)
    filled = trader.filled_shares(placed["order_id"], shares)
    clear_pending(state)
    pnl = filled * (bid - pos["avg_cost"])
    entry.update({"result": "placed" if filled > 0 else "placed_no_fill",
                  "order_id": placed["order_id"], "status": placed["status"],
                  "limit": limit, "shares": shares, "filled_shares": filled,
                  "avg_cost": pos["avg_cost"], "est_pnl": round(pnl, 4)})
    if filled > 0:
        add_realized(state, pnl, pos.get("wallet"))
        record_trial_result(state, pos.get("wallet"), pnl)
        pos["shares"] = round(shares - filled, 4)
        if pos["shares"] <= 0:
            del state["positions"][token]
    return entry


def take_profit_check(trader: CopyTrader, state: dict) -> bool:
    """Sell whole copy position when best bid >= TAKE_PROFIT_BID.

    Applies to every copy wallet (incl. DolphinBaller subset, whose
    hold-to-settlement rule only ignores HIS sells; our own 0.95 exit
    is the user's 2027-01-02 decision and is ledger-tagged separately).
    Returns True when state changed.
    """
    if state.get("pending_intent") or not state.get("positions"):
        return False
    changed = False
    attempts = state.setdefault("take_profit_attempts", {})
    for token, pos in list(state["positions"].items()):
        if pos.get("shares", 0) <= 0:
            continue
        if time.time() - float(attempts.get(token, 0)) < TAKE_PROFIT_COOLDOWN_S:
            continue
        try:
            book = fetch_book(trader.http, token)
        except Exception:
            continue
        bid, _, tick = best_prices(book)
        if bid is None or bid < TAKE_PROFIT_BID:
            continue
        attempts[token] = time.time()
        shares = float(pos["shares"])
        limit = round(max(tick, math.floor(TAKE_PROFIT_BID / tick + 1e-9) * tick), 4)
        row = {"_wallet": pos.get("wallet"), "token_id": token,
               "slug": pos.get("slug"), "title": pos.get("title"),
               "transaction_hash": f"take_profit:{token}:{int(time.time())}",
               "side": "SELL", "size": shares, "timestamp": time.time()}
        reserve_pending(state, row, "SELL", shares, limit)
        try:
            placed = trader.place_fak(token, "SELL", limit, shares)
            filled = trader.filled_shares(placed["order_id"], shares)
        except Exception as exc:
            clear_pending(state)
            append_ledger({"ts": now_iso(), "action": "take_profit",
                           "wallet": pos.get("wallet"), "title": pos.get("title"),
                           "outcome": pos.get("outcome"), "slug": pos.get("slug"),
                           "token_id": token, "bid_at_detection": bid,
                           "result": "error", "error": f"{type(exc).__name__}: {exc}"})
            changed = True
            continue
        clear_pending(state)
        pnl = filled * (bid - pos["avg_cost"])
        entry = {"ts": now_iso(), "action": "take_profit",
                 "wallet": pos.get("wallet"), "title": pos.get("title"),
                 "outcome": pos.get("outcome"), "slug": pos.get("slug"),
                 "token_id": token, "bid_at_detection": bid,
                 "result": "placed" if filled > 0 else "placed_no_fill",
                 "order_id": placed["order_id"], "status": placed["status"],
                 "limit": limit, "shares": shares, "filled_shares": filled,
                 "avg_cost": pos["avg_cost"], "est_pnl": round(pnl, 4)}
        append_ledger(entry)
        log(f"take_profit {pos.get('title')} {pos.get('outcome')} "
            f"bid={bid} filled={filled} pnl ${pnl:.2f}")
        if filled > 0:
            add_realized(state, pnl, pos.get("wallet"))
            pos["shares"] = round(shares - filled, 4)
            if pos["shares"] <= 0:
                record_trial_result(state, pos.get("wallet"), pnl)
                del state["positions"][token]
                attempts.pop(token, None)
        changed = True
    return changed


def _json_list(value) -> list | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return None
    return value if isinstance(value, list) else None


def resolve_outcome_index(market: dict, token: str, pos: dict,
                          n_prices: int) -> int | None:
    """Outcome index for payout lookup.

    The Data API activity feed reports outcomeIndex=999 (sentinel) for
    some outcomes (e.g. Totals "Under", 2026-12-31 Ronald #6), so the
    stored index cannot be trusted. Resolve from the Gamma market:
    clobTokenIds match first (exact), then outcome name, then a stored
    index only if it is in range.
    """
    token_ids = _json_list(market.get("clobTokenIds"))
    if token_ids:
        for i, tid in enumerate(token_ids):
            if str(tid) == str(token) and i < n_prices:
                return i
    outcomes = _json_list(market.get("outcomes"))
    name = str(pos.get("outcome") or "").strip().lower()
    if outcomes and name:
        for i, outcome in enumerate(outcomes):
            if str(outcome).strip().lower() == name and i < n_prices:
                return i
    idx = pos.get("outcome_index")
    if isinstance(idx, int) and 0 <= idx < n_prices:
        return idx
    return None


def settle_check(http: Http, state: dict) -> bool:
    """Mark copy positions settled when Gamma says the market closed."""
    changed = False
    for token, pos in list(state["positions"].items()):
        slug = pos.get("slug")
        if not slug:
            continue
        try:
            payload = http.get_json(f"{GAMMA_API}/markets", {"slug": slug, "closed": "true"})
            market = payload[0] if isinstance(payload, list) and payload else {}
        except Exception:
            continue
        if not market.get("closed"):
            continue
        prices = _json_list(market.get("outcomePrices"))
        payout = None
        if prices:
            idx = resolve_outcome_index(market, token, pos, len(prices))
            if idx is not None:
                payout = float(prices[idx])
        if payout is None:
            continue
        pnl = pos["shares"] * (payout - pos["avg_cost"])
        add_realized(state, pnl, pos.get("wallet"))
        record_trial_result(state, pos.get("wallet"), pnl)
        append_ledger({"ts": now_iso(), "action": "settled", "title": pos["title"],
                       "outcome": pos["outcome"], "slug": slug, "token_id": token,
                       "shares": pos["shares"], "avg_cost": pos["avg_cost"],
                       "payout": payout, "est_pnl": round(pnl, 4),
                       "wallet": pos.get("wallet")})
        log(f"settled {pos['title']} {pos['outcome']}: payout {payout} pnl ${pnl:.2f}")
        del state["positions"][token]
        changed = True
    return changed


def main() -> int:
    once = "--once" in sys.argv
    http = Http()
    trader = CopyTrader(http)
    try:
        state = load_state()
    except StateCorrupt as exc:
        # Fail closed (H4): never rebuild guards from a corrupt file.
        # Exit loudly; watchdog heartbeat staleness surfaces it.
        log(f"FATAL state corrupt, refusing to trade: {exc}")
        append_ledger({"ts": now_iso(), "action": "error",
                       "result": "state_corrupt_refusing_to_trade",
                       "error": str(exc)})
        return 2
    if state is None:
        rows = fetch_activity(http, limit=100)
        state = {"seen": [signal_key(r) for r in rows], "positions": {},
                 "realized_by_day": {}, "baseline_at": now_iso(),
                 "target_wallet": TARGET_WALLET}
        save_state(state)
        log(f"baseline: {len(rows)} historical trades marked seen, "
            "copying only new trades from now")
    else:
        done = set(state.get("baselined_targets", ["DolphinBaller"]))
        for name, wallet in TARGETS.items():
            # A wallet re-entering under a new trial spec carries a fresh
            # baseline_id: its old-era baseline must not let pre-trial
            # trades trigger the new trial.
            baseline_key = TARGET_SPEC.get(name, {}).get("baseline_id", name)
            if baseline_key not in done:
                rows = fetch_activity(http, limit=100, wallet=wallet)
                state["seen"].extend(signal_key(r) for r in rows)
                done.add(baseline_key)
                log(f"baseline {name} ({baseline_key}): "
                    f"{len(rows)} historical trades marked seen")
        state["baselined_targets"] = sorted(done)
        save_state(state)
        log(f"resumed: {len(state['positions'])} open copy position(s), "
            f"exposure ${open_exposure(state):.2f}, "
            f"realized today ${realized_today(state):.2f}")
    state["_pending_journal"] = True
    pending = reconcile_pending_on_start(state)
    if pending:
        append_ledger({"ts": now_iso(), "action": "pending_unconfirmed",
                       "result": "not_resent_needs_venue_reconciliation",
                       **pending})
        log(f"WARNING pending intent from before restart parked, NOT "
            f"re-sent, needs venue reconciliation: {pending}")
    backfill_realized_by_wallet(state)
    save_state(state)
    last_settle = 0.0
    while True:
        try:
            rows = []
            for name, wallet in TARGETS.items():
                for r in fetch_activity(http, wallet=wallet):
                    r["_wallet"] = name
                    rows.append(r)
            rows.sort(key=lambda r: r.get("timestamp") or 0)
            seen = set(state["seen"])
            fresh = [r for r in rows if signal_key(r) not in seen]
            for row in fresh:
                state["seen"].append(signal_key(row))
                try:
                    # M1: same cross-process lock as model lines, so
                    # model_line_holds check + placement cannot race a
                    # model-line order on the same token.
                    from soccer_signal_pipeline.order_lock import (
                        cross_line_order_lock)
                    with cross_line_order_lock(ROOT):
                        if row.get("side") == "BUY":
                            entry = handle_buy(trader, state, row)
                        elif row.get("side") == "SELL":
                            entry = handle_sell(trader, state, row)
                        else:
                            continue
                        # Persist positions/seen before releasing the
                        # lock, else a model line could check state
                        # in the gap and stack the same token.
                        save_state(state)
                except Exception as exc:
                    entry = {"ts": now_iso(), "action": "error",
                             "title": row.get("title"), "side": row.get("side"),
                             "error": f"{type(exc).__name__}: {exc}"}
                append_ledger(entry)
                log(f"{entry.get('action')} {entry.get('title')} "
                    f"{entry.get('outcome')} his@{entry.get('his_price')} "
                    f"-> {entry.get('result')}"
                    + (f" ask={entry['ask_at_detection']}" if "ask_at_detection" in entry else "")
                    + (f" bid={entry['bid_at_detection']}" if "bid_at_detection" in entry else "")
                    + (f" filled={entry['filled_shares']}" if "filled_shares" in entry else ""))
                save_state(state)
            from soccer_signal_pipeline.order_lock import (
                cross_line_order_lock)
            with cross_line_order_lock(ROOT):
                if take_profit_check(trader, state):
                    save_state(state)
            if time.time() - last_settle > SETTLE_CHECK_SECONDS:
                last_settle = time.time()
                if settle_check(http, state):
                    save_state(state)
            HEARTBEAT_PATH.touch()
        except Exception as exc:
            log(f"poll error: {type(exc).__name__}: {exc}")
        if once:
            return 0
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
