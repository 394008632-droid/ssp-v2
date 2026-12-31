#!/usr/bin/env python3
"""Read-only sports shadow measurement after 2026-12-31 slimming.

Retained: strict soccer home 0.35-0.65 fresh sim, NBA Pinnacle relative-value
sim, H1 Under, and CLV/sharp measurement. Soccer A/B, NBA reverse-away and
old NBA model registration are stopped; historical ledgers remain untouched.

Approved 2026-12-29 (sports audit order). Hard boundaries:
- NEVER places orders, never touches live config/guardrails/sizing.
- Only reads existing signal ledgers + public Polymarket book (via tunnel)
  and, if a free-tier key is already present in .env, The Odds API.
- Append-only event logs; state.json is a derived registry/counter cache.

Outputs (all under repo root):
  clv/clv_log.jsonl          signal_registered / snapshot / fill_status / settlement events
  clv/state.json             registry, coverage, CLV summaries, counters
  soccer_ab/ab_log.jsonl     A/B selection + settlement events (flat10 bookkeeping)
  soccer_ab/state.json       counters + judgement lines (50 preliminary / 100 formal)
  sharp/sharp_log.jsonl      NBA sharp-anchor observations (or blocked_no_key status)
  sharp/state.json           match rate / latency / ask-sharp_fair vs CLV fields summary
  under_h1/under_h1_log.jsonl  H1 events: game_discovered / t30_record / t5_snapshot /
                             missing / settlement (NBA main-total Under, unconditional)
  under_h1/state.json        registry + qualified/all summaries + judgement lines

H1 (approved 2026-12-29 21:15 CST, Ronaldinfung reverse-engineering report):
every NBA game, record the main total line Under book 35-25m before tipoff
(first successful record in window; missed window = missing, never backfilled),
plus a t_5 snapshot (7-3m) as closing proxy for CLV. Qualified = t30 ask<=0.55;
ask>0.55 still recorded as ineligible control. Flat-10 theoretical PnL at t30 ask
after Gamma settlement. Judge at 50 settled (preliminary) / 100 (formal),
qualified-group ROI and CLV together; no live promotion below the gate.

CLV definition: clv_signal = mid(t_5) - signal_ask; clv_fill = mid(t_5) - fill_price.
Snapshot windows (actual fetch ts recorded; never backfilled with post-kickoff prices):
  t_signal  from ledger/market_log at signal time
  t_30      kickoff-35m .. kickoff-25m
  t_5       kickoff-7m  .. kickoff-3m   (primary CLV)
  t_0       kickoff-2m  .. kickoff+2m   (secondary)
Missed windows are recorded as missing with reason; coverage is a quality metric.

Soccer A/B honesty note: A = raw (unshrunk) probability reconstructed exactly by
inverting k=0.25 shrinkage from the B pipeline's recorded model_prob/market_prob.
The BSD stats input that B consumed cannot be removed from that reconstruction,
so A is labelled `raw_edge_reconstruction_bsd_input_not_removed`. A pure no-BSD
A arm would need a second LLM loop (extra model spend) and was NOT started.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
PROXY = "socks5h://127.0.0.1:1080"
CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"
ODDS_API = "https://api.the-odds-api.com/v4/sports/basketball_nba/odds"

LINES = {"soccer": "signals"}  # stopped lines get no new CLV registrations
SLIM_CUTOFF = datetime(2026, 12, 31, 8, 7, 26, tzinfo=UTC)  # user approval 16:07 CST
SOCCER_FRESH_BAND = (0.35, 0.65)
SOCCER_FRESH_FLAT_SHARES = 5.0
NBA_RV_DISCOUNT = 0.015
NBA_RV_FLAT_SHARES = 5.0
NBA_RV_TRIGGER_MINUTES = 90.0
NBA_RV_SLATE_HORIZON_H = 8.0
WINDOWS = {  # name: (minutes_before_start, minutes_before_end) inclusive-ish
    "t_30": (35.0, 25.0),
    "t_5": (7.0, 3.0),
    "t_0": (2.0, -2.0),
}
SHRINKAGE_K = 0.25
AB_BAND = (0.35, 0.65)
AB_FLAT_SHARES = 10.0
JUDGE_PRELIMINARY = 50
JUDGE_FORMAL = 100
# H1 NBA main-total Under shadow
H1_T30_WINDOW = (35.0, 25.0)   # minutes before tipoff
H1_T5_WINDOW = (7.0, 3.0)
H1_QUALIFIED_ASK = 0.55
H1_FLAT_SHARES = 10.0
H1_DISCOVERY_INTERVAL_S = 600.0
H1_DISCOVERY_HORIZON_H = 48.0
H1_SETTLE_AFTER_H = 3.0
NBA_GAME_SLUG = re.compile(r"^nba-[a-z]{3}-[a-z]{3}-\d{4}-\d{2}-\d{2}$")


def now_utc() -> datetime:
    return datetime.now(UTC)


def parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_state(path: Path, default: dict) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return json.loads(json.dumps(default))


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------- fill status
def derive_fill_status(order: dict | None, kickoff: datetime | None,
                       at: datetime) -> dict:
    """Map a live_orders row to the audit fill-status vocabulary."""
    if order is None:
        return {"fill_status": "sim_only", "fill_price": None}
    if order.get("convert_blocked_reason"):
        return {"fill_status": "convert_blocked",
                "convert_blocked_reason": order["convert_blocked_reason"],
                "fill_price": None}
    if order.get("blocked_reason"):
        return {"fill_status": "blocked",
                "blocked_reason": order["blocked_reason"], "fill_price": None}
    filled = order.get("filled_shares")
    if order.get("converted_from_order_id"):
        return {"fill_status": "converted",
                "fill_price": order.get("limit_price"), "filled_shares": filled}
    if filled and float(filled) > 0:
        # maker fill price = limit_price (resting price); venue-verified upstream
        return {"fill_status": "filled", "fill_price": order.get("limit_price"),
                "filled_shares": filled}
    if order.get("order_id"):
        if kickoff and at >= kickoff:
            return {"fill_status": "unfilled", "fill_price": None,
                    "filled_shares": filled}
        return {"fill_status": "pending", "fill_price": None}
    return {"fill_status": "sim_only", "fill_price": None}


# ---------------------------------------------------------------- book fetch
def fetch_book(token_id: str, client: Any) -> dict:
    resp = client.get(f"{CLOB}/book", params={"token_id": token_id}, timeout=10)
    resp.raise_for_status()
    book = resp.json()
    bids = [(float(x["price"]), float(x.get("size", 0))) for x in book.get("bids", [])]
    asks = [(float(x["price"]), float(x.get("size", 0))) for x in book.get("asks", [])]
    if not bids or not asks:
        raise ValueError(f"incomplete book bids={len(bids)} asks={len(asks)}")
    bid, bid_size = max(bids)
    ask, ask_size = min(asks)
    return {"bid": bid, "ask": ask, "mid": round((bid + ask) / 2, 6),
            "bid_size": bid_size, "ask_size": ask_size, "source": "clob_book"}


def _loads_maybe(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def resolve_token(line: str, pred: dict, client: Any) -> str | None:
    """Best-effort Gamma resolution when live_orders has no token_id."""
    slug = pred.get("slug")
    if not slug:
        return None
    resp = client.get(f"{GAMMA}/events", params={"slug": slug}, timeout=10)
    resp.raise_for_status()
    events = resp.json()
    if not events:
        return None
    markets = events[0].get("markets", [])
    side = pred.get("side")
    match = str(pred.get("match", ""))
    teams = [t.strip() for t in re.split(r"\s+vs\.?\s+", match) if t.strip()]
    if line.startswith("nba"):
        # one moneyline market; outcomes are team names (away first in title)
        for m in markets:
            outcomes = _loads_maybe(m.get("outcomes"))
            tokens = _loads_maybe(m.get("clobTokenIds"))
            if len(outcomes) == 2 and len(tokens) == 2:
                want = pred.get("away_team") if side == "away" else pred.get("home_team")
                if want and want in outcomes:
                    return str(tokens[outcomes.index(want)])
                # fallback: title order is away vs home for NBA slugs
                return str(tokens[0] if side == "away" else tokens[1])
        return None
    # soccer: one binary market per side; question names the team (or draw)
    home, away = (teams + ["", ""])[:2]
    want = {"home": home, "away": away}.get(side, "")
    for m in markets:
        question = str(m.get("question", "")).lower()
        outcomes = _loads_maybe(m.get("outcomes"))
        tokens = _loads_maybe(m.get("clobTokenIds"))
        if not tokens:
            continue
        if side == "draw" and "draw" in question:
            return str(tokens[0])
        if want and want.lower() in question and "draw" not in question:
            yes_idx = outcomes.index("Yes") if "Yes" in outcomes else 0
            return str(tokens[yes_idx])
    return None


# ---------------------------------------------------------------- soccer A/B
def ab_evaluate(pred: dict) -> dict | None:
    """Return A/B selection for one soccer prediction, or None if out of spec."""
    if pred.get("side") != "home":
        return None
    entry = pred.get("entry_price")
    model = pred.get("model_prob")
    mid = pred.get("market_prob")
    if entry is None or model is None or mid is None:
        return None
    if not (AB_BAND[0] <= float(entry) <= AB_BAND[1]):
        return None
    cost = (float(model) - float(entry)) - float(pred.get("edge") or 0.0)
    raw = mid + (model - mid) / SHRINKAGE_K
    raw = max(0.001, min(0.999, raw))
    return {
        "slug": pred.get("slug"), "match": pred.get("match"), "side": "home",
        "kickoff": pred.get("kickoff"), "made_at": pred.get("made_at"),
        "entry_ask": entry, "flat_shares": AB_FLAT_SHARES,
        "A": {"prob": round(raw, 6), "edge": round(raw - entry - cost, 6),
              "selected": (raw - entry - cost) > 0,
              "basis": "raw_edge_reconstruction_bsd_input_not_removed"},
        "B": {"prob": model, "edge": pred.get("edge"),
              "selected": float(pred.get("edge") or 0) > 0,
              "basis": "shrunk_k0.25_bsd"},
        "stats_source": pred.get("stats_source", ""),
    }


def flat_pnl(entry: float, won: bool, shares: float = AB_FLAT_SHARES) -> float:
    return round(shares * ((1.0 - entry) if won else -entry), 4)


# ---------------------------------------------------------------- sharp anchor
def devig_two_way(odds_a: float, odds_b: float) -> tuple[float, float]:
    ia, ib = 1.0 / odds_a, 1.0 / odds_b
    return ia / (ia + ib), ib / (ia + ib)


NBA_ALIASES = {
    "la clippers": "los angeles clippers", "la lakers": "los angeles lakers",
    "ny knicks": "new york knicks", "gs warriors": "golden state warriors",
    # nickname-only names used in SSP ledgers -> Odds API full names
    "hawks": "atlanta hawks", "celtics": "boston celtics", "nets": "brooklyn nets",
    "hornets": "charlotte hornets", "bulls": "chicago bulls",
    "cavaliers": "cleveland cavaliers", "mavericks": "dallas mavericks",
    "nuggets": "denver nuggets", "pistons": "detroit pistons",
    "warriors": "golden state warriors", "rockets": "houston rockets",
    "pacers": "indiana pacers", "clippers": "los angeles clippers",
    "lakers": "los angeles lakers", "grizzlies": "memphis grizzlies",
    "heat": "miami heat", "bucks": "milwaukee bucks",
    "timberwolves": "minnesota timberwolves", "pelicans": "new orleans pelicans",
    "knicks": "new york knicks", "thunder": "oklahoma city thunder",
    "magic": "orlando magic", "sixers": "philadelphia 76ers",
    "76ers": "philadelphia 76ers", "suns": "phoenix suns",
    "trail blazers": "portland trail blazers", "blazers": "portland trail blazers",
    "kings": "sacramento kings", "spurs": "san antonio spurs",
    "raptors": "toronto raptors", "jazz": "utah jazz", "wizards": "washington wizards",
}


def norm_team(name: str) -> str:
    n = re.sub(r"[^a-z ]", "", str(name).lower()).strip()
    n = re.sub(r"\s+", " ", n)
    return NBA_ALIASES.get(n, n)


def match_sharp_event(pred: dict, events: list[dict]) -> dict | None:
    """Match an NBA prediction to an Odds-API event; return fair probs or None."""
    away = norm_team(pred.get("away_team") or str(pred.get("match", "")).split(" vs")[0])
    home = norm_team(pred.get("home_team") or str(pred.get("match", "")).split("vs ")[-1])
    for ev in events:
        if norm_team(ev.get("away_team", "")) != away:
            continue
        if norm_team(ev.get("home_team", "")) != home:
            continue
        for book in ev.get("bookmakers", []):
            if book.get("key") != "pinnacle":
                continue
            for market in book.get("markets", []):
                if market.get("key") != "h2h":
                    continue
                prices = {norm_team(o["name"]): float(o["price"])
                          for o in market.get("outcomes", [])}
                if away in prices and home in prices:
                    fair_away, fair_home = devig_two_way(prices[away], prices[home])
                    return {"sharp_fair_away": round(fair_away, 6),
                            "sharp_fair_home": round(fair_home, 6),
                            "bookmaker": "pinnacle",
                            "bookmaker_last_update": book.get("last_update"),
                            "event_id": ev.get("id"),
                            "commence_time": ev.get("commence_time")}
    return None


def odds_api_key(root: Path = ROOT) -> str | None:
    key = os.environ.get("ODDS_API_KEY") or os.environ.get("THE_ODDS_API_KEY")
    if key:
        return key
    env = root / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\s*(?:ODDS_API_KEY|THE_ODDS_API_KEY)\s*=\s*(.+)\s*$", line)
            if m and m.group(1).strip().strip('"\''):
                return m.group(1).strip().strip('"\'')
    return None


# ---------------------------------------------------------------- H1 Under
def pick_main_total(markets: list[dict]) -> dict | None:
    """Main full-game total = sportsMarketType 'totals' whose Under price is
    closest to 0.50 (ties: higher volume). Alternate lines sit further out."""
    best = None
    for m in markets or []:
        if m.get("sportsMarketType") != "totals":
            continue
        outcomes = _loads_maybe(m.get("outcomes"))
        prices = _loads_maybe(m.get("outcomePrices"))
        tokens = _loads_maybe(m.get("clobTokenIds"))
        if "Under" not in outcomes or len(prices) != len(outcomes) \
                or len(tokens) != len(outcomes):
            continue
        idx = outcomes.index("Under")
        try:
            under_price = float(prices[idx])
            line = float(m["line"]) if m.get("line") is not None else None
        except (TypeError, ValueError):
            continue
        if line is None:
            continue
        cand = {"market_slug": m.get("slug"), "line": line,
                "under_token_id": str(tokens[idx]),
                "under_gamma_price": under_price,
                "volume": float(m.get("volumeNum") or 0)}
        key = (abs(under_price - 0.5), -cand["volume"])
        if best is None or key < best[0]:
            best = (key, cand)
    return best[1] if best else None


def parse_total_settlement(market: dict) -> dict | None:
    """Gamma market -> {outcome: under_won|over_won|void} or None if unresolved."""
    if not market.get("closed"):
        return None
    outcomes = _loads_maybe(market.get("outcomes"))
    prices = _loads_maybe(market.get("outcomePrices"))
    if "Under" not in outcomes or len(prices) != len(outcomes):
        return None
    try:
        under = float(prices[outcomes.index("Under")])
        over = float(prices[outcomes.index("Over")]) if "Over" in outcomes else 1 - under
    except (TypeError, ValueError):
        return None
    if under >= 0.99:
        return {"outcome": "under_won", "under_won": True}
    if over >= 0.99:
        return {"outcome": "over_won", "under_won": False}
    if abs(under - 0.5) < 0.01 and abs(over - 0.5) < 0.01:
        return {"outcome": "void", "under_won": None}
    return None  # closed but not cleanly resolved yet; retry later


# ---------------------------------------------------------------- main cycle
class Shadow:
    def __init__(self, root: Path = ROOT, client: Any = None):
        self.root = root
        self._client = client
        self.clv_log = root / "clv" / "clv_log.jsonl"
        self.clv_state_path = root / "clv" / "state.json"
        self.ab_log = root / "soccer_ab" / "ab_log.jsonl"
        self.ab_state_path = root / "soccer_ab" / "state.json"
        self.sharp_log = root / "sharp" / "sharp_log.jsonl"
        self.sharp_state_path = root / "sharp" / "state.json"
        self.state = load_state(self.clv_state_path, {
            "started_at": iso(now_utc()), "signals": {}, "coverage": {},
            "note": "read-only CLV recorder; no orders; see sports_shadow.py header"})
        self.ab_state = load_state(self.ab_state_path, {
            "started_at": self.state["started_at"], "counted": {},
            "judgement_lines": {
                "preliminary_settled_per_group": JUDGE_PRELIMINARY,
                "formal_settled_per_group": JUDGE_FORMAL,
                "restore_live_gate": "winner 100 settled, avg clv_signal>=+0.01, "
                "95% CI low>-0.005, ROI>0, Brier<=entry price; flat 5sh only",
                "stop_line": "either group 50 settled avg CLV<-0.01 or ROI<-20% -> stop group"},
            "caveat": "A arm is raw-edge reconstruction; BSD input not removed "
                      "(pure no-BSD arm needs a second LLM loop, not started)"})
        self.sharp_state = load_state(self.sharp_state_path, {
            "started_at": self.state["started_at"], "status": "not_checked",
            "observations": 0, "matched": 0, "seen": {}})
        self.soccer_fresh_log = root / "soccer_home_midband_v2" / "log.jsonl"
        self.soccer_fresh_state_path = root / "soccer_home_midband_v2" / "state.json"
        self.soccer_fresh_state = load_state(self.soccer_fresh_state_path, {
            "started_at": iso(SLIM_CUTOFF), "samples": {}, "summary": {},
            "spec": {"sides": ["home", "draw"], "draw_min_confidence": "high", "config_source": "40a699df early soccer, log_only", "entry_band": list(SOCCER_FRESH_BAND),
                     "flat_shares": SOCCER_FRESH_FLAT_SHARES, "live": False,
                     "fresh_from": iso(SLIM_CUTOFF),
                     "judgement": "50 settled; ROI>0, avg CLV>=0 and Brier(model)<Brier(entry) jointly"},
            "status": "active"})
        self.nba_rv_log = root / "nba_relative_value_v2" / "log.jsonl"
        self.nba_rv_state_path = root / "nba_relative_value_v2" / "state.json"
        self.nba_rv_state = load_state(self.nba_rv_state_path, {
            "started_at": iso(SLIM_CUTOFF), "evaluations": {}, "candidates": {},
            "odds_fetches": {}, "credits_remaining": None, "summary": {},
            "spec": {"anchor": "Pinnacle h2h devigged fair", "discount_min": NBA_RV_DISCOUNT,
                     "rule": "candidate iff Polymarket ask <= sharp_fair-0.015; max one candidate/game",
                     "flat_shares": NBA_RV_FLAT_SHARES, "live": False, "llm": "not used",
                     "odds_batching": "one Odds API request per NBA slate date, cached; evaluates all games in slate",
                     "judgement": "50 settled candidates; ROI>0, avg CLV>=0 and Brier(sharp)<Brier(entry) jointly",
                     "credit_constraint": "about 15 credits at start; one batch/date may exhaust credits before 50 candidates, then pause rather than fabricate samples"},
            "status": "active"})
        self.h1_log = root / "under_h1" / "under_h1_log.jsonl"
        self.h1_state_path = root / "under_h1" / "state.json"
        self.h1_state = load_state(self.h1_state_path, {
            "started_at": iso(now_utc()), "games": {},
            "last_discovery_at": None, "summary": {},
            "spec": {
                "hypothesis": "Polymarket NBA main-total Under systematically "
                              "underpriced; unconditional Under 35-25m pre-tip, "
                              "qualified ask<=0.55 (Ronaldinfung reverse report "
                              "2026-12-29, user approved 21:15 CST)",
                "t30_window_min_before_tip": list(H1_T30_WINDOW),
                "t5_window_min_before_tip": list(H1_T5_WINDOW),
                "qualified_ask_max": H1_QUALIFIED_ASK,
                "flat_shares": H1_FLAT_SHARES,
                "main_line": "full-game totals market with Under price closest "
                             "to 0.50 (ties: higher volume)",
                "read_only": True},
            "judgement_lines": {
                "preliminary_settled": JUDGE_PRELIMINARY,
                "formal_settled": JUDGE_FORMAL,
                "gate": "qualified group ROI>0 AND avg CLV (t5 mid - t30 ask) "
                        ">=0 at 100 settled before any live discussion; "
                        "50 settled preliminary read only",
                "stop_line": "qualified ROI<-10% or avg CLV<-0.01 at 50 settled "
                             "-> H1 rejected, keep recording only if user says so"}})

    @property
    def client(self):
        if self._client is None:
            import httpx
            self._client = httpx.Client(proxy=PROXY, timeout=10, trust_env=False)
        return self._client

    def save_all(self):
        self.state["updated_at"] = iso(now_utc())
        self._summarize_clv()
        save_state(self.clv_state_path, self.state)
        save_state(self.ab_state_path, self.ab_state)
        save_state(self.sharp_state_path, self.sharp_state)
        self.ab_state["status"] = "stopped_2026-12-31_slimming"
        save_state(self.ab_state_path, self.ab_state)
        self._soccer_fresh_summarize()
        self.soccer_fresh_state["spec"] = {
            "sides": ["home", "draw"], "draw_min_confidence": "high",
            "entry_band": list(SOCCER_FRESH_BAND),
            "flat_shares": SOCCER_FRESH_FLAT_SHARES, "live": False,
            "fresh_from": iso(SLIM_CUTOFF),
            "config_source": "40a699df early soccer signal config, log_only; real injury/BSD stats feeds off",
            "judgement": "50 settled; ROI>0, avg CLV>=0 and Brier(model)<Brier(entry) jointly"}
        self.soccer_fresh_state["updated_at"] = iso(now_utc())
        save_state(self.soccer_fresh_state_path, self.soccer_fresh_state)
        self._nba_rv_summarize()
        self.nba_rv_state["updated_at"] = iso(now_utc())
        save_state(self.nba_rv_state_path, self.nba_rv_state)
        self.h1_state["updated_at"] = iso(now_utc())
        self._h1_summarize()
        save_state(self.h1_state_path, self.h1_state)

    # -- registration ---------------------------------------------------
    def scan_signals(self, at: datetime) -> list[dict]:
        started = parse_ts(self.state["started_at"]) or at
        new = []
        for line, dirname in LINES.items():
            preds = read_jsonl(self.root / dirname / "predictions.jsonl")
            orders = read_jsonl(self.root / dirname / "live_orders.jsonl")
            order_by = {(o.get("slug"), o.get("side")): o for o in orders}
            for pred in preds:
                kickoff = parse_ts(pred.get("kickoff"))
                made = parse_ts(pred.get("made_at"))
                if kickoff is None or made is None or made < SLIM_CUTOFF:
                    continue
                side = pred.get("side")
                if side not in {"home", "draw"} or not (
                        SOCCER_FRESH_BAND[0] <= float(pred.get("entry_price") or 0)
                        <= SOCCER_FRESH_BAND[1]):
                    continue
                if side == "draw" and pred.get("confidence") != "high":
                    continue
                # register future/in-flight signals only; a kickoff already
                # past at first sight can never yield honest CLV snapshots
                if kickoff < at and made < started:
                    continue
                key = f"{line}|{pred.get('slug')}|{pred.get('side')}|{pred.get('made_at')}"
                order = order_by.get((pred.get("slug"), pred.get("side")))
                if key not in self.state["signals"]:
                    entry = pred.get("entry_price")
                    sig = {
                        "line": line, "slug": pred.get("slug"),
                        "match": pred.get("match"), "side": pred.get("side"),
                        "kickoff": pred.get("kickoff"), "made_at": pred.get("made_at"),
                        "signal_ask": entry, "model_prob": pred.get("model_prob"),
                        "edge": pred.get("edge"),
                        "token_id": (order or {}).get("token_id"),
                        "away_team": pred.get("away_team"),
                        "home_team": pred.get("home_team"),
                        "snapshots": {}, "fill": {}, "outcome": pred.get("outcome"),
                        "registered_at": iso(at),
                        "preexisting_inflight": made < started,
                    }
                    # t_signal snapshot from ledger fields
                    mid = pred.get("market_prob")
                    if entry is not None:
                        sig["snapshots"]["t_signal"] = {
                            "bid": round(2 * mid - entry, 6) if mid else None,
                            "ask": entry, "mid": mid, "ts": pred.get("made_at"),
                            "source": "ledger_entry_and_market_prob"}
                    self.state["signals"][key] = sig
                    append_jsonl(self.clv_log, {"record_type": "signal_registered",
                                                "key": key, **sig})
                    new.append(sig)
                sig = self.state["signals"][key]
                if not sig.get("token_id") and order and order.get("token_id"):
                    sig["token_id"] = order["token_id"]
                # fill status transitions (incl. hard-cap blocks)
                fill = derive_fill_status(order, kickoff, at)
                if fill != sig.get("fill"):
                    sig["fill"] = fill
                    append_jsonl(self.clv_log, {
                        "record_type": "fill_status", "key": key, "line": line,
                        "slug": sig["slug"], "side": sig["side"], "ts": iso(at), **fill})
                # settlement
                if pred.get("outcome") and sig.get("outcome") != pred["outcome"]:
                    sig["outcome"] = pred["outcome"]
                    sig["won"] = pred["outcome"] == pred.get("side")
                    append_jsonl(self.clv_log, {
                        "record_type": "settlement", "key": key, "line": line,
                        "slug": sig["slug"], "side": sig["side"],
                        "outcome": pred["outcome"], "won": sig["won"], "ts": iso(at)})
                self._soccer_fresh_count(key, pred)
        return new

    def _ab_count(self, key: str, pred: dict, made: datetime, started: datetime):
        if made < started:  # A/B counting starts at deployment, same window
            return
        ev = ab_evaluate(pred)
        if ev is None:
            return
        counted = self.ab_state["counted"]
        if key not in counted:
            counted[key] = ev
            append_jsonl(self.ab_log, {"record_type": "ab_selection", "key": key, **ev})
        row = counted[key]
        if pred.get("outcome") and "outcome" not in row:
            row["outcome"] = pred["outcome"]
            row["won"] = pred["outcome"] == "home"
            for group in ("A", "B"):
                if row[group]["selected"]:
                    row[group]["flat10_pnl"] = flat_pnl(row["entry_ask"], row["won"])
            append_jsonl(self.ab_log, {"record_type": "ab_settlement", "key": key,
                                       "slug": row["slug"], "outcome": row["outcome"],
                                       "won": row["won"], "A": row["A"], "B": row["B"]})
        self._ab_summarize()

    def _ab_summarize(self):
        summary = {}
        for group in ("A", "B"):
            rows = [r for r in self.ab_state["counted"].values() if r[group]["selected"]]
            settled = [r for r in rows if "outcome" in r]
            pnl = sum(r[group].get("flat10_pnl", 0) for r in settled)
            cost = sum(AB_FLAT_SHARES * r["entry_ask"] for r in settled)
            summary[group] = {
                "selected": len(rows), "settled": len(settled),
                "wins": sum(1 for r in settled if r["won"]),
                "flat10_pnl": round(pnl, 4),
                "roi": round(pnl / cost, 4) if cost else None,
                "preliminary_at": JUDGE_PRELIMINARY, "formal_at": JUDGE_FORMAL}
        overlap = sum(1 for r in self.ab_state["counted"].values()
                      if r["A"]["selected"] and r["B"]["selected"])
        self.ab_state["summary"] = {**summary, "overlap_selected": overlap}


    def _soccer_fresh_count(self, key: str, pred: dict):
        samples = self.soccer_fresh_state["samples"]
        if key not in samples:
            row = {"key": key, "slug": pred.get("slug"), "match": pred.get("match"),
                   "side": "home", "entry_ask": pred.get("entry_price"),
                   "model_prob": pred.get("model_prob"), "market_prob": pred.get("market_prob"),
                   "edge": pred.get("edge"), "made_at": pred.get("made_at"),
                   "kickoff": pred.get("kickoff"), "flat_shares": SOCCER_FRESH_FLAT_SHARES,
                   "live": False, "outcome": None, "won": None, "flat5_pnl": None}
            samples[key] = row
            append_jsonl(self.soccer_fresh_log, {"record_type": "sample_registered", **row})
        row = samples[key]
        if pred.get("outcome") and row.get("outcome") != pred["outcome"]:
            row["outcome"] = pred["outcome"]
            row["won"] = pred["outcome"] == "home"
            row["flat5_pnl"] = flat_pnl(float(row["entry_ask"]), row["won"],
                                        SOCCER_FRESH_FLAT_SHARES)
            append_jsonl(self.soccer_fresh_log, {"record_type": "settlement", **row})

    def _soccer_fresh_summarize(self):
        rows = list(self.soccer_fresh_state["samples"].values())
        settled = [r for r in rows if r.get("won") is not None]
        pnl = sum(r.get("flat5_pnl") or 0 for r in settled)
        cost = sum(SOCCER_FRESH_FLAT_SHARES * float(r["entry_ask"]) for r in settled)
        clvs = []
        for r in rows:
            sig = self.state["signals"].get(r["key"], {})
            if sig.get("clv_signal") is not None:
                clvs.append(sig["clv_signal"])
                r["clv_signal"] = sig["clv_signal"]
        def brier(field):
            vals = [(float(r[field]) - (1.0 if r["won"] else 0.0)) ** 2
                    for r in settled if r.get(field) is not None]
            return round(sum(vals) / len(vals), 6) if vals else None
        self.soccer_fresh_state["summary"] = {
            "registered": len(rows), "settled": len(settled),
            "wins": sum(1 for r in settled if r["won"]),
            "flat5_pnl": round(pnl, 4), "roi": round(pnl / cost, 4) if cost else None,
            "clv_n": len(clvs), "avg_clv": round(sum(clvs) / len(clvs), 6) if clvs else None,
            "brier_model": brier("model_prob"), "brier_entry": brier("entry_ask"),
            "judgement_at_settled": 50}

    # -- NBA Pinnacle relative-value sim ----------------------------------
    def _nba_moneyline(self, slug: str) -> dict | None:
        resp = self.client.get(f"{GAMMA}/events", params={"slug": slug}, timeout=15)
        resp.raise_for_status(); events = resp.json()
        if not events: return None
        for m in events[0].get("markets") or []:
            if m.get("sportsMarketType") == "moneyline" and m.get("slug") == slug:
                outcomes = _loads_maybe(m.get("outcomes")); tokens = _loads_maybe(m.get("clobTokenIds"))
                if len(outcomes) == 2 and len(tokens) == 2:
                    return {"market_slug": slug, "outcomes": outcomes, "tokens": [str(x) for x in tokens]}
        return None

    def nba_rv_cycle(self, at: datetime) -> dict:
        # t5 + settlement for existing candidates (no Odds credits)
        for cand in self.nba_rv_state["candidates"].values():
            tip = parse_ts(cand["tipoff"])
            if tip is None: continue
            mins = (tip - at).total_seconds() / 60
            if cand.get("t5") is None and 3 <= mins <= 7:
                try:
                    cand["t5"] = {**fetch_book(cand["token_id"], self.client), "ts": iso(at)}
                    cand["clv_signal"] = round(cand["t5"]["mid"] - cand["entry_ask"], 6)
                    append_jsonl(self.nba_rv_log, {"record_type": "t5_snapshot", **cand})
                except Exception as exc:
                    cand["t5_last_error"] = f"{type(exc).__name__}: {exc}"[:200]
            if cand.get("settlement") is None and at >= tip + timedelta(hours=3):
                try:
                    resp = self.client.get(f"{GAMMA}/markets", params={"slug": cand["slug"], "closed": "true"}, timeout=15)
                    resp.raise_for_status(); rows = resp.json()
                    if rows:
                        outcomes = _loads_maybe(rows[0].get("outcomes")); prices = _loads_maybe(rows[0].get("outcomePrices"))
                        if cand["team"] in outcomes and len(prices) == len(outcomes):
                            price = float(prices[outcomes.index(cand["team"])])
                            won = True if price >= 0.99 else False if price <= 0.01 else None
                            if won is not None or abs(price - 0.5) < 0.01:
                                cand["settlement"] = {"won": won, "void": won is None, "ts": iso(at),
                                    "flat5_pnl": 0.0 if won is None else flat_pnl(cand["entry_ask"], won, NBA_RV_FLAT_SHARES)}
                                append_jsonl(self.nba_rv_log, {"record_type": "settlement", **cand})
                except Exception as exc:
                    cand["settlement_last_error"] = f"{type(exc).__name__}: {exc}"[:200]
        games = []
        for g in self.h1_state["games"].values():
            tip = parse_ts(g.get("tipoff"))
            if tip and g["slug"] not in self.nba_rv_state["evaluations"] and tip > at:
                games.append((tip, g))
        games.sort(key=lambda x: x[0])
        if not games or (games[0][0] - at).total_seconds() / 60 > NBA_RV_TRIGGER_MINUTES:
            self.nba_rv_state["status"] = "waiting_for_slate_window"
            return {"status": self.nba_rv_state["status"], "evaluated": 0, "candidates": 0}
        slate_date = games[0][1]["slug"][-10:]
        fetch = self.nba_rv_state["odds_fetches"].get(slate_date)
        if fetch is None:
            key = odds_api_key(self.root)
            if not key:
                self.nba_rv_state["status"] = "blocked_no_odds_key"; return {"status": self.nba_rv_state["status"], "evaluated": 0, "candidates": 0}
            if self.nba_rv_state.get("credits_remaining") is not None and int(self.nba_rv_state["credits_remaining"]) <= 0:
                self.nba_rv_state["status"] = "paused_no_odds_credits"; return {"status": self.nba_rv_state["status"], "evaluated": 0, "candidates": 0}
            started_fetch = time.monotonic()
            resp = self.client.get(ODDS_API, params={"apiKey": key, "regions": "eu", "markets": "h2h", "bookmakers": "pinnacle", "oddsFormat": "decimal"}, timeout=15)
            resp.raise_for_status(); events = resp.json()
            remaining = resp.headers.get("x-requests-remaining")
            fetch = {"fetched_at": iso(at), "credits_remaining": remaining,
                     "latency_sec": round(time.monotonic() - started_fetch, 3), "events": events}
            self.nba_rv_state["odds_fetches"][slate_date] = fetch
            self.nba_rv_state["credits_remaining"] = remaining
            self.sharp_state["credits_remaining"] = remaining
            append_jsonl(self.nba_rv_log, {"record_type": "odds_batch_fetch", "slate_date": slate_date,
                                           "fetched_at": fetch["fetched_at"], "credits_remaining": remaining,
                                           "events_returned": len(events) if isinstance(events, list) else None})
        events = fetch.get("events") or []
        evaluated = candidates = 0
        for tip, game in games:
            if tip > at + timedelta(hours=NBA_RV_SLATE_HORIZON_H): continue
            title = str(game.get("title") or ""); parts = [x.strip() for x in re.split(r"\s+vs\.?\s+", title) if x.strip()]
            if len(parts) != 2: continue
            away, home = parts
            matched = match_sharp_event({"away_team": away, "home_team": home}, events)
            row = {"slug": game["slug"], "title": title, "tipoff": game["tipoff"],
                   "evaluated_at": iso(at), "minutes_to_tipoff": round((tip-at).total_seconds()/60, 2),
                   "matched": bool(matched), "sides": []}
            if matched:
                try: ml = self._nba_moneyline(game["slug"])
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"[:200]; ml = None
                if ml:
                    for idx, team in enumerate(ml["outcomes"]):
                        side = "away" if norm_team(team) == norm_team(away) else "home" if norm_team(team) == norm_team(home) else None
                        if side is None: continue
                        fair = matched[f"sharp_fair_{side}"]
                        try: book = fetch_book(ml["tokens"][idx], self.client)
                        except Exception as exc:
                            row["sides"].append({"team": team, "side": side, "sharp_fair": fair, "error": str(exc)[:200]}); continue
                        discount = round(fair - book["ask"], 6)
                        side_row = {"team": team, "side": side, "token_id": ml["tokens"][idx],
                                    "sharp_fair": fair, **book, "discount": discount,
                                    "candidate": discount >= NBA_RV_DISCOUNT and book["ask_size"] >= NBA_RV_FLAT_SHARES and 0.05 <= book["ask"] <= 0.95}
                        row["sides"].append(side_row)
                    cand_sides = [x for x in row["sides"] if x.get("candidate")]
                    if cand_sides:
                        best = max(cand_sides, key=lambda x: x["discount"])
                        cand = {"slug": game["slug"], "title": title, "tipoff": game["tipoff"],
                                "team": best["team"], "side": best["side"], "token_id": best["token_id"],
                                "entry_ask": best["ask"], "entry_bid": best["bid"], "entry_mid": best["mid"],
                                "ask_size": best["ask_size"], "sharp_fair": best["sharp_fair"],
                                "discount": best["discount"], "evaluated_at": iso(at),
                                "minutes_to_tipoff": row["minutes_to_tipoff"], "flat_shares": NBA_RV_FLAT_SHARES,
                                "live": False, "t5": None, "clv_signal": None, "settlement": None}
                        self.nba_rv_state["candidates"][game["slug"]] = cand; candidates += 1
                        append_jsonl(self.nba_rv_log, {"record_type": "candidate_registered", **cand})
            self.nba_rv_state["evaluations"][game["slug"]] = row; evaluated += 1
            append_jsonl(self.nba_rv_log, {"record_type": "evaluation", **row})
            self.sharp_state["observations"] = self.sharp_state.get("observations", 0) + 1
            if matched: self.sharp_state["matched"] = self.sharp_state.get("matched", 0) + 1
        obs = self.sharp_state.get("observations", 0)
        self.sharp_state["match_rate"] = round(self.sharp_state.get("matched", 0)/obs, 4) if obs else None
        self.sharp_state["status"] = "batched_nba_relative_value"
        self.nba_rv_state["status"] = "active_batched"
        return {"status": self.nba_rv_state["status"], "evaluated": evaluated, "candidates": candidates,
                "credits_remaining": self.nba_rv_state.get("credits_remaining")}

    def _nba_rv_summarize(self):
        cands = list(self.nba_rv_state["candidates"].values())
        settled = [c for c in cands if c.get("settlement") and c["settlement"].get("won") is not None]
        pnl = sum(c["settlement"]["flat5_pnl"] for c in settled)
        cost = sum(NBA_RV_FLAT_SHARES * c["entry_ask"] for c in settled)
        clvs = [c["clv_signal"] for c in cands if c.get("clv_signal") is not None]
        def brier(field):
            vals = [(float(c[field]) - (1.0 if c["settlement"]["won"] else 0.0))**2 for c in settled]
            return round(sum(vals)/len(vals), 6) if vals else None
        self.nba_rv_state["summary"] = {
            "evaluations": len(self.nba_rv_state["evaluations"]), "candidates": len(cands),
            "settled": len(settled), "wins": sum(1 for c in settled if c["settlement"]["won"]),
            "flat5_pnl": round(pnl, 4), "roi": round(pnl/cost, 4) if cost else None,
            "clv_n": len(clvs), "avg_clv": round(sum(clvs)/len(clvs), 6) if clvs else None,
            "brier_sharp": brier("sharp_fair"), "brier_entry": brier("entry_ask"),
            "odds_batch_fetches": len(self.nba_rv_state["odds_fetches"]),
            "credits_remaining": self.nba_rv_state.get("credits_remaining"),
            "judgement_at_settled": 50}

    # -- snapshots --------------------------------------------------------
    def take_snapshots(self, at: datetime) -> int:
        taken = 0
        for key, sig in self.state["signals"].items():
            kickoff = parse_ts(sig["kickoff"])
            if kickoff is None:
                continue
            mins_to = (kickoff - at).total_seconds() / 60.0
            for name, (hi, lo) in WINDOWS.items():
                if name in sig["snapshots"]:
                    continue
                if lo <= mins_to <= hi:
                    snap = self._fetch_snapshot(sig, at)
                    sig["snapshots"][name] = snap
                    append_jsonl(self.clv_log, {
                        "record_type": "snapshot", "key": key, "line": sig["line"],
                        "slug": sig["slug"], "side": sig["side"], "window": name,
                        "minutes_to_kickoff": round(mins_to, 2), **snap})
                    taken += 1
                elif mins_to < lo:
                    sig["snapshots"][name] = {
                        "bid": None, "ask": None, "mid": None, "ts": iso(at),
                        "source": "missing", "missing_reason": "window_passed"}
                    append_jsonl(self.clv_log, {
                        "record_type": "snapshot", "key": key, "line": sig["line"],
                        "slug": sig["slug"], "side": sig["side"], "window": name,
                        "minutes_to_kickoff": round(mins_to, 2),
                        **sig["snapshots"][name]})
        return taken

    def _fetch_snapshot(self, sig: dict, at: datetime) -> dict:
        try:
            if not sig.get("token_id"):
                sig["token_id"] = resolve_token(sig["line"], sig, self.client)
            if not sig.get("token_id"):
                return {"bid": None, "ask": None, "mid": None, "ts": iso(at),
                        "source": "missing", "missing_reason": "token_unresolved"}
            book = fetch_book(sig["token_id"], self.client)
            return {**book, "ts": iso(at)}
        except Exception as exc:  # record, never crash the recorder
            return {"bid": None, "ask": None, "mid": None, "ts": iso(at),
                    "source": "missing", "missing_reason": f"{type(exc).__name__}: {exc}"[:200]}

    def _summarize_clv(self):
        per_line: dict[str, dict] = {}
        for sig in self.state["signals"].values():
            bucket = per_line.setdefault(sig["line"], {
                "signals": 0, "t5_captured": 0, "t5_missing": 0,
                "clv_signal_values": [], "by_fill_status": {}})
            bucket["signals"] += 1
            t5 = sig["snapshots"].get("t_5")
            if t5 and t5.get("mid") is not None:
                bucket["t5_captured"] += 1
                if sig.get("signal_ask") is not None:
                    clv = round(t5["mid"] - sig["signal_ask"], 6)
                    sig["clv_signal"] = clv
                    bucket["clv_signal_values"].append(clv)
                    fill = sig.get("fill", {})
                    if fill.get("fill_price") is not None:
                        sig["clv_fill"] = round(t5["mid"] - fill["fill_price"], 6)
                    fs = fill.get("fill_status", "unknown")
                    bucket["by_fill_status"].setdefault(fs, []).append(clv)
            elif t5:
                bucket["t5_missing"] += 1
        for bucket in per_line.values():
            vals = bucket.pop("clv_signal_values")
            bucket["avg_clv_signal"] = round(sum(vals) / len(vals), 6) if vals else None
            bucket["clv_n"] = len(vals)
            decided = bucket["t5_captured"] + bucket["t5_missing"]
            bucket["t5_coverage"] = (round(bucket["t5_captured"] / decided, 4)
                                     if decided else None)
            bucket["by_fill_status"] = {
                k: {"n": len(v), "avg_clv_signal": round(sum(v) / len(v), 6)}
                for k, v in bucket["by_fill_status"].items()}
        self.state["coverage"] = per_line

    # -- sharp ------------------------------------------------------------
    def sharp_cycle(self, at: datetime) -> str:
        key = odds_api_key(self.root)
        if not key:
            if self.sharp_state.get("status") != "blocked_no_key":
                self.sharp_state["status"] = "blocked_no_key"
                self.sharp_state["blocked_reason"] = (
                    "The Odds API free tier requires an API key (registration). "
                    "Not registered per instructions. User step: register free at "
                    "the-odds-api.com and put ODDS_API_KEY in ~/workspace/ssp/.env; "
                    "recorder picks it up automatically, no code change.")
                append_jsonl(self.sharp_log, {
                    "record_type": "sharp_status", "status": "blocked_no_key",
                    "ts": iso(at), "reason": self.sharp_state["blocked_reason"]})
            return "blocked_no_key"
        # key present: fetch once per cycle only if an NBA signal is upcoming
        upcoming = [s for s in self.state["signals"].values()
                    if s["line"].startswith("nba")
                    and parse_ts(s["kickoff"]) and parse_ts(s["kickoff"]) > at]
        if not upcoming:
            self.sharp_state["status"] = "key_present_no_upcoming_nba_signal"
            return self.sharp_state["status"]
        # one fetch per signal (free-tier credits are scarce; verified
        # 2026-12-29 remaining was only ~26) - no hourly refetch
        pending = [s for s in upcoming
                   if f"{s['slug']}|{s['side']}" not in self.sharp_state["seen"]]
        if not pending:
            self.sharp_state["status"] = "active_once_per_signal_dedupe"
            return self.sharp_state["status"]
        upcoming = pending
        started_fetch = time.monotonic()
        try:
            resp = self.client.get(ODDS_API, params={
                "apiKey": key, "regions": "eu", "markets": "h2h",
                "bookmakers": "pinnacle", "oddsFormat": "decimal"}, timeout=15)
            resp.raise_for_status()
            events = resp.json()
            latency = round(time.monotonic() - started_fetch, 3)
            remaining = resp.headers.get("x-requests-remaining")
        except Exception as exc:
            self.sharp_state["status"] = f"fetch_error:{type(exc).__name__}"
            append_jsonl(self.sharp_log, {"record_type": "sharp_status",
                                          "status": self.sharp_state["status"],
                                          "ts": iso(at), "detail": str(exc)[:200]})
            return self.sharp_state["status"]
        for sig in upcoming:
            obs_key = f"{sig['slug']}|{sig['side']}"  # once per signal
            if obs_key in self.sharp_state["seen"]:
                continue
            self.sharp_state["seen"][obs_key] = True
            matched = match_sharp_event(sig, events)
            self.sharp_state["observations"] += 1
            row = {"record_type": "sharp_observation", "ts": iso(at),
                   "slug": sig["slug"], "side": sig["side"],
                   "signal_ask": sig.get("signal_ask"),
                   "fetch_latency_sec": latency,
                   "credits_remaining": remaining, "matched": bool(matched)}
            if matched:
                self.sharp_state["matched"] += 1
                fair = matched["sharp_fair_away" if sig["side"] == "away"
                               else "sharp_fair_home"]
                row.update(matched)
                row["sharp_fair"] = fair
                if sig.get("signal_ask") is not None:
                    row["ask_minus_sharp_fair"] = round(sig["signal_ask"] - fair, 6)
                row["clv_signal"] = sig.get("clv_signal")  # filled later via state join
            append_jsonl(self.sharp_log, row)
        obs = self.sharp_state["observations"]
        self.sharp_state["match_rate"] = (
            round(self.sharp_state["matched"] / obs, 4) if obs else None)
        self.sharp_state["status"] = "active"
        self.sharp_state.pop("blocked_reason", None)
        return "active"

    # -- H1 NBA main-total Under -------------------------------------------
    def _h1_discover(self, at: datetime) -> int:
        last = parse_ts(self.h1_state.get("last_discovery_at"))
        if last and (at - last).total_seconds() < H1_DISCOVERY_INTERVAL_S:
            return 0
        self.h1_state["last_discovery_at"] = iso(at)
        try:
            resp = self.client.get(f"{GAMMA}/events", params={
                "limit": 100, "closed": "false", "tag_slug": "nba",
                "order": "endDate", "ascending": "true"}, timeout=15)
            resp.raise_for_status()
            events = resp.json()
        except Exception as exc:
            self.h1_state["last_discovery_error"] = \
                f"{type(exc).__name__}: {exc}"[:200]
            return 0
        self.h1_state.pop("last_discovery_error", None)
        found = 0
        for ev in events if isinstance(events, list) else []:
            slug = str(ev.get("slug") or "")
            tipoff = parse_ts(ev.get("endDate"))
            if not NBA_GAME_SLUG.match(slug) or tipoff is None:
                continue
            if not (at - timedelta(hours=6) <= tipoff
                    <= at + timedelta(hours=H1_DISCOVERY_HORIZON_H)):
                continue
            if slug not in self.h1_state["games"]:
                game = {"slug": slug, "title": ev.get("title"),
                        "tipoff": iso(tipoff), "discovered_at": iso(at),
                        "t30": None, "t5": None, "settlement": None}
                self.h1_state["games"][slug] = game
                append_jsonl(self.h1_log, {"record_type": "game_discovered",
                                           "ts": iso(at), **game})
                found += 1
        return found

    def _h1_fetch_main(self, slug: str) -> dict | None:
        resp = self.client.get(f"{GAMMA}/events", params={"slug": slug},
                               timeout=15)
        resp.raise_for_status()
        events = resp.json()
        if not events:
            return None
        return pick_main_total(events[0].get("markets") or [])

    def _h1_record_window(self, game: dict, at: datetime, mins_to: float,
                          which: str) -> bool:
        """Try to record t30/t5 book; True when recorded (success or missing)."""
        try:
            if which == "t30" or not game.get("market_slug"):
                main = self._h1_fetch_main(game["slug"])
                if main is None:
                    raise ValueError("main_total_not_found")
                game.update({k: main[k] for k in
                             ("market_slug", "line", "under_token_id")})
            book = fetch_book(game["under_token_id"], self.client)
        except Exception as exc:
            game[f"{which}_last_error"] = f"{type(exc).__name__}: {exc}"[:200]
            return False  # retry while window open; missing written after
        rec = {**book, "ts": iso(at), "minutes_to_tipoff": round(mins_to, 2),
               "line": game["line"], "market_slug": game["market_slug"]}
        if which == "t30":
            rec["qualified"] = book["ask"] <= H1_QUALIFIED_ASK
        game[which] = rec
        append_jsonl(self.h1_log, {"record_type": f"{which}_record",
                                   "slug": game["slug"], "title": game["title"],
                                   "tipoff": game["tipoff"], **rec})
        return True

    def _h1_missing(self, game: dict, at: datetime, which: str, reason: str):
        game[which] = {"bid": None, "ask": None, "mid": None, "ts": iso(at),
                       "source": "missing", "missing_reason": reason}
        append_jsonl(self.h1_log, {"record_type": "missing", "window": which,
                                   "slug": game["slug"], "title": game["title"],
                                   "tipoff": game["tipoff"],
                                   **game[which]})

    def h1_cycle(self, at: datetime) -> dict:
        discovered = self._h1_discover(at)
        recorded = 0
        for game in self.h1_state["games"].values():
            tipoff = parse_ts(game["tipoff"])
            if tipoff is None:
                continue
            mins_to = (tipoff - at).total_seconds() / 60.0
            for which, (hi, lo) in (("t30", H1_T30_WINDOW),
                                    ("t5", H1_T5_WINDOW)):
                if game.get(which) is not None:
                    continue
                if which == "t5" and not game.get("market_slug"):
                    # no t30 main line known; t5 alone cannot define the line
                    if mins_to < lo:
                        self._h1_missing(game, at, which, "no_t30_main_line")
                    continue
                if lo <= mins_to <= hi:
                    if self._h1_record_window(game, at, mins_to, which):
                        recorded += 1
                elif mins_to < lo:
                    late = parse_ts(game["discovered_at"])
                    reason = ("discovered_after_window"
                              if late and (tipoff - late).total_seconds() / 60 < lo
                              else game.get(f"{which}_last_error",
                                            "window_passed"))
                    self._h1_missing(game, at, which, reason)
            # settlement backfill
            if game.get("settlement") is None and game.get("market_slug") \
                    and at >= tipoff + timedelta(hours=H1_SETTLE_AFTER_H):
                try:
                    resp = self.client.get(
                        f"{GAMMA}/markets",
                        params={"slug": game["market_slug"], "closed": "true"}, timeout=15)
                    resp.raise_for_status()
                    rows = resp.json()
                    parsed = parse_total_settlement(rows[0]) if rows else None
                except Exception as exc:
                    parsed = None
                    game["settlement_last_error"] = \
                        f"{type(exc).__name__}: {exc}"[:200]
                if parsed:
                    t30 = game.get("t30") or {}
                    ask = t30.get("ask")
                    pnl = None
                    if ask is not None and parsed["under_won"] is not None:
                        pnl = flat_pnl(ask, parsed["under_won"], H1_FLAT_SHARES)
                    elif ask is not None:  # void: stake back, pnl 0
                        pnl = 0.0
                    game["settlement"] = {**parsed, "ts": iso(at),
                                          "flat10_pnl": pnl,
                                          "entry_ask": ask,
                                          "qualified": t30.get("qualified")}
                    append_jsonl(self.h1_log, {
                        "record_type": "settlement", "slug": game["slug"],
                        "title": game["title"], "tipoff": game["tipoff"],
                        "market_slug": game["market_slug"],
                        "line": game.get("line"), **game["settlement"]})
        upcoming = [g for g in self.h1_state["games"].values()
                    if parse_ts(g["tipoff"]) and parse_ts(g["tipoff"]) > at]
        nxt = min((g["tipoff"] for g in upcoming), default=None)
        return {"discovered": discovered, "recorded": recorded,
                "games": len(self.h1_state["games"]), "next_tipoff": nxt}

    def _h1_summarize(self):
        def bucket(games: list[dict]) -> dict:
            recorded = [g for g in games
                        if (g.get("t30") or {}).get("ask") is not None]
            settled = [g for g in recorded if g.get("settlement")
                       and g["settlement"].get("flat10_pnl") is not None
                       and g["settlement"].get("under_won") is not None]
            pnl = sum(g["settlement"]["flat10_pnl"] for g in settled)
            cost = sum(H1_FLAT_SHARES * g["t30"]["ask"] for g in settled)
            clvs = [round(g["t5"]["mid"] - g["t30"]["ask"], 6)
                    for g in recorded
                    if (g.get("t5") or {}).get("mid") is not None]
            return {
                "recorded": len(recorded), "settled": len(settled),
                "wins": sum(1 for g in settled if g["settlement"]["under_won"]),
                "win_rate": (round(sum(1 for g in settled
                                       if g["settlement"]["under_won"])
                                   / len(settled), 4) if settled else None),
                "avg_ask": (round(sum(g["t30"]["ask"] for g in recorded)
                                  / len(recorded), 4) if recorded else None),
                "flat10_pnl": round(pnl, 4),
                "roi": round(pnl / cost, 4) if cost else None,
                "clv_n": len(clvs),
                "avg_clv": round(sum(clvs) / len(clvs), 6) if clvs else None}
        games = list(self.h1_state["games"].values())
        self.h1_state["summary"] = {
            "all": bucket(games),
            "qualified": bucket([g for g in games
                                 if (g.get("t30") or {}).get("qualified")]),
            "ineligible": bucket([g for g in games
                                  if (g.get("t30") or {}).get("ask") is not None
                                  and not g["t30"].get("qualified")]),
            "missing_t30": sum(1 for g in games
                               if (g.get("t30") or {}).get("source") == "missing"),
            "preliminary_at": JUDGE_PRELIMINARY, "formal_at": JUDGE_FORMAL}

    def cycle(self, at: datetime | None = None) -> dict:
        at = at or now_utc()
        new = self.scan_signals(at)
        taken = self.take_snapshots(at)
        try:
            h1 = self.h1_cycle(at)
        except Exception as exc:
            h1 = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        try:
            nba_rv = self.nba_rv_cycle(at)
        except Exception as exc:
            nba_rv = {"status": f"error:{type(exc).__name__}", "detail": str(exc)[:200]}
            self.nba_rv_state["status"] = nba_rv["status"]
        self.save_all()
        return {"new_signals": len(new), "snapshots_taken": taken,
                "sharp": nba_rv.get("status"), "nba_rv": nba_rv,
                "h1": h1, "total_signals": len(self.state["signals"])}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true", help="single cycle then exit")
    ap.add_argument("--interval", type=float, default=45.0)
    args = ap.parse_args()
    shadow = Shadow()
    while True:
        try:
            result = shadow.cycle()
            print(f"{iso(now_utc())} sports_shadow {result}", flush=True)
        except Exception as exc:  # recorder must not die on one bad cycle
            print(f"{iso(now_utc())} sports_shadow cycle error "
                  f"{type(exc).__name__}: {exc}", flush=True)
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
