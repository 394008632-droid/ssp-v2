#!/usr/bin/env python3
"""Daily sports live-trading summary, pushed to Ryan's WeChat every morning.

Reads the live order + prediction files (soccer, NBA, esports), computes what
settled in the 24h before the 08:00 run on a cash basis, lists open positions,
takes live cash when the tunnel works (ledger cash otherwise), and sends the
summary to Ryan on WeChat via the ilink bridge.

    .venv/bin/python daily_summary.py --date 2026-12-09 --dry-run   # print only
    .venv/bin/python daily_summary.py --send                        # send (24h window)

"Yesterday" is the 24h window ending at 08:00 CST on the morning after
--date (so matches played in the evening settle overnight and still count
as yesterday). Default --date is yesterday.

Cash-basis P&L rule, verified against every settled soccer order (Dec 6-9):
reconcile writes realized_pnl_usdc GROSS (win filled*(1-p), loss -filled*p);
manual/browser fills are recorded NET of fees. So compare the recorded pnl
against gross from (filled_shares, limit_price): if it matches gross, the
row is gross and we subtract the taker fee (maker = 0); if it is lower by
about the fee, it is already net; otherwise trust the recorded figure.
Rows with no recorded pnl are derived the same way. Taker fee =
shares * 0.05 * price * (1 - price). Maker is detected from the note
('maker: resting', not converted).
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("NO_PROXY", "localhost,127.0.0.1")
os.environ.setdefault("no_proxy", "localhost,127.0.0.1")

PROJECT_ROOT = Path(__file__).resolve().parent
CST = ZoneInfo("Asia/Shanghai")
UTC = timezone.utc

SOCCER_DIR = PROJECT_ROOT / "signals"
NBA_DIR = PROJECT_ROOT / "signals_nba"
ESPORTS_DIR = Path("/home/hatch/workspace/esports") / "signals_live"
FUNDER = "0x8d6c30d1FFbe79baAEc8B65c79164B822965C143"
ESPORTS_SETTLED_STATE = PROJECT_ROOT / "logs" / "daily_summary_esports_settled.json"
MANUAL_SELL_STATE = PROJECT_ROOT / "logs" / "daily_summary_manual_sells.json"

BRIDGE_DIR = Path("/home/hatch/workspace/wechat-bridge")
BRIDGE_DATA = Path("/home/hatch/workspace/wechat-bridge-data")
OWNER_ID = "o9cq802zDU-ecKk5F_B4lINB1J9k@im.wechat"

TAKER_FEE_RATE = 0.05


def load_jsonl(path):
    if not path.exists():
        return []
    rows = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def best_row_per_slug(rows):
    """One row per slug: reconcile updates the first placed row, but files
    also hold failed attempts and status rows. Prefer the row carrying the
    settlement (pnl), then fill info, then an order id; ties -> first row."""
    best = {}
    for r in rows:
        slug = r.get("slug")
        if not slug:
            continue
        score = 0
        if r.get("realized_pnl_usdc") is not None:
            score += 8
        if r.get("filled_shares") is not None:
            score += 4
        if r.get("order_id"):
            score += 2
        if r.get("order_status") is not None:
            score += 1
        if slug not in best or score > best[slug][0]:
            best[slug] = (score, r)
    return {slug: r for slug, (_, r) in best.items()}


def parse_ts(iso_ts):
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def taker_fee(shares, price):
    return shares * TAKER_FEE_RATE * price * (1 - price)


def is_maker(row):
    note = (row.get("note") or "").lower()
    return "maker" in note and "convert" not in note


def effective_filled(row):
    """Shares actually filled: recorded fill, else the order size when the
    row shows a real fill (matched/filled status or a recorded pnl)."""
    fs = row.get("filled_shares")
    if fs is not None and float(fs) > 0:
        return float(fs)
    # fs == 0 with matched status: reconcile wrote 0 before a conversion
    # fill landed (Arsenal 2026-12-13); fall through to order size.
    # Browser/manual fills never record filled_shares; a matched/filled
    # status means the order size filled. (A recorded pnl of 0.00 on an
    # INVALID order, e.g. the unfilled Nets order, must not count.)
    if str(row.get("order_status") or "").lower() in ("matched", "filled"):
        return float(row.get("shares") or 0)
    return 0.0


def effective_price(row):
    """Fill price. Sandbox orders fill at the limit. The esports buy script
    records the signal entry in limit_price while the order actually went
    at the 1c-rounded ask, so round up to the cent when no fill was recorded."""
    price = float(row.get("limit_price") or 0)
    if row.get("filled_shares") is None and str(row.get("order_status") or "").lower() in ("matched", "filled"):
        import math
        price = math.ceil(price * 100 - 1e-9) / 100
    return price


def gross_pnl(row, won, price=None):
    filled = effective_filled(row)
    if price is None:
        price = float(row.get("limit_price") or 0)
    return filled * (1 - price) if won else -filled * price


def cash_pnl(row, won, price=None):
    """Cash-basis P&L for a settled live order row."""
    filled = effective_filled(row)
    if price is None:
        price = float(row.get("limit_price") or 0)
    fee = 0.0 if is_maker(row) else taker_fee(filled, price)
    recorded = row.get("realized_pnl_usdc")
    gross = gross_pnl(row, won)
    if recorded is None:
        return gross - fee
    recorded = float(recorded)
    if recorded == 0 and abs(gross) > 0.01:
        return gross - fee  # reconcile placeholder 0 on a conversion fill
    if abs(recorded - gross) < 0.01:
        return recorded - fee  # reconcile-written gross
    if abs((gross - recorded) - fee) < 0.02:
        return recorded  # manual/browser row, already net
    return recorded  # trust the recorded figure


def live_positions():
    """Open positions from the public Data API (no auth). Returns list of
    dicts (title/slug/current_value) or None on failure."""
    out = []
    cursor = None
    for _ in range(10):
        url = (
            "https://data-api.polymarket.com/v2/positions"
            f"?user={FUNDER}&limit=100"
        )
        if cursor:
            url += f"&cursor={cursor}"
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read())
        except Exception:
            return None
        if "error" in data:
            return None
        for row in data.get("data", []):
            if row.get("status") == "OPEN":
                out.append(row)
        page = data.get("pagination", {})
        if not page.get("has_more") or not page.get("next_cursor"):
            break
        cursor = page["next_cursor"]
    return out


def gamma_market_closed(market_id):
    """Gamma market state: (closed_bool, outcome_price_a or None)."""
    try:
        req = urllib.request.Request(
            f"https://gamma-api.polymarket.com/markets/{market_id}",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            m = json.loads(resp.read())
    except Exception:
        return (False, None)
    if not m.get("closed"):
        return (False, None)
    prices = json.loads(m.get("outcomePrices", "[0, 0]"))
    return (True, float(prices[0]) if prices else None)


def load_esports_settled_state():
    try:
        return json.loads(ESPORTS_SETTLED_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_esports_settled_state(state):
    ESPORTS_SETTLED_STATE.parent.mkdir(parents=True, exist_ok=True)
    ESPORTS_SETTLED_STATE.write_text(
        json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"
    )


def manual_sells():
    """Own SELL trades from CLOB (e.g. Ryan manually closing a position).

    Returns {asset_id: (proceeds_net_fee, size, match_time_dt)} aggregated.
    Read APIs work direct from the VM; empty dict on any failure.
    """
    out = {}
    try:
        sys.path.insert(0, str(PROJECT_ROOT / "src"))
        from soccer_signal_pipeline.config import load_settings
        from soccer_signal_pipeline.live_trading import LiveTrader
        from py_clob_client_v2.clob_types import TradeParams
        settings = load_settings(PROJECT_ROOT / "config" / "default.yaml")
        cfg = settings.live.model_copy(update={"socks_proxy": ""})
        trader = LiveTrader(cfg, SOCCER_DIR)
        trades = trader._get_client().get_trades(TradeParams(maker_address=FUNDER))
    except Exception:
        return out
    for tr in trades or []:
        if tr.get("side") != "SELL" or (tr.get("maker_address") or "").lower() != FUNDER.lower():
            continue
        try:
            size = float(tr["size"]); price = float(tr["price"])
            when = datetime.fromtimestamp(int(tr["match_time"]), tz=UTC)
        except Exception:
            continue
        proceeds = size * price
        if tr.get("trader_side") == "TAKER":
            proceeds -= taker_fee(size, price)
        asset = str(tr.get("asset_id"))
        prev = out.get(asset)
        if prev:
            out[asset] = (prev[0] + proceeds, prev[1] + size, max(prev[2], when))
        else:
            out[asset] = (proceeds, size, when)
    return out


def load_manual_sell_state():
    try:
        return json.loads(MANUAL_SELL_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_manual_sell_state(state):
    MANUAL_SELL_STATE.parent.mkdir(parents=True, exist_ok=True)
    MANUAL_SELL_STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def build_summary(target: date):
    # 24h window ending 08:00 CST on the morning after target.
    window_end = datetime.combine(target + timedelta(days=1), datetime.min.time(), tzinfo=CST) + timedelta(hours=8)
    window_start = window_end - timedelta(hours=24)

    settled = []   # (label, won, cash_pnl)
    open_rows = []  # (slug, order row)
    file_slugs = set()
    file_matches = set()

    sells = manual_sells()
    sell_state = load_manual_sell_state()
    sell_state_changed = False

    # --- soccer + NBA: settle via predictions (outcome known) ---
    for label, pred_path, order_path in (
        ("足球", SOCCER_DIR / "predictions.jsonl", SOCCER_DIR / "live_orders.jsonl"),
        ("NBA", NBA_DIR / "predictions.jsonl", NBA_DIR / "live_orders.jsonl"),
    ):
        preds = {p.get("slug"): p for p in load_jsonl(pred_path)}
        orders = best_row_per_slug(load_jsonl(order_path))
        for slug, o in orders.items():
            if o.get("mode") != "live":
                continue
            file_slugs.add(slug)
            if o.get("match"):
                file_matches.add(o["match"])
            filled = effective_filled(o)
            if filled <= 0:
                continue  # never filled: no money at stake (e.g. Nets INVALID)
            token = str(o.get("token_id") or "")
            if slug in sell_state or token in sells:
                # Closed by manual sell: P&L from actual proceeds, reported
                # once (state file), never via prediction outcome.
                if slug not in sell_state and token in sells:
                    proceeds, sold_size, sold_at = sells[token]
                    price = effective_price(o)
                    cost = filled * price + (0 if is_maker(o) else taker_fee(filled, price))
                    pnl = proceeds - cost
                    sell_state[slug] = {"pnl": round(pnl, 2), "sold_at": sold_at.isoformat(),
                                        "reported_for": target.isoformat()}
                    sell_state_changed = True
                    if window_start <= sold_at < window_end:
                        settled.append((f"{label} {o.get('match')}（手动卖出）", pnl >= 0, pnl))
                continue
            p = preds.get(slug)
            if not p or not p.get("outcome"):
                continue  # not settled yet
            won = p.get("outcome") == o.get("side")
            settled_at = parse_ts(p.get("settled_at"))
            if settled_at is not None and not (window_start <= settled_at < window_end):
                continue
            settled.append((f"{label} {o.get('match')}", won, cash_pnl(o, won)))
        for slug, o in orders.items():
            if o.get("mode") != "live":
                continue
            if (o.get("order_status") or "").upper() in ("INVALID", "CANCELLED", "EXPIRED"):
                continue
            if slug in sell_state or str(o.get("token_id") or "") in sells:
                continue  # manually sold: not open
            p = preds.get(slug)
            if p and p.get("outcome"):
                continue  # settled: not open
            if effective_filled(o) <= 0 and o.get("order_id") is None:
                continue  # intent that never placed
            open_rows.append((slug, o))

    # --- esports live: settle via Gamma market closure ---
    esp_preds = {p.get("slug"): p for p in load_jsonl(ESPORTS_DIR / "predictions.jsonl")}
    esp_orders = best_row_per_slug(load_jsonl(ESPORTS_DIR / "live_orders.jsonl"))
    # market_id per (team_a, team_b) from the sim prediction outputs
    esp_markets = {}
    for f in sorted((ESPORTS_DIR.parent / "outputs").glob("predictions_*.json")):
        try:
            for r in json.loads(f.read_text(encoding="utf-8")):
                m = r.get("match") or {}
                if m.get("team_a") and m.get("team_b") and m.get("market_id"):
                    esp_markets[(m["team_a"], m["team_b"])] = str(m["market_id"])
        except Exception:
            continue
    esp_state = load_esports_settled_state()
    esp_state_changed = False
    for slug, o in esp_orders.items():
        if not o.get("order_id"):
            continue
        if effective_filled(o) <= 0:
            continue
        file_slugs.add(slug)
        if o.get("match"):
            file_matches.add(o["match"])
        if slug in esp_state:
            continue  # already reported settled in an earlier summary
        pred = esp_preds.get(slug)
        market_id = None
        teams = str(o.get("match") or "").split(" vs ")
        if len(teams) == 2:
            market_id = esp_markets.get((teams[0], teams[1]))
        if not market_id:
            open_rows.append((slug, o))
            continue
        closed, price_a = gamma_market_closed(market_id)
        if not closed or price_a is None:
            open_rows.append((slug, o))
            continue
        won = price_a >= 0.99  # live esports buys are all BUY_A (Yes on team A)
        pnl = cash_pnl(o, won, price=effective_price(o))
        settled.append((f"电竞 {o.get('match')}", won, pnl))
        esp_state[slug] = {"won": won, "pnl": round(pnl, 2), "reported_for": target.isoformat()}
        esp_state_changed = True
    if esp_state_changed:
        save_esports_settled_state(esp_state)
    if sell_state_changed:
        save_manual_sell_state(sell_state)

    # --- cash ---
    cash = None
    cash_label = "实时现金"
    try:
        sys.path.insert(0, str(PROJECT_ROOT / "src"))
        from soccer_signal_pipeline.config import load_settings
        from soccer_signal_pipeline.live_trading import LiveTrader
        settings = load_settings(PROJECT_ROOT / "config" / "default.yaml")
        trader = LiveTrader(settings.live, SOCCER_DIR)
        cash = trader.funder_cash_usdc()
        if cash is None:
            cash = trader.ledger_cash_usdc()
            cash_label = "账本现金（隧道不通，实时现金未取到）"
    except Exception:
        cash = None

    # --- open positions value + stragglers not in any file (e.g. frozen LNZ) ---
    api_positions = live_positions()
    positions_value = None
    stragglers = []
    if api_positions is not None:
        positions_value = sum(float(p.get("current_value", 0)) for p in api_positions)
        for p in api_positions:
            api_slug = str(p.get("slug") or "")
            title = str(p.get("title") or "")
            matched = False
            for s in file_slugs:
                if api_slug.startswith(s):
                    matched = True
                    break
            if not matched:
                for m in file_matches:
                    if title == m:
                        matched = True
                        break
                    teams = m.split(" vs ")
                    if len(teams) == 2 and all(t in title for t in teams):
                        matched = True
                        break
            if not matched:
                stragglers.append(p)

    # --- cumulative settled (all time, cash basis, prediction-driven) ---
    total_n = 0
    total_pnl = 0.0
    for pred_path, order_path in (
        (SOCCER_DIR / "predictions.jsonl", SOCCER_DIR / "live_orders.jsonl"),
        (NBA_DIR / "predictions.jsonl", NBA_DIR / "live_orders.jsonl"),
    ):
        preds = {p.get("slug"): p for p in load_jsonl(pred_path)}
        orders = best_row_per_slug(load_jsonl(order_path))
        for slug, o in orders.items():
            if o.get("mode") != "live":
                continue
            if effective_filled(o) <= 0:
                continue
            if slug in sell_state:
                total_n += 1
                total_pnl += float(sell_state[slug].get("pnl", 0))
                continue
            p = preds.get(slug)
            if not p or not p.get("outcome"):
                continue
            total_n += 1
            total_pnl += cash_pnl(o, p.get("outcome") == o.get("side"))
    for slug, rec in esp_state.items():
        total_n += 1
        total_pnl += float(rec.get("pnl", 0))

    # --- format ---
    md = target.strftime("%m月%d日")
    msg = [f"【体育实盘日报 {md}】"]
    if settled:
        wins = sum(1 for _, won, _ in settled if won)
        tot = sum(p for _, _, p in settled)
        msg.append(f"昨天结算 {len(settled)} 单：{wins} 胜 {len(settled) - wins} 负，盈亏 {'+' if tot >= 0 else ''}${tot:.2f}")
        for label, won, pnl in settled:
            mark = "胜" if won else "负"
            msg.append(f"· {label} {mark} {'+' if pnl >= 0 else ''}${pnl:.2f}")
    else:
        msg.append("昨天没有结算的单")
    if open_rows or stragglers:
        msg.append(f"在场上 {len(open_rows) + len(stragglers)} 单：")
        for slug, o in sorted(open_rows, key=lambda t: str(t[1].get("kickoff") or "")):
            shares = float(o.get("shares") or 0)
            filled = effective_filled(o)
            limit = effective_price(o)
            size = filled * limit if filled > 0 else float(o.get("size_usdc") or 0)
            ko_s = ""
            if o.get("kickoff"):
                dt = parse_ts(o.get("kickoff"))
                if dt:
                    ko_s = dt.astimezone(CST).strftime("，%m月%d日 %H:%M 开球")
            state = f"已成交 {filled:.0f} 股" if filled > 0 else f"挂单中 {shares:.0f} 股"
            side_cn = {"home": "主胜", "away": "客胜", "draw": "平局"}.get(o.get("side"), o.get("side"))
            msg.append(f"· {o.get('match')} {side_cn} @{limit:.2f}，{state}（${size:.2f}）{ko_s}")
        for p in stragglers:
            title = p.get("title", "钱包仓位")
            val = float(p.get("current_value", 0))
            frozen = "（延期冻结）" if str(p.get("slug", "")).startswith("ukr1-che-met") else ""
            msg.append(f"· {title}，市值 ${val:.2f}{frozen}")
    else:
        msg.append("在场上没有单")
    if cash is not None:
        msg.append(f"现金 {cash_label} ${cash:.2f}")
    if positions_value is not None:
        msg.append(f"持仓市值 ${positions_value:.2f}")
    elif api_positions is None:
        msg.append("持仓市值未取到")
    msg.append(f"累计实盘 {total_n} 单，盈亏 {'+' if total_pnl >= 0 else ''}${total_pnl:.2f}")
    return "\n".join(msg)


def send_wechat(text: str, key: str) -> tuple[bool, str]:
    env = dict(os.environ)
    env["ILINK_DATA_DIR"] = str(BRIDGE_DATA)
    cmd = [
        str(BRIDGE_DIR / ".venv" / "bin" / "python"),
        str(BRIDGE_DIR / "ilink.py"),
        "proactive", OWNER_ID, "-", "--key", key,
    ]
    try:
        r = subprocess.run(cmd, input=text.encode("utf-8"), capture_output=True, timeout=120, env=env)
        out = (r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")).strip()
        ok = r.returncode == 0 and ("SEND_OK" in out or "SEND_ALREADY_SENT" in out or "PROACTIVE_OK" in out)
        return ok, out or f"exit {r.returncode}"
    except Exception as e:
        return False, f"proactive failed: {e}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="YYYY-MM-DD (default: yesterday CST)")
    ap.add_argument("--dry-run", action="store_true", help="print only, do not send")
    ap.add_argument("--send", action="store_true", help="send to WeChat")
    args = ap.parse_args()

    if args.date:
        target = date.fromisoformat(args.date)
    else:
        target = (datetime.now(CST) - timedelta(days=1)).date()

    text = build_summary(target)
    print(text)
    log_path = PROJECT_ROOT / "logs" / f"daily_summary_{target.isoformat()}.txt"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(text + "\n", encoding="utf-8")

    if args.dry_run or not args.send:
        print("\n[dry-run: not sent]")
        return 0
    key = f"daily-summary-{target.isoformat()}"
    ok, out = send_wechat(text, key)
    print(f"\n[send: {'OK' if ok else 'FAILED'}] {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
