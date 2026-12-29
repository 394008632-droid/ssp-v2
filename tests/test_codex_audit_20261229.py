"""Codex audit 2026-12-29 regressions: H1-H4, M1-M2 (mocked, no orders)."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import btc_updown_shadow as btc
import copy_trader as ct
from tests.test_live_trading import _convert_setup


# H1: convert fail-closed when size_matched missing
def test_convert_missing_matched_pre_cancel_not_converting(tmp_path):
    fake, trader, now = _convert_setup(tmp_path, kickoff_minutes=20)
    fake.orders["fake-order-0"] = {"id": "fake-order-0", "status": "live"}
    summary = trader.convert_due_makers(now=now)
    assert summary["converted"] == 0
    assert fake.cancelled == [] and fake.posted == []
    assert "missing size_matched" in summary["skipped"][0]


def test_convert_missing_matched_post_cancel_not_rebuying(tmp_path, monkeypatch):
    fake, trader, now = _convert_setup(tmp_path, kickoff_minutes=20)
    orig_cancel = fake.cancel_order

    def cancel_then_drop_matched(payload):
        out = orig_cancel(payload)
        fake.orders["fake-order-0"] = {"id": "fake-order-0", "status": "cancelled"}
        return out

    monkeypatch.setattr(fake, "cancel_order", cancel_then_drop_matched)
    summary = trader.convert_due_makers(now=now)
    assert summary["converted"] == 0
    assert fake.posted == []
    assert any("post-cancel fill unknown" in s for s in summary["skipped"])


# H2: BTC corrupt state refuses, missing initializes, save atomic
def test_btc_corrupt_state_refuses_order(monkeypatch, tmp_path):
    monkeypatch.setattr(btc, "LIVE_STATE", tmp_path / "live_state.json")
    monkeypatch.setattr(btc, "LOG", tmp_path / "shadow.jsonl")
    (tmp_path / "live_state.json").write_text("{corrupt")
    with pytest.raises(btc.LiveStateCorrupt):
        btc.live_state()

    class Fake:
        calls = 0

        def create_and_post_market_order(self, *a, **k):
            Fake.calls += 1
            raise AssertionError("must not order on corrupt state")

    btc.live_buy("slug-x", "Up", "tok", 0.55, _client=Fake(),
                 _sleep=lambda *_: None)
    assert Fake.calls == 0
    rec = json.loads((tmp_path / "shadow.jsonl").read_text().splitlines()[-1])
    assert rec["type"] == "live_error" and "corrupt" in rec["err"]
    # corrupt file untouched (caps not reset)
    assert (tmp_path / "live_state.json").read_text() == "{corrupt"


def test_btc_missing_state_initializes_and_save_atomic(monkeypatch, tmp_path):
    monkeypatch.setattr(btc, "LIVE_STATE", tmp_path / "live_state.json")
    assert btc.live_state() == {"placed": 0, "daily_pnl": {}, "positions": {}}
    btc.save_live({"placed": 6, "daily_pnl": {}, "positions": {}})
    assert btc.live_state()["placed"] == 6
    assert not (tmp_path / "live_state.json.tmp").exists()
    (tmp_path / "live_state.json").write_text('{"placed": "6"}')
    with pytest.raises(btc.LiveStateCorrupt):
        btc.live_state()


# H4: copy state corrupt raises, missing is first start
def test_copy_corrupt_state_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(ct, "STATE_PATH", tmp_path / "state.json")
    assert ct.load_state() is None
    (tmp_path / "state.json").write_text("{corrupt")
    with pytest.raises(ct.StateCorrupt):
        ct.load_state()
    (tmp_path / "state.json").write_text('{"seen": []}')
    with pytest.raises(ct.StateCorrupt):
        ct.load_state()
    (tmp_path / "state.json").write_text('{"seen": [], "positions": {}}')
    assert ct.load_state()["positions"] == {}


# H3: pending journal reserve / guard / restart reconcile
def test_copy_pending_journal_blocks_and_reconciles(monkeypatch, tmp_path):
    monkeypatch.setattr(ct, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(ct, "OUT_DIR", tmp_path)
    state = {"seen": [], "positions": {}, "realized_by_day": {},
             "_pending_journal": True}
    row = {"token_id": "123", "side": "BUY", "price": 0.5, "size": 1000,
           "title": "T", "outcome": "Yes", "slug": "s", "outcome_index": 0,
           "timestamp": 9999999999, "transaction_hash": "0x1",
           "_wallet": "Ronaldinfung", "usdc_size": 600}
    state["seen"].append(ct.signal_key(row))
    ct.reserve_pending(state, row, "BUY", 25.0, 0.52)
    on_disk = json.loads((tmp_path / "state.json").read_text())
    assert on_disk["pending_intent"]["signal_key"] == ct.signal_key(row)
    # in-process guard: no second order while outcome unknown
    entry = ct.handle_buy(object(), state, dict(row))
    assert entry["result"] == "skipped_pending_unconfirmed"
    # restart: parked, seen retained, never re-sent
    pending = ct.reconcile_pending_on_start(state)
    assert pending["token_id"] == "123"
    assert "pending_intent" not in state
    assert state["pending_unconfirmed"][0]["slug"] == "s"
    assert ct.signal_key(row) in state["seen"]


# M1: order lock mutual exclusion across open file descriptions
def test_cross_line_order_lock_excludes_second_holder(tmp_path):
    from soccer_signal_pipeline.order_lock import cross_line_order_lock
    (tmp_path / "copytrade_dolphin").mkdir()
    with cross_line_order_lock(tmp_path):
        with pytest.raises(TimeoutError):
            with cross_line_order_lock(tmp_path, timeout_s=0.2):
                pass
    with cross_line_order_lock(tmp_path, timeout_s=0.2):
        pass


# M2: injuries meta distinguishes empty/unmatched from no absences
def test_injuries_meta_empty_and_unmatched(monkeypatch):
    from soccer_signal_pipeline import injuries_api as ia
    monkeypatch.setattr(ia, "fpl_absences_lines", lambda h, a: [])
    monkeypatch.setattr(ia, "_fetch_injuries", lambda d: [])
    monkeypatch.setattr(ia, "bsd_absences_lines", lambda h, a, d: [])
    block, meta = ia.injuries_block_with_meta("Arsenal", "Chelsea",
                                              "epl-ars-che-2026-12-30")
    assert "No API-Football" in block
    assert meta["matched"] is False and meta["reason"] == "all_sources_empty"

    rows = [{"team": {"name": "Arsenal"},
             "player": {"name": "Saka", "type": "Injury", "reason": "Knee"}}]
    monkeypatch.setattr(ia, "_fetch_injuries", lambda d: rows)
    block, meta = ia.injuries_block_with_meta("Arsenal", "Chelsea",
                                              "epl-ars-che-2026-12-30")
    assert "Saka" in block and meta["matched_home"] is True
    assert meta["matched_away"] is False and meta["reason"] == "team_unmatched"
    assert meta["entries"] == 1


def test_espn_injuries_meta(monkeypatch):
    from soccer_signal_pipeline import injuries_api as ia
    monkeypatch.setattr(ia, "_fetch_espn_nba_injuries", lambda: [])
    block, meta = ia.espn_nba_injuries_block_with_meta("Lakers", "Celtics")
    assert meta["reason"] == "feed_empty" and meta["matched"] is False
    rows = [{"displayName": "Los Angeles Lakers", "injuries": [
        {"athlete": {"displayName": "A"}, "status": "Out",
         "shortComment": "knee"}]},
        {"displayName": "Boston Celtics", "injuries": []}]
    monkeypatch.setattr(ia, "_fetch_espn_nba_injuries", lambda: rows)
    block, meta = ia.espn_nba_injuries_block_with_meta("Lakers", "Celtics")
    assert meta["matched"] is True and meta["entries"] == 1
