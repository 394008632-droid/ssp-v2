#!/usr/bin/env python3
"""Lottery limit orders in illiquid pre-game Polymarket sports markets.

Replicates the strategy of wallet 0xe188...a504 ("tmills-149"), reverse
engineered 2026-12-18 from on-chain maker/taker decoding: hang buy orders
at 0.02 on both sides of thin derivative markets (spreads, O/U, player
props; liquidity $2-12, near-empty books). A buy @0.02 on one side is an
ask @0.98 on the other, so a price-insensitive market buy fills it at
0.02; then a resting sell @0.98 is filled by a market sell on the other
side. Adverse fills (fair price genuinely falls to the bid) lose at most
the bid price per share; cancelling before game start avoids most.

Pilot (Ryan, 2026-12-18): 20 markets x 2 sides = 40 orders, buy @0.03
(one tick above the target wallet for queue priority), 34 shares each
($1.02 reserved per order, ~$41 total), sell @0.97 after a fill.
All traffic goes through the HK SOCKS tunnel. State/ledger in lottery/.

Run: NO_PROXY=localhost,127.0.0.1 .venv/bin/python lottery_orders.py [--once]
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from copy_trader import Http, best_prices, fetch_book, now_iso  # noqa: E402

SOCKS_PROXY = "socks5://127.0.0.1:1080"
GAMMA_API = "https://gamma-api.polymarket.com"

MAX_MARKETS = 20
MAX_ORDERS = 1000  # bounded by total premium cap below
MAX_TOTAL_PREMIUM = 5000.0  # sum of unfilled buy premium (spec 2026-12-19)
BUY_PRICE = 0.03
SELL_PRICE = 0.98
SHARES = 300.0


def assigned_price(slug: str, outcome: str) -> float:
    """A/B test (2026-12-18): half the markets bid 0.02 (tmills layer,
    stealth), half 0.05 (queue jump), deterministic per market side so
    replenish/cleanup stay stable. Measure fill ratio + sell completion."""
    if "become-ufc-champion" in (slug or ""):
        return 0.06  # his champion-futures layer (2026-12-19)
    return BUY_PRICE


def assigned_shares(slug: str, outcome: str) -> float:
    """Randomized-looking size 100-400 (stealth; uniform 300x0.05 across
    hundreds of books is a recognizable hunter footprint)."""
    import hashlib
    h = int(hashlib.md5(f"size|{slug}|{outcome}".encode()).hexdigest(), 16)
    return float(100 + h % 301)
MAX_RESERVED_USDC = 20.0  # per-order premium cap (spec 2026-12-19)
BUY_TTL_MINUTES = 45  # cancel unfilled buys after 45 minutes
MIN_VOLUME = 100.0  # low-volume markets only attract rational bargain flow
MAX_LIQUIDITY = 50.0  # target wallet big orders push liquidity past 15
END_MIN_HOURS = 3
END_MAX_DAYS = 14  # derivative markets list ~12d pre-game (verified 2026-12-18)
CANCEL_BEFORE_END_HOURS = 6
ADVERSE_ASK = 0.09          # cancel buy if best ask falls to this (fair collapse)
SCAN_SECONDS = 1800
MIRROR_SECONDS = 300  # tmills fills cluster in bursts; mirror new markets fast
POLL_SECONDS = 60
BOOK_CHECK_SECONDS = 600
KINDS = ("spread", "ou", "player_prop", "exact_score", "champion_futures")

OUT_DIR = ROOT / "lottery"
STATE_PATH = OUT_DIR / "state.json"
LEDGER_PATH = OUT_DIR / "ledger.jsonl"
CST = timezone(timedelta(hours=8))


def log(msg: str) -> None:
    print(f"{datetime.now(CST):%H:%M:%S} lottery | {msg}", flush=True)


# -- pure helpers (unit-tested) ----------------------------------------------

def market_kind(question: str) -> str:
    q = (question or "").lower()
    if "become ufc champion" in q:
        return "champion_futures"
    if "total touchdowns" in q:
        # Team total-touchdowns O/U (tmills fill 2026-12-19 22:36 CST:
        # Cowboys Total Touchdowns O/U 2.5 Under @0.02). Must precede the
        # player-prop touchdown rule, which only hangs No and so rejected
        # both Over/Under sides of this category entirely.
        return "ou"
    if "passing touchdowns o/u" in q:
        # NFL player passing-TD O/U is Over/Under, not Yes/No (tmills
        # fill 2026-12-20 10:48 CST: Kyle McCord Passing Touchdowns
        # O/U 0.5 Under @0.02 x124). The touchdown player-prop rule
        # below only hangs No and rejected both sides, so WS never
        # subscribed this token (coverage miss, audit 2026-12-20).
        return "ou"
    if "goals" in q or "assists" in q or "touchdown" in q:
        return "player_prop"
    if "draw at halftime" in q or "both teams to score" in q:
        return "player_prop"  # No side, thin-book profile
    if "exact margin" in q:
        return "exact_score"
    # NBA player-stat props are Yes/No markets despite the O/U title
    # (tmills first NBA buy 2026-12-20 00:34 CST: Quentin Grimes
    # 3-Pointers Made O/U 2.5, No @0.02 x105). Classifying them "ou"
    # hung the adverse Yes side too and applied the volume floor.
    # Yardage/receptions stay "ou": their Over/Under side rules differ.
    import re as _re
    if _re.search(r": (3-pointers made|points|rebounds|blocks|steals|"
                  r"turnovers) o/u", q) or "double-double" in q \
            or "triple-double" in q:
        return "player_prop"
    if "spread" in q:
        return "spread"
    if "o/u" in q:
        return "ou"
    if "exact score" in q:
        return "exact_score"
    return "other"


def parse_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def slug_game_date(slug: str):
    """Game date embedded in the slug (YYYY-MM-DD), or None."""
    import re
    from datetime import date
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", slug or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


US_SLUG_PREFIXES = ("nfl-", "nba-", "cbb-", "ncaab-", "ncaaf-", "nhl-",
                    "mlb-", "wnba-", "cfb-")


def game_too_soon(slug: str, now: datetime) -> bool:
    """True if the slug game date is past (Asia/Shanghai).

    endDate is unreliable for in-play adverse fills (verified 2026-12-18:
    Valorant/tennis markets filled after the outcome was decided while
    endDate was still days away), so the slug date stays a guard. But US
    league slugs carry the US local date: a game tonight CST has
    yesterday's slug date (tmills' Quentin Grimes NBA prop, bought
    2026-12-20 00:34 CST ~9.5h before tip, slug dated 12-19). Blocking
    gd < CST today silently excluded all 662 same-night NBA markets on
    2026-12-20. US slugs may lag one day; the endDate (= gameStartTime)
    6h-before-start cancel still bounds in-play risk.
    """
    gd = slug_game_date(slug)
    if gd is None:
        return False
    lag = 1 if (slug or "").startswith(US_SLUG_PREFIXES) else 0
    return gd < now.astimezone(CST).date() - timedelta(days=lag)


# Leagues tmills has actually traded (172 buys audited 2026-12-18):
# NFL 119, Serie A 9, LaLiga 8, Colombia 5, Bundesliga 5, EPL 5,
# Portugal 4, CFB 4, UEL 3. General scan sticks to these; mirror
# coverage still follows him anywhere.
SCAN_LEAGUES = ("nfl-", "cfb-", "epl-", "lal-", "bun-", "sea-",
                # Proactive thin-book expansion (2026-12-19): same depth/
                # liquidity profile as his markets, small-size test.
                "nba-", "nhl-", "ufc-", "atp-", "wta-", "mlb-", "cbb-",
                "col-", "por-", "uel-", "ucl-", "lig-", "mls-")


def eligible(market: dict, now: datetime) -> bool:
    kind = market_kind(market.get("question") or "")
    if kind not in KINDS:
        return False
    if kind == "champion_futures":
        # UFC champion futures (0xf2f66c fills 2026-12-19: No @0.06,
        # sell @0.94, ~6min round trip). No league slug prefix and a
        # year-end expiry, so the league/date gates below cannot apply;
        # prop-style liquidity cap, depth filter still applies at
        # placement, adverse-book check + end-6h cancel still guard.
        if "become-ufc-champion" not in (market.get("slug") or ""):
            return False
        if market.get("closed"):
            return False
        if float(market.get("liquidity") or 0) > 2000.0:
            return False
        end = parse_dt(market.get("endDate"))
        return end is not None and now + timedelta(
            hours=CANCEL_BEFORE_END_HOURS) < end < now + timedelta(days=400)
    # Spec 2026-12-19: spreads / totals / team totals only, no player
    # props. Player yardage titles contain "O/U" so market_kind calls
    # them "ou"; exclude them here at scan time. (side_ok still allows
    # yardage Under so the one pre-existing yardage order among the
    # frozen 19 is not auto-cancelled before the user decides on it.)
    import re as _re
    # Proactive categories (user 2026-12-20: find his-profile thin books
    # before he appears in them) live mostly outside SCAN_LEAGUES --
    # halftime-draw/BTTS markets on 2026-12-20 were aus/sui/wsl/bel2/
    # enl/hr1 etc., so the league gate hung zero of them. These two
    # categories skip the league gate; liquidity/depth/date/No-price
    # guards still apply.
    q = (market.get("question") or "").lower()
    proactive = "draw at halftime" in q or "both teams to score" in q
    if not proactive and not (market.get("slug") or "").startswith(SCAN_LEAGUES):
        return False
    # Player-prop / exact-score No sides are safe at any volume; fresh
    # prop markets sit below the volume floor until the fat-finger flow
    # arrives (Gordon 2+ fill missed 2026-12-18 for exactly this).
    # Zero-volume thin books are his habitat (Titans team-TD missed
    # 2026-12-20 via MIN_VOLUME floor); no volume floor for any kind.
    # Derivative market types tmills trades (quarter/half spreads, team
    # totals, quarter totals, corners) carry higher book liquidity once
    # hunters pile in; cap them at 2000 instead of 50 so coverage does
    # not depend on mirroring his fills after the fact.
    import re
    title = market.get("question") or ""
    derivative = bool(re.search(
        r"[1-4][HQ] (Spread|O/U)|Team Total|Total Touchdowns|Corners|"
        r"1st Half Spread", title))
    liq_cap = 2000.0 if derivative or kind in ("player_prop", "exact_score") else MAX_LIQUIDITY
    if float(market.get("liquidity") or 0) > liq_cap:
        return False
    if game_too_soon(market.get("slug") or "", now):
        return False
    end = parse_dt(market.get("endDate"))
    if end is None:
        return False
    # endDate == gameStartTime; user rule 2026-12-20: hang same-day
    # games, cancel 6h before start -- so never place inside 6h either.
    return (now + timedelta(hours=CANCEL_BEFORE_END_HOURS) < end
            < now + timedelta(days=END_MAX_DAYS))


def side_ok(title: str, outcome: str, slug: str = "") -> bool:
    """Only hang buys where a fill implies a fat-finger counterparty.

    A buy on the longshot side of an extreme market fills via the rational
    flow buying the favourite (adverse selection, verified 2026-12-18:
    1H -2.5 cover sides @0.03 and soccer total O/U 8.5 Over @0.05).
    Hang only (aligned to tmills-149's fill profile, audited 2026-12-18:
    104/104 spread buys on the underdog side, O/U buys 28 Under vs 6 Over):
    - player props / exact score: the No side (usually the favourite);
    - spreads: the underdog (+points) side only, all lines;
    - O/U: Under by default; Over only on full-game match totals, corners,
      player yardage and low soccer total lines;
    - soccer totals: Over only on low lines, Under only on high lines
      (alternate extreme lines are longshots on one side).
    """
    import re
    kind = market_kind(title)
    if kind == "champion_futures":
        return outcome == "No"
    if kind == "exact_score":
        # Exact-score Any Other No, plus every Exact Margin bucket No
        # (Tie / by 1-6 / by 7-12 ...): there is no "Exact Margin:
        # Other" market -- verified 2026-12-20, that rule hung zero.
        # Each bucket's No is the favourite, same thin-book profile;
        # the No-favourite price guard at placement bounds the rest.
        return outcome == "No" and ("Any Other" in (title or "")
                                    or "Exact Margin:" in (title or ""))
    if kind == "player_prop":
        return outcome == "No"
    if kind == "ou" and "total touchdowns" in (title or "").lower():
        # Team total-touchdowns: Under only, like team totals (his
        # 2026-12-19 fill was Under 2.5; no Over evidence).
        return outcome == "Under"
    if kind == "ou" and "Passing Touchdowns O/U" in (title or ""):
        # Player passing-TD: Under only (his 2026-12-20 fill was
        # Under 0.5; Over is the adverse longshot side).
        return outcome == "Under"
    if kind == "spread":
        m = re.search(r"Spread:\s*(.+?)\s*\(([+-]?[\d.]+)\)", title or "")
        if m:
            spread_team = m.group(1).strip()
            line = float(m.group(2))
            if line < 0:
                return outcome.strip() != spread_team
            if line > 0:
                return outcome.strip() == spread_team
        return True
    if kind == "ou" and slug.startswith("nfl-") and "Half Team Total" in (title or "") or \
            kind == "ou" and slug.startswith("nfl-") and "2H Team Total" in (title or "") or \
            kind == "ou" and slug.startswith("nfl-") and "1H Team Total" in (title or ""):
        # NFL half team-total alternate extremes (audit 2026-12-18):
        # Over 19.5+ needs 3 TDs in a half, Under 6.5 needs a near-shutout.
        m = re.search(r"O/U ([\d.]+)", title or "")
        if m:
            line = float(m.group(1))
            # tmills fills include team-total Under 6.5/10.5; keep >= 6.5.
            return False if outcome == "Over" else line >= 6.5
    if kind == "ou" and slug.startswith(US_SLUG_PREFIXES) and re.search(
            r" vs\.? .*: O/U [\d.]+$", title or ""):
        # US full-game total alternate extremes (audit 2026-12-18): a line
        # under 35 / over 70 is far from any plausible main line.
        m = re.search(r"O/U ([\d.]+)", title or "")
        if m:
            line = float(m.group(1))
            if line <= 34.5:
                return outcome == "Over"
            if line >= 70.5:
                return outcome == "Under"
    if kind == "ou" and re.search(
            r"(Receiving|Rushing|Passing) Yards O/U", title or ""):
        # Player yardage alternate extremes (audit 2026-12-18): Under a low
        # line / Over a high line is a one-sided longshot.
        m = re.search(r"O/U ([\d.]+)", title or "")
        if m:
            line = float(m.group(1))
            if "Passing" in title:
                return line <= 324.5 if outcome == "Over" else line >= 174.5
            if "Rushing" in title:
                return line <= 109.5 if outcome == "Over" else line >= 39.5
            return line <= 99.5 if outcome == "Over" else line >= 29.5
    if kind == "ou" and "Corners" in (title or ""):
        m = re.search(r"O/U ([\d.]+)", title or "")
        if m:
            line = float(m.group(1))
            return line <= 4.5 if outcome == "Over" else line >= 2.5
    if kind == "ou" and not slug.startswith(US_SLUG_PREFIXES):
        m = re.search(r"O/U ([\d.]+)", title or "")
        if m:
            line = float(m.group(1))
            if " vs. " in (title or ""):      # soccer match total
                return line <= 3.5 if outcome == "Over" else line >= 2.5
            if line <= 12.5:                  # soccer team total
                return line <= 2.5 if outcome == "Over" else line >= 1.5
    if kind == "ou" and outcome == "Over" and (
            "Team Total" in (title or "")
            or re.search(r"[1-4][HQ] O/U", title or "")):
        # tmills O/U fills are Under except full-game totals/corners/yardage.
        return False
    return True


def dynamic_sell_price(best_ask: float | None) -> float:
    return SELL_PRICE


def parse_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


# -- state --------------------------------------------------------------------

def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except Exception:
            pass
    return {"orders": {}, "positions": {}, "realized_by_day": {}}


def save_state(state: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_PATH)


def append_ledger(entry: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with LEDGER_PATH.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def add_realized(state: dict, pnl: float) -> None:
    day = datetime.now(CST).strftime("%Y-%m-%d")
    state.setdefault("realized_by_day", {})[day] = round(
        float(state["realized_by_day"].get(day, 0.0)) + pnl, 4)


def reserved_usdc(state: dict) -> float:
    return sum(o["price"] * (o["shares"] - o.get("filled", 0.0))
               for o in state["orders"].values()
               if o["side"] == "BUY" and o["status"] == "open")


def active_slugs(state: dict) -> set[str]:
    return {o["slug"] for o in state["orders"].values() if o["status"] == "open"}


# -- exchange client ------------------------------------------------------------

class LotteryTrader:
    def __init__(self, http: Http) -> None:
        self.http = http
        self._client = None
        self._live_trader = None

    def client(self):
        if self._client is None:
            from soccer_signal_pipeline.config import load_settings
            from soccer_signal_pipeline.live_trading import LiveTrader
            settings = load_settings(ROOT / "config" / "default.yaml")
            self._live_trader = LiveTrader(settings.live, OUT_DIR)
            self._client = self._live_trader._get_client()
        return self._client

    def cash(self) -> float | None:
        self.client()
        return self._live_trader.funder_cash_usdc()

    def place_gtc(self, token_id: str, side: str, price: float, shares: float,
                  *, is_position: bool, neg_risk: bool | None,
                  tick_size: str | None) -> dict:
        from py_clob_client_v2.clob_types import (
            OrderArgsV2, OrderType, PartialCreateOrderOptions)
        route = "position_id" if is_position else "token_id"
        kwargs = {route: token_id, "price": price, "size": round(shares, 4),
                  "side": side}
        resp = self.client().create_and_post_order(
            OrderArgsV2(**kwargs),
            PartialCreateOrderOptions(version=2, neg_risk=neg_risk,
                                      tick_size=tick_size),
            order_type=OrderType.GTC,
            post_only=True,
        )
        order_id = None
        if isinstance(resp, dict):
            order_id = resp.get("orderID") or resp.get("orderId")
        if not order_id:
            raise RuntimeError(f"no order id in response: {resp!r}")
        return {"order_id": order_id, "status": resp.get("status")}

    def open_orders(self) -> dict | None:
        """All open orders in a few paged calls: {order_id: order}."""
        try:
            rows = self.client().get_open_orders()
            return {str(r.get("id")): r for r in rows if isinstance(r, dict)}
        except Exception as exc:
            log(f"get_open_orders failed: {exc}")
            return None

    def get_order(self, order_id: str) -> dict | None:
        try:
            resp = self.client().get_order(order_id)
            return resp if isinstance(resp, dict) else None
        except Exception as exc:
            log(f"get_order failed {order_id[:18]}: {exc}")
            return None

    def cancel(self, order_id: str) -> bool:
        try:
            from py_clob_client_v2.clob_types import OrderPayload
            self.client().cancel_order(OrderPayload(orderID=order_id))
            return True
        except Exception as exc:
            log(f"cancel failed {order_id[:18]}: {exc}")
            return False


# -- market scan ----------------------------------------------------------------

def target_markets(http: Http, skip_slugs: set[str] | None = None
                   ) -> tuple[list[dict], list[str]]:
    """Markets tmills-149 has bought in future games, fetched directly.

    Exact replication (user 2026-12-18): his proven markets now show
    liquidity 200-2000 (hunters/MM piled in after his fills), far above
    MAX_LIQUIDITY, so the general scan misses exactly the right markets.
    Mirror his future-game buy markets bypassing volume/liquidity caps;
    side_ok and game-date filters still apply at placement.
    """
    from copy_trader import fetch_activity
    try:
        trades = fetch_activity(http, limit=500)
    except Exception as exc:
        log(f"target activity fetch failed: {exc}")
        return [], []
    slugs: list[str] = []
    for t in trades:
        if t.get("side") != "BUY":
            continue
        slug = t.get("slug") or ""
        if slug and slug not in slugs and not game_too_soon(
                slug, datetime.now(timezone.utc)):
            slugs.append(slug)
    markets = []
    for slug in slugs:
        if skip_slugs and slug in skip_slugs:
            continue  # already hung; avoid 89 Gamma lookups per mirror check
        try:
            rows = http.get_json(f"{GAMMA_API}/markets", {"slug": slug})
        except Exception:
            continue
        if rows and not rows[0].get("closed"):
            markets.append(rows[0])
    return markets, slugs


def scan_markets(http: Http) -> list[dict]:
    now = datetime.now(timezone.utc)
    params = {
        "active": "true", "closed": "false", "tag_id": "1", "limit": "100",
        "end_date_min": (now + timedelta(hours=END_MIN_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_date_max": (now + timedelta(days=END_MAX_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "order": "volume", "ascending": "false",
        "liquidity_num_max": "2000",
        # No server-side volume floor: eligible() applies it locally with
        # a player-prop exemption.
    }
    found: list[dict] = []
    seen: set[str] = set()
    for order, ascending in (("volume", "false"), ("endDate", "true")):
      params["order"] = order
      params["ascending"] = ascending
      for offset in range(0, 2000, 100):
        params["offset"] = str(offset)
        url = f"{GAMMA_API}/markets?" + urllib.parse.urlencode(params)
        try:
            batch = http.get_json(url)
        except Exception as exc:
            # Gamma rejects offsets beyond ~2000 with 422; keep what we have.
            log(f"scan page offset={offset} failed: {exc}")
            break
        if not isinstance(batch, list) or not batch:
            break
        for m in batch:
            if m.get("id") in seen:
                continue
            seen.add(m.get("id"))
            if eligible(m, now):
                found.append(m)
        if len(found) >= 1000:
            break
    # UFC champion futures sit outside the 14-day scan window; pull the
    # event's markets directly (2026-12-19, 0xf2f66c category).
    try:
        events = http.get_json(
            f"{GAMMA_API}/events",
            {"slug": "who-will-become-a-ufc-champion-in-2026"})
        for event in events if isinstance(events, list) else []:
            for m in event.get("markets") or []:
                if m.get("id") in seen:
                    continue
                seen.add(m.get("id"))
                if eligible(m, now):
                    found.append(m)
    except Exception as exc:
        log(f"champion futures scan failed: {exc}")
    found.sort(key=lambda m: -float(m.get("volume") or 0))
    return found


def place_market_orders(trader: LotteryTrader, state: dict, market: dict,
                        exempt_depth: bool = False) -> int:
    tokens = parse_list(market.get("clobTokenIds"))
    outcomes = parse_list(market.get("outcomes"))
    if len(tokens) != 2 or len(outcomes) != 2:
        return 0
    is_position = str(market.get("version") or "").lower() == "v2"
    neg_risk = bool(market.get("negRisk")) if market.get("negRisk") is not None else None
    tick = market.get("orderPriceMinTickSize")
    tick_size = str(tick) if tick in (0.1, 0.01, 0.005, 0.0025, 0.001, 0.0001) else None
    placed = 0
    prices = parse_list(market.get("outcomePrices"))
    for idx, (token, outcome) in enumerate(zip(tokens, outcomes)):
        if not side_ok(market.get("question") or "", outcome, market.get("slug") or ""):
            continue
        # No-side categories only hang when No is the favourite (his
        # profile). Alternate low lines flip it: NBA "Rebounds O/U 1.5"
        # No is the longshot and fills via rational Yes flow -- adverse.
        # Gamma outcomePrices is the fair-price proxy; missing = skip
        # the guard rather than the market.
        if outcome == "No" and market_kind(market.get("question") or "") in (
                "player_prop", "exact_score") and idx < len(prices):
            try:
                if float(prices[idx]) < 0.5:
                    append_ledger({"ts": now_iso(),
                                   "action": "skipped_no_not_favourite",
                                   "slug": market.get("slug"),
                                   "outcome": outcome,
                                   "no_price": float(prices[idx])})
                    continue
            except (TypeError, ValueError):
                pass
        price = assigned_price(market.get("slug") or "", outcome)
        shares = assigned_shares(market.get("slug") or "", outcome)
        if price * shares > MAX_RESERVED_USDC or reserved_usdc(state) + price * shares > MAX_TOTAL_PREMIUM:
            log("reserved cap reached, not placing more")
            break
        # Skip a side whose book already trades near the bid (adverse) or
        # where a much higher bid is ahead of us in queue.
        try:
            book = fetch_book(trader.http, str(token))
            bid, ask, _ = best_prices(book)
        except Exception:
            bid = ask = None
            book = {}
        if ask is not None and ask <= price + 0.04:
            append_ledger({"ts": now_iso(), "action": "skipped_adverse_book",
                           "slug": market.get("slug"), "outcome": outcome,
                           "ask": ask})
            continue
        # Depth scan (2026-12-19): tmills only hangs illiquid books
        # (MM 0.49x10 + hunter layers). ~43% of our sampled open buys sat
        # in liquid books with >500 shares of real bids above 0.10, where
        # a counterparty market order fills real bids long before ever
        # reaching 0.02/0.05. Skip those.
        try:
            real_depth = sum(
                float(b["size"]) for b in book.get("bids", [])
                if float(b["price"]) > 0.10
                and not (float(b["price"]) == 0.49 and float(b["size"]) <= 10))
        except Exception:
            real_depth = 0.0
        if real_depth > 1000 and not exempt_depth:
            append_ledger({"ts": now_iso(), "action": "skipped_deep_book",
                           "slug": market.get("slug"), "outcome": outcome,
                           "real_depth": round(real_depth)})
            continue
        try:
            resp = trader.place_gtc(str(token), "BUY", price, shares,
                                    is_position=is_position, neg_risk=neg_risk,
                                    tick_size=tick_size)
        except Exception as exc:
            if "not enough balance" in str(exc):
                # Exchange locks collateral per buy order; balance is the
                # real cap. Stop this round, retry after fills/cancels.
                state["balance_exhausted_until"] = time.time() + 1800
                save_state(state)
                log("balance exhausted, pausing placement for 30 min")
                return placed
            append_ledger({"ts": now_iso(), "action": "error",
                           "slug": market.get("slug"), "outcome": outcome,
                           "error": f"{type(exc).__name__}: {exc}"})
            log(f"place failed {market.get('slug')} {outcome}: {exc}")
            continue
        state["orders"][resp["order_id"]] = {
            "slug": market.get("slug"), "title": market.get("question"),
            "outcome": outcome, "outcome_index": idx, "token_id": str(token),
            "side": "BUY", "price": price, "shares": shares, "filled": 0.0,
            "status": "open", "end_date": market.get("endDate"),
            "is_position": is_position, "neg_risk": neg_risk,
            "tick_size": tick_size, "placed_at": now_iso(),
        }
        append_ledger({"ts": now_iso(), "action": "buy_placed",
                       "slug": market.get("slug"), "title": market.get("question"),
                       "outcome": outcome, "price": price, "shares": shares,
                       "order_id": resp["order_id"],
                       # Book snapshot at placement: calibrates the depth
                       # threshold and sell-leg completion later.
                       "real_depth": round(real_depth), "best_bid": bid,
                       "best_ask": ask})
        placed += 1
        save_state(state)
    return placed


def open_buy_count(state: dict) -> int:
    return sum(1 for o in state["orders"].values()
               if o["status"] == "open" and o["side"] == "BUY")


def total_group_key(slug: str) -> str:
    """Slug with the trailing line segment stripped, grouping alternate
    total lines of the same event/family (e.g. ...-total-57pt5)."""
    import re
    return re.sub(r"-\d+(pt\d+)?$", "", slug or "")


def ou_line(title: str) -> float | None:
    import re
    m = re.search(r"O/U ([\d.]+)", title or "")
    return float(m.group(1)) if m else None


def non_main_total_slugs(items: list[tuple[str, str]]) -> set[str]:
    """Slugs whose O/U line is not the median line of their group.

    Alternate total lines far from the main line are one-sided longshots
    (audit 2026-12-18); only hang the main (median) line. Items are
    (slug, title) pairs; groups with a single distinct line keep all.
    """
    from collections import defaultdict
    groups: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for slug, title in items:
        if market_kind(title) != "ou":
            continue
        line = ou_line(title)
        if line is None:
            continue
        groups[total_group_key(slug)].append((line, slug))
    bad: set[str] = set()
    for entries in groups.values():
        lines = sorted({line for line, _ in entries})
        if len(lines) < 2:
            continue
        median = lines[len(lines) // 2]
        for line, slug in entries:
            # Only far alternates are one-sided longshots; nearby lines are
            # all plausible main lines (median shifts with liquidity filter).
            if abs(line - median) > 6:
                bad.add(slug)
    return bad


DAILY_LOSS_CAP = 30.0        # premium budget: stop after -$30 realized/day
UNSOLD_LIMIT = 2             # stop after 2 buys unsold >60min in a day
UNSOLD_MINUTES = 60
GUARDRAIL_SINCE = "2026-12-18T19:30:00+08:00"  # pre-alignment fills excluded
LOSS_CAP_START_DAY = "2026-12-19"  # user: daily loss cap counts from tomorrow


def guardrail_reason(state: dict, now: datetime | None = None) -> str | None:
    """Stop rules (user analysis 2026-12-18): the exit leg disappearing is
    the signal the counterparty stopped erring both ways. Pause when two
    of today's fills are still unsold after 60 minutes, or the day's
    realized loss reaches the premium budget."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(CST).strftime("%Y-%m-%d")
    realized = float(state.get("realized_by_day", {}).get(today, 0.0))
    if today >= LOSS_CAP_START_DAY and realized <= -DAILY_LOSS_CAP:
        return f"daily realized loss ${realized:.2f} reached cap"
    since = parse_dt(GUARDRAIL_SINCE)
    stale = 0
    for pos in state["positions"].values():
        filled_at = parse_dt(pos.get("filled_at"))
        if filled_at is None or filled_at < since:
            continue
        if filled_at.astimezone(CST).strftime("%Y-%m-%d") != today:
            continue
        if (now - filled_at).total_seconds() > UNSOLD_MINUTES * 60:
            stale += 1
    if stale >= UNSOLD_LIMIT:
        return f"{stale} fills unsold after {UNSOLD_MINUTES}min today"
    return None


def replenish(trader: LotteryTrader, state: dict,
              mirror_only: bool = False) -> None:
    if state.get("paused") or state.get("freeze_until_roundtrip"):
        return
    need = MAX_ORDERS - open_buy_count(state)
    if need <= 0 or any(not pos.get("legacy") for pos in state.get("positions", {}).values()):
        return
    if time.time() < float(state.get("balance_exhausted_until") or 0):
        return
    slugs = active_slugs(state)
    seen = set()
    if mirror_only:
        return
    candidates = [m for m in scan_markets(trader.http)
                  if m.get("slug") not in slugs]
    items = [(m.get("slug") or "", m.get("question") or "") for m in candidates]
    items += [(o["slug"], o["title"]) for o in state["orders"].values()
              if o["status"] == "open" and o["side"] == "BUY"]
    bad = non_main_total_slugs(items)
    if bad:
        candidates = [m for m in candidates if m.get("slug") not in bad]
    log(f"scan: {len(candidates)} candidates, need {need} buy orders")
    last_poll = time.time()
    for market in candidates:
        if open_buy_count(state) >= MAX_ORDERS:
            break
        if time.time() < float(state.get("balance_exhausted_until") or 0):
            break
        if time.time() - last_poll > 60:
            # Placement rounds can run 10+ minutes; keep fill detection
            # (and sell hanging) timely instead of blocking on replenish.
            last_poll = time.time()
            poll_orders(trader, state)
        placed = place_market_orders(
            trader, state, market,
            exempt_depth=market.get("slug") in seen)
        log(f"{market.get('question')} -> {placed} buy orders "
            f"(reserved ${reserved_usdc(state):.2f})")


# -- fill / expiry management ---------------------------------------------------

def sellable_shares(shares: float) -> float:
    """Floor to 2 decimals: fills arrive as e.g. 33.999999 after fees, and
    selling the nominal 34 exceeds the token balance and is rejected."""
    import math
    return math.floor(shares * 100) / 100


def place_sell(trader: LotteryTrader, state: dict, token: str, pos: dict) -> bool:
    shares = sellable_shares(pos["shares"])
    if shares < 5 or pos.get("sell_order_id") or pos.get("legacy"):
        return False
    try:
        book = fetch_book(trader.http, token)
        _, best_ask, _ = best_prices(book)
    except Exception:
        best_ask = None
    price = 0.94 if "become-ufc-champion" in (pos.get("slug") or "") \
        else dynamic_sell_price(best_ask)
    try:
        resp = trader.place_gtc(token, "SELL", price, shares,
                                is_position=pos["is_position"],
                                neg_risk=pos["neg_risk"],
                                tick_size=pos["tick_size"])
    except Exception as exc:
        append_ledger({"ts": now_iso(), "action": "error", "slug": pos["slug"],
                       "error": f"sell place: {exc}"})
        log(f"sell place failed {pos['slug']}: {exc}")
        pos["sell_retry_after"] = time.time() + 300
        save_state(state)
        return False
    pos["sell_order_id"] = resp["order_id"]
    state["orders"][resp["order_id"]] = {
        "slug": pos["slug"], "title": pos["title"], "outcome": pos["outcome"],
        "outcome_index": pos["outcome_index"], "token_id": token,
        "side": "SELL", "price": price, "shares": shares,
        "filled": 0.0, "status": "open", "end_date": pos["end_date"],
        "is_position": pos["is_position"], "neg_risk": pos["neg_risk"],
        "tick_size": pos["tick_size"], "placed_at": now_iso()}
    append_ledger({"ts": now_iso(), "action": "sell_placed", "slug": pos["slug"],
                   "title": pos["title"], "outcome": pos["outcome"],
                   "price": price, "shares": shares,
                   "order_id": resp["order_id"]})
    log(f"sell hung {pos['title']} {pos['outcome']} {shares:g} @ {price}")
    save_state(state)
    return True


def handle_buy_fill(trader: LotteryTrader, state: dict, order_id: str,
                    order: dict, filled: float) -> None:
    # Cancel any unfilled remainder, then re-read the final matched size
    # (the remainder may fill in the race before the cancel lands).
    if filled < order["shares"]:
        trader.cancel(order_id)
        resp = trader.get_order(order_id)
        matched = float((resp or {}).get("size_matched") or 0)
        if matched > filled:
            filled = matched
    order["filled"] = filled
    append_ledger({"ts": now_iso(), "action": "buy_filled", "slug": order["slug"],
                   "title": order["title"], "outcome": order["outcome"],
                   "price": order["price"], "filled_shares": filled,
                   "order_id": order_id})
    log(f"BUY FILLED {order['title']} {order['outcome']} {filled:g} @ {order['price']}")
    order["status"] = "filled"
    also_filled = []
    for other_id, other in list(state["orders"].items()):
        if other_id != order_id and other["status"] == "open" and other["side"] == "BUY":
            trader.cancel(other_id)
            # Re-check matched size until stable: a fill landing around
            # the cancel confirmation must not be missed.
            matched = -1.0
            readings = []
            stable = False
            for _ in range(5):
                resp = trader.get_order(other_id)
                cur = float((resp or {}).get("size_matched") or 0)
                readings.append(cur)
                if cur == matched:
                    stable = True
                    break
                matched = cur
                time.sleep(1)
            if not stable:
                state["paused"] = True
                append_ledger({"ts": now_iso(), "action": "error",
                               "slug": other["slug"], "title": other["title"],
                               "outcome": other["outcome"], "order_id": other_id,
                               "error": f"matched size never stable after cancel: {readings}; lottery paused"})
                log(f"PAUSED matched unstable {other_id} readings={readings}")
                save_state(state)
            if matched > other.get("filled", 0.0):
                also_filled.append((other_id, other, matched))
            else:
                other["status"] = "cancelled"
    token = order["token_id"]
    pos = state["positions"].setdefault(token, {
        "slug": order["slug"], "title": order["title"],
        "outcome": order["outcome"], "outcome_index": order["outcome_index"],
        "shares": 0.0, "avg_cost": order["price"], "end_date": order["end_date"],
        "is_position": order["is_position"], "neg_risk": order["neg_risk"],
        "tick_size": order["tick_size"], "sell_order_id": None,
        "filled_at": now_iso()})
    total = pos["shares"] + filled
    pos["avg_cost"] = (pos["shares"] * pos["avg_cost"]
                       + filled * order["price"]) / total
    pos["shares"] = total
    save_state(state)
    place_sell(trader, state, token, pos)
    for other_id, other, matched in also_filled:
        if other["status"] == "open":
            handle_buy_fill(trader, state, other_id, other, matched)


def handle_sell_fill(trader: LotteryTrader, state: dict, order_id: str,
                     order: dict, filled: float) -> None:
    # Cancel any unfilled remainder so the retry logic hanging a fresh
    # sell for the remaining shares cannot double up on the exchange.
    if filled < order["shares"]:
        trader.cancel(order_id)
        resp = trader.get_order(order_id)
        matched = float((resp or {}).get("size_matched") or 0)
        if matched > filled:
            filled = matched
    order["filled"] = filled
    order["status"] = "filled"
    pos = state["positions"].get(order["token_id"])
    avg_cost = pos["avg_cost"] if pos else BUY_PRICE
    pnl = filled * (order["price"] - avg_cost)
    add_realized(state, pnl)
    append_ledger({"ts": now_iso(), "action": "sell_filled", "slug": order["slug"],
                   "title": order["title"], "outcome": order["outcome"],
                   "price": order["price"], "filled_shares": filled,
                   "avg_cost": avg_cost, "est_pnl": round(pnl, 4),
                   "order_id": order_id})
    log(f"SELL FILLED {order['title']} {order['outcome']} {filled:g} "
        f"@ {order['price']} pnl ${pnl:.2f}")
    if pos:
        pos["shares"] = round(pos["shares"] - filled, 4)
        pos["sell_order_id"] = None
        if pos["shares"] <= 0:
            del state["positions"][order["token_id"]]
            state.pop("freeze_until_roundtrip", None)
    save_state(state)


def buy_expired(order: dict, now: datetime) -> bool:
    placed = parse_dt(order.get("placed_at"))
    return placed is not None and (now - placed).total_seconds() > BUY_TTL_MINUTES * 60


def poll_orders(trader: LotteryTrader, state: dict) -> None:
    now = datetime.now(timezone.utc)
    # Cancel resting buys on sides the tightened selection no longer hangs,
    # buys on games that are today/past (in-play adverse-fill risk), and
    # non-main alternate total lines.
    bad_totals = non_main_total_slugs(
        [(o["slug"], o["title"]) for o in state["orders"].values()
         if o["status"] == "open" and o["side"] == "BUY"])
    # Mirrored tmills markets are exempt: exact replication beats our
    # main-line heuristic (he fills alternate lines too).
    bad_totals -= set(state.get("target_slugs", []))
    for order_id, order in list(state["orders"].items()):
        if (order["status"] == "open" and order["side"] == "BUY"
                and (not side_ok(order["title"], order["outcome"], order.get("slug") or "")
                     or game_too_soon(order.get("slug") or "", now)
                     or order["slug"] in bad_totals
                     or order["price"] != assigned_price(order["slug"], order["outcome"])
                     or order["shares"] != assigned_shares(order["slug"], order["outcome"]))):
            resp = trader.get_order(order_id)
            matched = float((resp or {}).get("size_matched") or 0)
            if matched > order.get("filled", 0.0):
                handle_buy_fill(trader, state, order_id, order, matched)
                continue
            trader.cancel(order_id)
            order["status"] = "cancelled"
            append_ledger({"ts": now_iso(), "action": "cancelled_adverse_side",
                           "slug": order["slug"], "title": order["title"],
                           "outcome": order["outcome"], "order_id": order_id})
            log(f"cancelled adverse side {order['title']} {order['outcome']}")
            save_state(state)
    live = trader.open_orders()
    for order_id, order in list(state["orders"].items()):
        if order["status"] != "open":
            continue
        end = parse_dt(order.get("end_date"))
        expiring = end is not None and now > end - timedelta(
            hours=CANCEL_BEFORE_END_HOURS)
        if live is not None and order_id in live:
            resp = live[order_id]
        elif live is not None and not expiring:
            # Missing from open orders: filled/cancelled/expired. One
            # individual lookup to learn the matched size.
            resp = trader.get_order(order_id)
            if resp is None:
                continue
        elif live is not None:
            resp = None
        else:
            resp = trader.get_order(order_id)
        filled = order.get("filled", 0.0)
        status = ""
        if resp:
            matched = resp.get("size_matched", resp.get("sizeMatched"))
            if matched is not None:
                filled = float(matched)
            status = str(resp.get("status") or "").lower()
        if filled > order.get("filled", 0.0):
            if order["side"] == "BUY":
                handle_buy_fill(trader, state, order_id, order, filled)
            else:
                handle_sell_fill(trader, state, order_id, order, filled)
            continue
        if status in ("canceled", "cancelled", "expired"):
            order["status"] = "cancelled"
            append_ledger({"ts": now_iso(), "action": "order_dead",
                           "slug": order["slug"], "side": order["side"],
                           "order_id": order_id, "status": status})
            save_state(state)
            continue
        if expiring:
            trader.cancel(order_id)
            order["status"] = "cancelled"
            append_ledger({"ts": now_iso(), "action": "cancelled_before_end",
                           "slug": order["slug"], "title": order["title"],
                           "outcome": order["outcome"], "side": order["side"],
                           "order_id": order_id})
            if order["side"] == "SELL":
                pos = state["positions"].get(order["token_id"])
                if pos:
                    pos["sell_order_id"] = None
            save_state(state)
    # Retry hanging sells for positions whose sell placement failed earlier.
    for token, pos in list(state["positions"].items()):
        if pos.get("sell_order_id"):
            continue
        if time.time() < float(pos.get("sell_retry_after") or 0):
            continue
        end = parse_dt(pos.get("end_date"))
        if end is not None and now > end - timedelta(
                hours=CANCEL_BEFORE_END_HOURS):
            continue
        place_sell(trader, state, token, pos)


def adverse_book_check(trader: LotteryTrader, state: dict) -> None:
    buys = [(oid, o) for oid, o in state["orders"].items()
            if o["status"] == "open" and o["side"] == "BUY"]
    if not buys:
        return

    def ask_of(item):
        oid, order = item
        try:
            book = fetch_book(trader.http, order["token_id"])
            _, ask, _ = best_prices(book)
            return oid, ask
        except Exception:
            return oid, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        for oid, ask in pool.map(ask_of, buys):
            order = state["orders"][oid]
            if ask is not None and ask <= order["price"] + 0.04:
                trader.cancel(oid)
                order["status"] = "cancelled"
                append_ledger({"ts": now_iso(), "action": "cancelled_adverse_book",
                               "slug": order["slug"], "title": order["title"],
                               "outcome": order["outcome"], "ask": ask,
                               "order_id": oid})
                log(f"cancelled adverse {order['title']} {order['outcome']} ask={ask}")
                save_state(state)


def settle_check(http: Http, state: dict) -> None:
    for token, pos in list(state["positions"].items()):
        try:
            payload = http.get_json(f"{GAMMA_API}/markets", {"slug": pos["slug"]})
            market = payload[0] if isinstance(payload, list) and payload else {}
            if not market:
                payload = http.get_json(f"{GAMMA_API}/markets",
                                        {"slug": pos["slug"], "closed": "true"})
                market = payload[0] if isinstance(payload, list) and payload else {}
        except Exception:
            continue
        if not market.get("closed"):
            continue
        prices = parse_list(market.get("outcomePrices"))
        idx = pos.get("outcome_index")
        if not (isinstance(idx, int) and idx < len(prices)):
            continue
        payout = float(prices[idx])
        pnl = pos["shares"] * (payout - pos["avg_cost"])
        add_realized(state, pnl)
        append_ledger({"ts": now_iso(), "action": "settled", "slug": pos["slug"],
                       "title": pos["title"], "outcome": pos["outcome"],
                       "shares": pos["shares"], "avg_cost": pos["avg_cost"],
                       "payout": payout, "est_pnl": round(pnl, 4)})
        log(f"settled {pos['title']} {pos['outcome']} payout {payout} pnl ${pnl:.2f}")
        sell_oid = pos.get("sell_order_id")
        if sell_oid and sell_oid in state["orders"]:
            state["orders"][sell_oid]["status"] = "cancelled"
        del state["positions"][token]
        save_state(state)


def main() -> int:
    once = "--once" in sys.argv
    http = Http()
    trader = LotteryTrader(http)
    state = load_state()
    open_orders = sum(1 for o in state["orders"].values() if o["status"] == "open")
    log(f"start: {open_orders} open orders, {len(active_slugs(state))} markets, "
        f"reserved ${reserved_usdc(state):.2f}, "
        f"{len(state['positions'])} positions")
    last_scan = 0.0
    last_book = 0.0
    last_mirror = time.time()
    while True:
        try:
            poll_orders(trader, state)
            reason = None if state.get("paused") else guardrail_reason(state)
            if reason:
                state["paused"] = {"reason": reason, "ts": now_iso()}
                for order_id, order in list(state["orders"].items()):
                    if order["status"] == "open" and order["side"] == "BUY":
                        trader.cancel(order_id)
                        order["status"] = "cancelled"
                save_state(state)
                append_ledger({"ts": now_iso(), "action": "error",
                               "error": f"lottery paused: {reason}"})
                log(f"PAUSED: {reason}; all open buys cancelled")
            if time.time() - last_book > BOOK_CHECK_SECONDS:
                last_book = time.time()
                adverse_book_check(trader, state)
                settle_check(http, state)
            if time.time() - last_scan > SCAN_SECONDS:
                last_scan = time.time()
                last_mirror = time.time()
                replenish(trader, state)
            elif time.time() - last_mirror > MIRROR_SECONDS:
                last_mirror = time.time()
                replenish(trader, state, mirror_only=True)
        except Exception as exc:
            log(f"loop error: {type(exc).__name__}: {exc}")
        if once:
            return 0
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
