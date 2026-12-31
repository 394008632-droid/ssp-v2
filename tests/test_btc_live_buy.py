"""Tests for BTC v6 1U live execution (mock client, never real orders).

Regression: 2026-12-29 first live attempt was rejected with
"invalid amounts, the market buy orders maker amount supports a max
accuracy of 2 decimals" because live_buy sent a share-based limit
order (round(1.10/ask, 2) shares x 2dp cap = 4dp maker amount).
Fix: amount-based MarketOrderArgsV2(amount=1.10, price=cap, FAK)
via create_and_post_market_order.
"""
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import btc_updown_shadow as btc  # noqa: E402


class FakeClient:
    """Records market-order calls; limit-order path must never be used."""

    def __init__(self, responses=None, order=None):
        self.calls = []          # (args, options, order_type)
        self.responses = list(responses or [])
        self.order = order       # get_order return / Exception
        self.get_order_calls = 0

    def create_and_post_order(self, *a, **kw):
        raise AssertionError("share-based limit order must not be used")

    def create_and_post_market_order(self, args, options=None, order_type=None):
        self.calls.append((args, options, order_type))
        resp = self.responses.pop(0) if self.responses else {}
        if isinstance(resp, Exception):
            raise resp
        return resp

    def get_order(self, oid):
        self.get_order_calls += 1
        if isinstance(self.order, Exception):
            raise self.order
        return self.order


def setup_state(monkeypatch, tmp_path, state=None):
    # Live stopped by user 2026-12-31 (LIVE_ENABLED=False in prod);
    # mechanism tests opt back in explicitly.
    monkeypatch.setattr(btc, "LIVE_ENABLED", True)
    monkeypatch.setattr(btc, "LIVE_STATE", tmp_path / "live_state.json")
    monkeypatch.setattr(btc, "LOG", tmp_path / "shadow.jsonl")
    if state is not None:
        (tmp_path / "live_state.json").write_text(json.dumps(state))


def read_log(tmp_path):
    p = tmp_path / "shadow.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def today():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")


NO_SLEEP = lambda *_a: None  # noqa: E731


def test_market_buy_amount_based_filled(monkeypatch, tmp_path):
    setup_state(monkeypatch, tmp_path)
    fake = FakeClient(responses=[{
        "orderID": "oid-1", "takingAmount": "2.0", "makingAmount": "1.10"}])
    btc.live_buy("btc-updown-15m-1", "Up", "tok", 0.55,
                 _client=fake, _sleep=NO_SLEEP)

    assert len(fake.calls) == 1
    args, _options, order_type = fake.calls[0]
    from py_clob_client_v2.clob_types import MarketOrderArgsV2, OrderType
    assert isinstance(args, MarketOrderArgsV2)
    assert args.amount == 1.10            # maker amount: exactly 2dp
    assert args.price == 0.57             # cap = ask + 0.02
    assert args.side == "BUY"
    assert args.order_type == OrderType.FAK
    assert order_type == OrderType.FAK
    assert args.position_id == "tok" and args.token_id is None

    st = btc.live_state()
    assert st["placed"] == 1
    pos = st["positions"]["btc-updown-15m-1"]
    assert pos["shares"] == 2.0 and pos["fill_price"] == 0.55
    assert pos["fill_unknown"] is False and pos["amount"] == 1.10

    rec = read_log(tmp_path)[-1]
    assert rec["type"] == "live_order" and rec["amount"] == 1.10
    assert rec["shares_filled"] == 2.0 and rec["slippage_vs_ask"] == 0.0
    assert rec["placed"] == 1


def test_builder_amounts_satisfy_venue_decimal_limits():
    # The exact rejection: maker >2dp / taker >4dp. Builder output for
    # amount=1.10 at a 2dp cap must stay inside both limits.
    from py_clob_client_v2.order_builder.builder import (
        ROUNDING_CONFIG, OrderBuilder)
    _side, maker, taker = OrderBuilder.get_market_order_amounts(
        None, "BUY", 1.10, 0.57, ROUNDING_CONFIG["0.01"])
    assert maker == 1_100_000                 # $1.10 in 6dp token units
    assert taker % 100 == 0                   # taker shares <= 4dp


def test_unknown_fill_recorded_at_estimate_and_deduped(monkeypatch, tmp_path):
    setup_state(monkeypatch, tmp_path)
    fake = FakeClient(responses=[{"orderID": "oid-2"}],
                      order=RuntimeError("venue timeout"))
    btc.live_buy("slug-a", "Down", "tok", 0.50, _client=fake, _sleep=NO_SLEEP)

    st = btc.live_state()
    assert st["placed"] == 1
    pos = st["positions"]["slug-a"]
    assert pos["fill_unknown"] is True and pos["fill_price"] is None
    assert pos["shares"] == round(1.10 / 0.50, 4)   # conservative record
    assert pos["cap"] == 0.52

    # Dedupe: same slug again must not place a second order.
    btc.live_buy("slug-a", "Down", "tok", 0.50, _client=fake, _sleep=NO_SLEEP)
    assert len(fake.calls) == 1
    assert btc.live_state()["placed"] == 1
    assert read_log(tmp_path)[-1]["why"] == "already_position"


def test_zero_matched_counts_placed_no_position(monkeypatch, tmp_path):
    setup_state(monkeypatch, tmp_path)
    fake = FakeClient(
        responses=[{"orderID": "oid-3", "takingAmount": "0",
                    "makingAmount": "0"}],
        order={"size_matched": "0"})
    btc.live_buy("slug-b", "Up", "tok", 0.60, _client=fake, _sleep=NO_SLEEP)
    st = btc.live_state()
    assert st["placed"] == 1 and st["positions"] == {}
    rec = read_log(tmp_path)[-1]
    assert rec["type"] == "live_order" and rec["shares_filled"] == 0.0


def test_invalid_amounts_error_no_retry_no_placed(monkeypatch, tmp_path):
    setup_state(monkeypatch, tmp_path)
    fake = FakeClient(responses=[RuntimeError(
        "invalid amounts, the market buy orders maker amount supports "
        "a max accuracy of 2 decimals, taker amount a max of 4 decimals")])
    btc.live_buy("slug-c", "Up", "tok", 0.55, _client=fake, _sleep=NO_SLEEP)
    assert len(fake.calls) == 1          # no token_id retry on this error
    st = btc.live_state()
    assert st["placed"] == 0 and st["positions"] == {}
    assert read_log(tmp_path)[-1]["type"] == "live_error"


def test_route_fallback_to_token_id(monkeypatch, tmp_path):
    setup_state(monkeypatch, tmp_path)
    fake = FakeClient(responses=[
        RuntimeError("invalid order version"),
        {"orderID": "oid-4", "takingAmount": "2.0", "makingAmount": "1.10"}])
    btc.live_buy("slug-d", "Up", "tok", 0.55, _client=fake, _sleep=NO_SLEEP)
    assert len(fake.calls) == 2
    assert fake.calls[1][0].token_id == "tok"
    assert fake.calls[1][0].position_id is None
    assert btc.live_state()["placed"] == 1


def test_caps_block_before_any_order(monkeypatch, tmp_path):
    fake = FakeClient()
    setup_state(monkeypatch, tmp_path,
                {"placed": 50, "daily_pnl": {}, "positions": {}})
    btc.live_buy("slug-e", "Up", "tok", 0.55, _client=fake, _sleep=NO_SLEEP)
    assert fake.calls == []
    assert read_log(tmp_path)[-1]["why"] == "trial_50_done"

    setup_state(monkeypatch, tmp_path,
                {"placed": 3, "daily_pnl": {today(): -5.0}, "positions": {}})
    btc.live_buy("slug-f", "Up", "tok", 0.55, _client=fake, _sleep=NO_SLEEP)
    assert fake.calls == []
    assert read_log(tmp_path)[-1]["why"] == "daily_loss_cap"


def test_settle_deducts_fee_and_updates_daily_pnl(monkeypatch, tmp_path):
    setup_state(monkeypatch, tmp_path)
    fake = FakeClient(responses=[{
        "orderID": "oid-5", "takingAmount": "2.0", "makingAmount": "1.10"}])
    btc.live_buy("slug-g", "Up", "tok", 0.55, _client=fake, _sleep=NO_SLEEP)
    btc.live_settle("slug-g", "Up")
    st = btc.live_state()
    assert st["positions"] == {}
    # 2 shares @0.55 win: 2*0.45 - fee(0.05*0.55*0.45*2=0.02475)
    assert st["daily_pnl"][today()] == round(0.90 - 0.02475, 4)
    rec = read_log(tmp_path)[-1]
    assert rec["type"] == "live_settle" and rec["won"] is True
    assert rec["pnl_basis"] == "fill_price"


def test_live_disabled_by_default_no_order(monkeypatch, tmp_path):
    # User stopped BTC live 2026-12-31: default must refuse orders.
    assert btc.LIVE_ENABLED is False
    monkeypatch.setattr(btc, "LIVE_STATE", tmp_path / "live_state.json")
    monkeypatch.setattr(btc, "LOG", tmp_path / "shadow.jsonl")
    fake = FakeClient()
    btc.live_buy("slug-off", "Up", "tok", 0.55, _client=fake, _sleep=NO_SLEEP)
    assert fake.calls == []
    assert read_log(tmp_path)[-1]["why"] == "live_disabled_user"
