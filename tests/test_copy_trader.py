"""Copy-trader guards: sizing, price caps, buy/sell signal handling."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import copy_trader as ct


def test_buy_cap_slippage():
    assert ct.buy_cap(0.02) == 0.04  # +0.02 protection (2026-12-20 spec)
    assert ct.buy_cap(0.50) == 0.52
    assert ct.buy_cap(0.97) == 0.98  # tighter for high-price buys
    assert ct.buy_cap(0.99) == 0.99


def test_sell_floor():
    assert ct.sell_floor(0.98) == 0.93
    assert ct.sell_floor(0.03) == 0.01


def test_copy_shares_meets_dollar_minimum():
    assert ct.copy_shares(0.50) == 10.0
    assert ct.copy_shares(0.02) == 50.0   # 50 x 0.02 = $1 minimum
    assert ct.copy_shares(0.005) == 100.0  # capped


class FakeTrader:
    def __init__(self, book):
        self.http = None
        self.book = book
        self.placed = []

    def place_fak(self, token_id, side, price, shares):
        self.placed.append((token_id, side, price, shares))
        return {"order_id": "0xabc", "status": "MATCHED", "route": "position_id"}

    def filled_shares(self, order_id, fallback):
        return fallback


def _row(side, price):
    return {"token_id": "123", "side": side, "price": price, "size": 300,
            "title": "T", "outcome": "No", "slug": "s", "outcome_index": 1,
            "timestamp": time.time(), "transaction_hash": "0x1"}


def _state():
    return {"seen": [], "positions": {}, "realized_by_day": {}}


def test_buy_skipped_when_price_moved(monkeypatch):
    monkeypatch.setattr(ct, "fetch_book", lambda http, tok: {
        "asks": [{"price": "0.98", "size": "10"}], "bids": [], "tick_size": "0.01"})
    trader = FakeTrader(None)
    entry = ct.handle_buy(trader, _state(), _row("BUY", 0.02))
    assert entry["result"] == "skipped_price_moved"
    assert trader.placed == []


def test_buy_placed_at_cap_when_depth_remains(monkeypatch):
    monkeypatch.setattr(ct, "fetch_book", lambda http, tok: {
        "asks": [{"price": "0.02", "size": "500"}], "bids": [], "tick_size": "0.01"})
    trader = FakeTrader(None)
    state = _state()
    entry = ct.handle_buy(trader, state, _row("BUY", 0.02))
    assert entry["result"] == "placed"
    assert trader.placed == [("123", "BUY", 0.04, 50.0)]
    assert state["positions"]["123"]["shares"] == 50.0


def test_sell_held_when_bid_collapsed(monkeypatch):
    monkeypatch.setattr(ct, "fetch_book", lambda http, tok: {
        "asks": [], "bids": [{"price": "0.49", "size": "10"}], "tick_size": "0.01"})
    trader = FakeTrader(None)
    state = _state()
    state["positions"]["123"] = {"title": "T", "outcome": "No", "slug": "s",
                                 "outcome_index": 1, "shares": 50.0,
                                 "avg_cost": 0.02, "opened_at": "x"}
    entry = ct.handle_sell(trader, state, _row("SELL", 0.98))
    assert entry["result"] == "held_bid_too_low"
    assert trader.placed == []
    assert "123" in state["positions"]


def test_sell_placed_and_pnl_booked(monkeypatch):
    monkeypatch.setattr(ct, "fetch_book", lambda http, tok: {
        "asks": [], "bids": [{"price": "0.97", "size": "500"}], "tick_size": "0.01"})
    trader = FakeTrader(None)
    state = _state()
    state["positions"]["123"] = {"title": "T", "outcome": "No", "slug": "s",
                                 "outcome_index": 1, "shares": 50.0,
                                 "avg_cost": 0.02, "opened_at": "x"}
    entry = ct.handle_sell(trader, state, _row("SELL", 0.98))
    assert entry["result"] == "placed"
    assert trader.placed == [("123", "SELL", 0.93, 50.0)]
    assert entry["est_pnl"] == 47.5
    assert state["positions"] == {}


class FakeHttp:
    def __init__(self, market):
        self.market = market

    def get_json(self, url, params=None):
        return [self.market]


def _totals_market():
    # Gamma shape for a Totals market (2026-12-31 Ronald #6):
    # outcomes/outcomePrices/clobTokenIds are JSON strings.
    return {"closed": True, "outcomes": '["Over", "Under"]',
            "outcomePrices": '["0", "1"]',
            "clobTokenIds": '["111", "222"]'}


def test_settle_under_with_sentinel_outcome_index(monkeypatch):
    # Data API activity reports outcomeIndex=999 for Totals Under;
    # settle must resolve index 1 from clobTokenIds, not hang forever.
    entries = []
    monkeypatch.setattr(ct, "append_ledger", entries.append)
    state = _state()
    state["positions"]["222"] = {
        "title": "Magic vs. Hornets: O/U 203.5", "outcome": "Under",
        "slug": "nba-orl-cha-2026-12-29-total-203pt5",
        "outcome_index": 999, "shares": 25.5, "avg_cost": 0.50,
        "wallet": "Ronaldinfung"}
    assert ct.settle_check(FakeHttp(_totals_market()), state) is True
    assert state["positions"] == {}
    assert entries[0]["action"] == "settled"
    assert entries[0]["payout"] == 1.0
    assert entries[0]["est_pnl"] == 12.75


def test_settle_over_and_unresolvable(monkeypatch):
    entries = []
    monkeypatch.setattr(ct, "append_ledger", entries.append)
    state = _state()
    state["positions"]["111"] = {
        "title": "T: O/U 1.5", "outcome": "Over", "slug": "s",
        "outcome_index": 0, "shares": 25.0, "avg_cost": 0.55,
        "wallet": "Ronaldinfung"}
    assert ct.settle_check(FakeHttp(_totals_market()), state) is True
    assert entries[0]["payout"] == 0.0
    assert entries[0]["est_pnl"] == -13.75
    # Unknown token + unknown outcome + sentinel index: never guess.
    state["positions"]["999"] = {
        "title": "T", "outcome": "???", "slug": "s",
        "outcome_index": 999, "shares": 1.0, "avg_cost": 0.5}
    assert ct.settle_check(FakeHttp(_totals_market()), state) is False
    assert "999" in state["positions"]


def test_daily_loss_cap_excludes_legacy_wallets():
    import datetime as _dt
    day = _dt.datetime.now(ct.CST).strftime("%Y-%m-%d")
    state = {"seen": [], "positions": {},
             "realized_by_day": {day: -9.48},
             "realized_by_day_by_wallet": {day: {"legacy": -5.88,
                                                 "0x45f15151": -3.60,
                                                 "Ronaldinfung": -3.60}}}
    assert ct.realized_today(state) == -3.60
    ct.add_realized(state, -1.0, "Ronaldinfung")
    assert ct.realized_today(state) == -4.60
    ct.add_realized(state, -2.0, None)
    assert ct.realized_today(state) == -4.60


# -- DolphinBaller subset trial (2027-01-01 user decision) -------------------

def _dolphin_row(price, usdc, token="999", slug="game-x", ts=None):
    return {"token_id": token, "side": "BUY", "price": price,
            "size": usdc / price, "usdc_size": usdc, "title": "T",
            "outcome": "Yes", "slug": slug, "outcome_index": 0,
            "timestamp": ts if ts is not None else time.time(),
            "transaction_hash": f"0x{token}-{price}-{usdc}",
            "_wallet": "DolphinBaller"}


def _book_at(ask):
    return lambda http, tok: {"asks": [{"price": str(ask), "size": "500"}],
                              "bids": [], "tick_size": "0.01"}


def test_dolphin_outside_band_skipped_but_cum_counts(monkeypatch):
    monkeypatch.setattr(ct, "fetch_book", _book_at(0.60))
    trader = FakeTrader(None)
    state = _state()
    # A 0.60 fill is outside the 0.35-0.50 trigger band: no copy, but it
    # still counts toward the >=$500 main-position threshold.
    entry = ct.handle_buy(trader, state, _dolphin_row(0.60, 450.0))
    assert entry["result"] == "skipped_outside_price_band"
    assert entry["his_cum_usdc"] == 450.0
    assert trader.placed == []
    # Next fill inside the band pushes cum over $500 and triggers.
    monkeypatch.setattr(ct, "fetch_book", _book_at(0.47))
    monkeypatch.setattr(ct, "fetch_market_end",
                        lambda http, slug: ct.datetime.now(ct.timezone.utc))
    entry = ct.handle_buy(trader, state, _dolphin_row(0.45, 100.0))
    assert entry["result"] == "placed"
    assert trader.placed == [("999", "BUY", 0.47, 5.0)]
    assert state["trial_placed_by_wallet"]["DolphinBaller"] == 1


def test_dolphin_below_main_and_far_settle_skipped(monkeypatch):
    monkeypatch.setattr(ct, "fetch_book", _book_at(0.47))
    trader = FakeTrader(None)
    state = _state()
    entry = ct.handle_buy(trader, state, _dolphin_row(0.45, 100.0))
    assert entry["result"] == "skipped_below_main_size"
    # Main reached but market settles >7 days out: excluded.
    far = ct.datetime.now(ct.timezone.utc) + ct.timedelta(days=30)
    monkeypatch.setattr(ct, "fetch_market_end", lambda http, slug: far)
    entry = ct.handle_buy(trader, state, _dolphin_row(0.45, 500.0))
    assert entry["result"] == "skipped_settle_too_far"
    # Unverified settle date fails closed.
    monkeypatch.setattr(ct, "fetch_market_end", lambda http, slug: None)
    entry = ct.handle_buy(trader, state, _dolphin_row(0.45, 10.0))
    assert entry["result"] == "skipped_unverified_settle_date"
    assert trader.placed == []


def test_dolphin_wallet_exposure_cap(monkeypatch):
    monkeypatch.setattr(ct, "fetch_book", _book_at(0.47))
    monkeypatch.setattr(ct, "fetch_market_end",
                        lambda http, slug: ct.datetime.now(ct.timezone.utc))
    trader = FakeTrader(None)
    state = _state()
    # $10 already open on Dolphin: another ~$2.35 would breach the $12 cap.
    state["positions"]["111"] = {"title": "A", "outcome": "Yes", "slug": "a",
                                 "shares": 25.0, "avg_cost": 0.40,
                                 "wallet": "DolphinBaller"}
    entry = ct.handle_buy(trader, state, _dolphin_row(0.45, 600.0))
    assert entry["result"] == "skipped_wallet_exposure_cap"
    assert trader.placed == []


def test_dolphin_hard_stops_latch():
    state = _state()
    # Cumulative -$8 ends the trial.
    ct.record_trial_result(state, "DolphinBaller", -4.0)
    assert ct.trial_stop_reason(state, "DolphinBaller") is None
    ct.record_trial_result(state, "DolphinBaller", -4.5)
    assert ct.trial_stop_reason(state, "DolphinBaller") == "stop_daily_loss" \
        or ct.trial_stop_reason(state, "DolphinBaller") == "stop_cum_loss"
    # A stopped trial refuses new buys even inside the band.
    entry = ct.handle_buy(FakeTrader(None), state, _dolphin_row(0.45, 600.0))
    assert entry["result"] == "skipped_trial_hard_stop"
    # 7 straight settled losses stop a fresh trial on their own.
    state2 = _state()
    for _ in range(7):
        ct.record_trial_result(state2, "DolphinBaller", -0.5)
    assert ct.trial_stats(state2, "DolphinBaller")["losing_streak"] == 7
    assert ct.trial_stop_reason(state2, "DolphinBaller") == "stop_losing_streak"
    # A win resets the streak; non-trial wallets record nothing.
    state3 = _state()
    ct.record_trial_result(state3, "DolphinBaller", -1.0)
    ct.record_trial_result(state3, "DolphinBaller", 2.0)
    assert ct.trial_stats(state3, "DolphinBaller")["losing_streak"] == 0
    ct.record_trial_result(state3, "Ronaldinfung", -100.0)
    assert "Ronaldinfung" not in state3["trial_stats_by_wallet"]


def test_dolphin_sell_held_to_settlement():
    state = _state()
    state["positions"]["999"] = {"title": "T", "outcome": "Yes", "slug": "s",
                                 "shares": 5.0, "avg_cost": 0.47,
                                 "wallet": "DolphinBaller"}
    row = _dolphin_row(0.60, 100.0)
    row["side"] = "SELL"
    entry = ct.handle_sell(FakeTrader(None), state, row)
    assert entry["result"] == "held_to_settlement"
    assert "999" in state["positions"]


def test_dolphin_spec_shape():
    spec = ct.TARGET_SPEC["DolphinBaller"]
    assert ct.TARGETS["DolphinBaller"] == ct.TARGET_WALLET
    assert (spec["shares"], spec["min_his_price"], spec["max_his_price"],
            spec["min_his_usdc"], spec["max_trial_trades"]) == \
        (5.0, 0.35, 0.50, 500.0, 20)
    assert spec["baseline_id"] != "DolphinBaller"


def test_take_profit_sells_at_95(monkeypatch):
    monkeypatch.setattr(ct, "append_ledger", lambda entry: None)
    monkeypatch.setattr(ct, "fetch_book", lambda http, tok: {
        "asks": [], "bids": [{"price": "0.96", "size": "100"}],
        "tick_size": "0.01"})
    trader = FakeTrader(None)
    state = _state()
    state["positions"]["123"] = {"title": "T", "outcome": "Bucks", "slug": "s",
                                 "shares": 5.0, "avg_cost": 0.46,
                                 "wallet": "DolphinBaller"}
    assert ct.take_profit_check(trader, state) is True
    assert trader.placed == [("123", "SELL", 0.95, 5.0)]
    assert "123" not in state["positions"]


def test_take_profit_holds_below_95(monkeypatch):
    monkeypatch.setattr(ct, "fetch_book", lambda http, tok: {
        "asks": [], "bids": [{"price": "0.94", "size": "100"}],
        "tick_size": "0.01"})
    trader = FakeTrader(None)
    state = _state()
    state["positions"]["123"] = {"title": "T", "outcome": "Bucks", "slug": "s",
                                 "shares": 5.0, "avg_cost": 0.46,
                                 "wallet": "Ronaldinfung"}
    assert ct.take_profit_check(trader, state) is False
    assert trader.placed == []
    assert state["positions"]["123"]["shares"] == 5.0
