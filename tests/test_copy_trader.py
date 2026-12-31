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
