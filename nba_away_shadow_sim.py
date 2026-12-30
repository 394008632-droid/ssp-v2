#!/usr/bin/env python3
"""NBA reversed-away shadow sim (user 2026-12-17).

Replicates the accidental pre-fix strategy that bought the AWAY team in
9/9 games on 2026-12-17 (5W-4L, +$4.55) because home/away mapping was
reversed: buy the away team (first-named in Polymarket NBA titles) at a
maker limit 1c below ask, 5 shares, entry band 0.35-0.65, analysed
within 6h of tip-off. Purpose: accumulate a
100+ game sample to test whether away-underdog buying has real edge or
the 9-game profit was variance. Run hourly via cron.
"""
import json, subprocess, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# User 2026-12-23: low-price live trial -- unfilled makers convert at the
# ask before tip (maker fills were adversely selected: 6 filled all lost,
# 3 winners never filled), minimum size, 20 signals then stop and report.
# User 2026-12-26 11:07 CST stopped that trial early at signal 5/20:
# low-price (<0.35) is sim-only; filled live record was 1W-9L, -$7.49,
# and none of the first five trial signals actually used ask conversion.
ASK_TRIAL_LIMIT = 20  # historical only; low-price live is stopped
# User 2026-12-25 20:00 CST: 0.35-0.65 main band goes LIVE as a trial --
# 5 shares, maker ask-0.01, unfilled converts at ask before tip (same
# guarded path/cap as low-price), $10 daily-loss / $20 exposure caps,
# 20 signals then auto-stop live (sim continues) pending user decision.
# Sim record at decision: 34 settled 20W-14L +$15.15, edge is the
# hard-coded 0.06 assumption, not model-derived.
MAIN_TRIAL_LIMIT = 20
MAIN_TRIAL_SHARES = 5.0
CONVERT_WINDOW_MINUTES = 45.0  # hourly cron at :55; catches :00/:30 tips
CONVERT_CAP_USDC = 0.02        # ask <= maker entry + 0.02 (signal ask + 0.01)

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "signals_nba_away_shadow"
OUT = OUT_DIR / "predictions.jsonl"
sys.path.insert(0, str(ROOT / "src"))


def gamma_event(slug):
    # --socks5-hostname: remote DNS via tunnel; env socks5:// makes curl
    # resolve locally, which fails on the VM (all Gamma fetches silently
    # returned nothing, found 2026-12-19).
    out = subprocess.run(
        ["curl", "-s", "--max-time", "30", "--socks5-hostname",
         "127.0.0.1:1080",
         f"https://gamma-api.polymarket.com/events?slug={slug}"],
        capture_output=True, text=True)
    try:
        evs = json.loads(out.stdout)
        return evs[0] if evs else None
    except Exception:
        return None


_ACTIVITY_CACHE = {}


def venue_buy_shares(funder, token_id, start_ts, end_ts):
    """Actual BUY shares for a token from Data API v2 activity.

    get_order returns null for settled V2 orders, and a canceled maker
    can still have filled (trial #5/#8 both filled 5 then showed
    canceled with filled_shares null). Activity is the venue record;
    return None when it cannot be read so unknown stays unknown.
    """
    if not funder or not token_id:
        return None
    if funder not in _ACTIVITY_CACHE:
        out = subprocess.run(
            ["curl", "-s", "--max-time", "30", "--socks5-hostname",
             "127.0.0.1:1080",
             "https://data-api.polymarket.com/v2/activity"
             f"?user={funder}&limit=500"],
            capture_output=True, text=True)
        try:
            data = json.loads(out.stdout).get("data")
        except Exception:
            data = None
        _ACTIVITY_CACHE[funder] = data if isinstance(data, list) else None
    data = _ACTIVITY_CACHE[funder]
    if data is None:
        return None
    total = 0.0
    for item in data:
        if (str(item.get("token_id")) == str(token_id)
                and str(item.get("type") or "").upper() == "TRADE"
                and str(item.get("side") or "").upper() == "BUY"
                and start_ts <= float(item.get("timestamp") or 0) <= end_ts):
            total += float(item.get("size") or 0.0)
    return round(total, 4)


def load_jsonl(p):
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def moneyline(ev, slug):
    for m in ev.get("markets") or []:
        if m.get("slug") == slug:
            return m
    return None


def maintain_live_orders(rows, now):
    """Reconcile/cancel reverse-away live orders (never done before 2026-12-21).

    Fills were never written back, maker orders rested past kickoff, and
    exposure/daily-loss rails read a schema they could not parse.
    """
    live_path = OUT_DIR / "live_orders.jsonl"
    if not live_path.exists():
        return
    live = load_jsonl(live_path)
    if not any(r.get("order_id") and r.get("realized_pnl_usdc") is None for r in live):
        return
    try:
        from soccer_signal_pipeline.config import load_settings
        from soccer_signal_pipeline.live_trading import LiveTrader
        settings = load_settings(ROOT / "config" / "nba.yaml")
        cfg = settings.live.model_copy(update={
            "maker_mode": True,
            "convert_to_market_minutes_before_kickoff": CONVERT_WINDOW_MINUTES,
            "convert_price_cap_usdc": CONVERT_CAP_USDC,
            # Preserve the approved reverse-away trial spec; the 2026-12-29
            # model-line hard cap does not change its count or conversion rule.
            "convert_cap_basis": "entry",
            "convert_require_positive_remaining_edge": False})
        trader = LiveTrader(cfg, OUT_DIR)
        client = trader._get_client()
    except Exception as exc:
        print(f"live maintenance unavailable: {exc}")
        return
    by_slug = {r["slug"]: r for r in rows}
    changed = False
    for row in live:
        if not row.get("order_id") or row.get("realized_pnl_usdc") is not None:
            continue
        kickoff = row.get("kickoff")
        ko = datetime.fromisoformat(kickoff) if kickoff else None
        if ko is not None and ko.tzinfo is None:
            ko = ko.replace(tzinfo=timezone.utc)
        try:
            resp = client.get_order(row["order_id"])
        except Exception:
            resp = None
        status = ""
        matched = None
        if isinstance(resp, dict) and resp:
            status = str(resp.get("status") or "").strip().lower()
            raw = resp.get("size_matched", resp.get("sizeMatched"))
            matched = float(raw) if raw is not None else None
            if status:
                row["order_status"] = status
                changed = True
        pre_filled = float(row.get("pre_convert_filled") or 0.0)
        if matched is not None and matched > 0:
            # Converted rows: the new order's matched is only the
            # remainder; add the pre-conversion fill back.
            row["filled_shares"] = round(pre_filled + matched, 4)
            row["filled_basis"] = "actual"
            changed = True
        elif status == "matched":
            # A matched order filled in full. Do not require
            # filled_shares to be None: conversion used to freeze it at
            # the pre-convert fill (0), which settled as pnl 0 despite
            # the venue showing BUY 5 + REDEEM 5 (trial #2/#7).
            row["filled_shares"] = float(row.get("shares", 0.0))
            changed = True
        elif status in ("invalid", "cancelled", "canceled", "expired"):
            if row.get("filled_shares") is None:
                row["filled_shares"] = matched or 0.0
                changed = True
        # Also venue-check a recorded 0 fill: it may have been written
        # from a dead status alone (canceled/invalid can still have
        # filled), and without the activity basis such rows never
        # settle when get_order later returns null (trial #13).
        if ((row.get("filled_shares") is None
                or float(row.get("filled_shares") or 0.0) == 0.0)
                and ko is not None
                and now >= ko and status not in ("live", "open")):
            placed = row.get("placed_at")
            start_ts = (datetime.fromisoformat(placed).timestamp() - 300
                        if placed else ko.timestamp() - 86400)
            bought = venue_buy_shares(
                getattr(cfg, "funder", None), row.get("token_id"),
                start_ts, ko.timestamp() + 3600)
            if bought is not None:
                row["filled_shares"] = bought
                row["filled_basis"] = "actual_venue_activity"
                changed = True
        # Cancel resting maker at/after kickoff: no in-play stale fills.
        # Only on an explicitly live status: get_order returns null for
        # settled V2 orders, and unknown must never be read as unfilled
        # (2026-12-21 maintenance wrote filled=0 for filled orders).
        if ko is not None and now >= ko and status in ("live", "open"):
            try:
                from py_clob_client_v2.clob_types import OrderPayload
                client.cancel_order(OrderPayload(orderID=row["order_id"]))
                row["order_status"] = "canceled"
                if row.get("filled_shares") is None and matched is not None:
                    row["filled_shares"] = matched
                changed = True
                print(f"cancelled resting reverse-away maker {row.get('slug')}")
            except Exception as exc:
                print(f"kickoff cancel failed {row.get('slug')}: {exc}")
        sim = by_slug.get(row.get("slug"))
        filled = row.get("filled_shares")
        # Never settle a 0-fill P&L unless the order is explicitly dead:
        # filled=0 with a live/matched/unknown status means the fill was
        # not read yet (get_order returns null for settled V2 orders).
        if (sim and sim.get("outcome") and filled is not None
                and (float(filled) > 0
                     or status in ("invalid", "cancelled", "canceled", "expired")
                     or row.get("filled_basis") == "actual_venue_activity")):
            win = sim["outcome"] == "win"
            pre = float(row.get("pre_convert_filled") or 0.0)
            pre_price = float(row.get("pre_convert_price")
                              or row.get("limit_price", 0.0))
            cost = (pre * pre_price
                    + (float(filled) - pre) * float(row.get("limit_price", 0.0)))
            row["realized_pnl_usdc"] = round(
                float(filled) * (1.0 if win else 0.0) - cost, 4)
            row["settled_at"] = now.isoformat()
            changed = True
            print(f"live settled {row.get('slug')} filled={filled} pnl={row['realized_pnl_usdc']}")
    if changed:
        live_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in live) + "\n")
    # Ask conversion for unfilled main-band makers near tip. Reuses the
    # main line's guarded path: explicit live status only, unknown fill
    # never converts, post-cancel fill rechecked, ask capped, no
    # conversion after tip.
    try:
        summary = trader.convert_due_makers(now)
        if summary["converted"] or summary["errors"]:
            print(f"ask conversion: {summary}")
        for note in summary["skipped"]:
            print(f"ask conversion skipped: {note}")
    except Exception as exc:
        print(f"ask conversion failed: {exc}")


def main():
    OUT_DIR.mkdir(exist_ok=True)
    rows = load_jsonl(OUT)
    done = {r["slug"] for r in rows}
    now = datetime.now(timezone.utc)
    changed = False

    # settle open sim bets: moneyline outcomes are [away, home]
    for r in rows:
        if r.get("outcome"):
            continue
        ev = gamma_event(r["slug"])
        m = moneyline(ev, r["slug"]) if ev else None
        if m and m.get("closed"):
            prices = json.loads(m.get("outcomePrices") or "[]")
            if len(prices) == 2:
                win = float(prices[0]) > 0.5
                r["outcome"] = "win" if win else "loss"
                # Settle every recorded row so thresholds can be validated.
                # Main-band P&L feeds the summary below; low-price rows are
                # sim-only since 2026-12-26 and carry sim P&L for analysis,
                # but bet=False keeps them out of the main-band summary.
                r["pnl_usdc"] = round(5 * ((1 if win else 0) - r["entry_price"]), 2) if (r.get("bet") or r["entry_price"] < 0.35) else None
                r["settled_at"] = now.isoformat()
                changed = True
                print(f"settled {r['match']} away -> {r['outcome']} pnl {r['pnl_usdc']}")

    maintain_live_orders(rows, now)

    # new sim bets: upcoming NBA games within 6h of tip-off
    try:
        from soccer_signal_pipeline.discover import find_upcoming
        matches = find_upcoming(window_hours=24, tags=("nba",), sport="nba")
    except Exception as exc:
        print(f"discovery failed: {exc}")
        matches = []
    for match in matches:
        slug = match.slug
        if slug in done:
            continue
        kickoff = match.kickoff
        if kickoff.tzinfo is None:
            kickoff = kickoff.replace(tzinfo=timezone.utc)
        if not (now < kickoff <= now + timedelta(hours=6)):
            continue
        ev = gamma_event(slug)
        m = moneyline(ev, slug) if ev else None
        if not m or m.get("closed"):
            continue
        outcomes = json.loads(m.get("outcomes") or "[]")
        prices = json.loads(m.get("outcomePrices") or "[]")
        if len(outcomes) != 2 or len(prices) != 2:
            continue
        away_team = outcomes[0]
        ask = m.get("bestAsk")
        # bestAsk is for outcome[0]? Gamma bestAsk is the Yes/first outcome
        # ask on binary markets; fall back to mid+0.005.
        away_ask = float(ask) if ask else round(float(prices[0]) + 0.005, 3)
        entry = round(away_ask - 0.01, 3)  # maker 1c below ask, as live did
        bet = 0.35 <= entry <= 0.65
        rec = {
            "slug": slug,
            "match": f"{away_team} vs {outcomes[1]}",
            "away_team": away_team,
            "home_team": outcomes[1],
            "made_at": now.isoformat(),
            "kickoff": kickoff.isoformat(),
            "away_ask": away_ask,
            "entry_price": entry,
            "shares": 5.0,
            "bet": bet,
            "side": "away",
            "model_prob": round(entry + 0.06, 4),
            "confidence": "low",
            "mode": "simulate",
            "strategy": "reversed_away_shadow",
        }
        # User 2026-12-17 originally put low-price away longshots
        # (0.10-0.35) live at minimum size. User 2026-12-24 stopped
        # below-0.25 live; user 2026-12-26 stopped the remaining
        # 0.25-0.35 ask trial at 5/20. All <0.35 is now sim-only and
        # must not place or convert live orders.
        # User 2026-12-25: 0.35-0.65 main band LIVE trial, 5 shares,
        # 20 signals then auto-stop (see MAIN_TRIAL_LIMIT).
        if entry < 0.35:
            rec["live_longshot"] = False
            rec["live_order_id"] = None
            rec["live_blocked"] = "low_price_live_stopped_user_20261226"
            rec["edge_basis"] = "hardcoded_0.06"
            print(f"SIM ONLY (low-price live stopped) {rec['match']}: away @ {entry}")
        elif bet:
            # 0.35-0.65 main-band live trial (user 2026-12-25, see
            # MAIN_TRIAL_LIMIT above). Denominator = signals generated,
            # incl. dedupe/cap-blocked, same as the ask trial -- except
            # opposite-side hedge blocks (user 2026-12-30): a signal the
            # hedge rule stands down never tested the strategy, so it
            # records sim only and does not consume a trial slot.
            trial_seq = 1 + sum(1 for r in rows if r.get("main_trial_seq"))
            rec["main_trial_seq"] = trial_seq
            rec["edge_basis"] = "hardcoded_0.06"
            if trial_seq > MAIN_TRIAL_LIMIT:
                rec["live_main"] = True
                rec["live_order_id"] = None
                rec["live_blocked"] = "main_trial_complete_20"
                print(f"MAIN TRIAL COMPLETE ({MAIN_TRIAL_LIMIT} signals): "
                      f"{rec['match']} recorded sim-only, awaiting user decision")
            else:
                try:
                    from soccer_signal_pipeline.config import load_settings
                    from soccer_signal_pipeline.live_trading import LiveTrader
                    from soccer_signal_pipeline.results import Prediction
                    settings = load_settings(ROOT / "config" / "nba.yaml")
                    cfg = settings.live.model_copy(update={
                        "shares_per_order": MAIN_TRIAL_SHARES,
                        "maker_mode": True, "tiered_sizing": False,
                        "max_daily_loss_usdc": 10.0,
                        "max_open_exposure_usdc": 20.0,
                        "convert_price_cap_usdc": CONVERT_CAP_USDC,
                        # Preserve approved reverse-away trial spec (see above).
                        "convert_cap_basis": "entry",
                        "convert_require_positive_remaining_edge": False})
                    trader = LiveTrader(cfg, OUT_DIR)
                    tokens = json.loads(m.get("clobTokenIds") or "[]")
                    pred = Prediction(
                        slug=slug, match=rec["match"], side="away",
                        model_prob=round(entry + 0.06, 4), entry_price=away_ask,
                        confidence="low", made_at=now.isoformat(), mode="live",
                        edge=0.06, kickoff=kickoff.isoformat())
                    intent = trader.on_signal(
                        pred, None, tokens[0] if tokens else None, is_position=True)
                    rec["live_main"] = True
                    rec["live_order_id"] = intent.order_id if intent else None
                    rec["live_blocked"] = intent.blocked_reason if intent else "no intent"
                    if rec["live_blocked"] == "cross_line_opposite_hedge":
                        # Hedge-blocked: sim only, no trial slot consumed
                        # (user 2026-12-30). Removing main_trial_seq makes
                        # the next qualifying signal reuse this number.
                        rec.pop("main_trial_seq", None)
                        rec["hedge_blocked_no_trial_quota"] = True
                        print(f"HEDGE BLOCKED (sim only, no trial quota) "
                              f"{rec['match']}: away @ {entry}")
                    else:
                        print(f"LIVE MAIN {rec['match']}: away {MAIN_TRIAL_SHARES:g} "
                              f"@ {entry} trial {trial_seq}/{MAIN_TRIAL_LIMIT} "
                              f"order={rec['live_order_id']} blocked={rec['live_blocked']}")
                except Exception as exc:
                    rec["live_main"] = True
                    rec["live_blocked"] = f"error: {exc}"
                    print(f"live main failed {slug}: {exc}")
        rows.append(rec)
        done.add(slug)
        changed = True
        print(f"{'BET' if bet else 'record'} {rec['match']}: away @ {entry}")

    if changed:
        OUT.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")

    settled = [r for r in rows if r.get("outcome") and r.get("bet")]
    wins = sum(1 for r in settled if r["outcome"] == "win")
    pnl = round(sum(r.get("pnl_usdc") or 0 for r in settled), 2)
    stake = round(sum(5 * r["entry_price"] for r in settled), 2)
    print(f"away shadow: {len(settled)} settled, {wins}W-{len(settled)-wins}L, "
          f"pnl ${pnl} on ${stake} staked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
