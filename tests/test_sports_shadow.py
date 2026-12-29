"""Tests for sports_shadow (read-only CLV / soccer A/B / NBA sharp skeleton)."""
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sports_shadow import (  # noqa: E402
    Shadow, ab_evaluate, derive_fill_status, devig_two_way, flat_pnl,
    match_sharp_event, parse_total_settlement, pick_main_total,
)

NOW = datetime(2026, 12, 29, 2, 45, tzinfo=UTC)


def test_fill_status_vocabulary():
    ko = NOW + timedelta(hours=1)
    assert derive_fill_status(None, ko, NOW)["fill_status"] == "sim_only"
    assert derive_fill_status(
        {"convert_blocked_reason": "convert_ask_above_hard_cap"}, ko, NOW
    )["fill_status"] == "convert_blocked"
    assert derive_fill_status(
        {"blocked_reason": "soccer_live_paused_user_20261229"}, ko, NOW
    )["fill_status"] == "blocked"
    assert derive_fill_status(
        {"converted_from_order_id": "x", "limit_price": 0.59,
         "filled_shares": 5}, ko, NOW)["fill_status"] == "converted"
    assert derive_fill_status(
        {"order_id": "x", "limit_price": 0.39, "filled_shares": 5}, ko, NOW
    )["fill_price"] == 0.39
    assert derive_fill_status(
        {"order_id": "x", "filled_shares": 0}, NOW - timedelta(minutes=1), NOW
    )["fill_status"] == "unfilled"


def test_ab_evaluate_raw_reconstruction():
    pred = {"slug": "epl-a-b-2026-12-30", "match": "A vs B", "side": "home",
            "entry_price": 0.43, "model_prob": 0.4589, "market_prob": 0.425,
            "edge": 0.0139, "kickoff": "2026-12-30T15:00:00+00:00",
            "made_at": "2026-12-29T03:00:00+00:00", "stats_source": "bsd"}
    ev = ab_evaluate(pred)
    assert ev["B"]["selected"] is True
    # raw = 0.425 + (0.4589-0.425)/0.25 = 0.5606
    assert abs(ev["A"]["prob"] - 0.5606) < 1e-6
    assert ev["A"]["selected"] is True
    assert "bsd_input_not_removed" in ev["A"]["basis"]
    assert ab_evaluate({**pred, "side": "away"}) is None
    assert ab_evaluate({**pred, "entry_price": 0.30}) is None
    assert flat_pnl(0.43, True) == 5.7
    assert flat_pnl(0.43, False) == -4.3


def test_sharp_devig_and_match():
    fair_a, fair_b = devig_two_way(2.0, 2.0)
    assert fair_a == fair_b == 0.5
    events = [{"id": "e1", "away_team": "Timberwolves", "home_team": "Nuggets",
               "commence_time": "2026-12-29T03:30:00Z",
               "bookmakers": [{"key": "pinnacle", "last_update": "2026-12-29T02:40:00Z",
                               "markets": [{"key": "h2h", "outcomes": [
                                   {"name": "Timberwolves", "price": 2.9},
                                   {"name": "Nuggets", "price": 1.45}]}]}]}]
    matched = match_sharp_event(
        {"away_team": "Timberwolves", "home_team": "Nuggets"}, events)
    assert matched and matched["sharp_fair_away"] < matched["sharp_fair_home"]
    assert abs(matched["sharp_fair_away"] + matched["sharp_fair_home"] - 1) < 1e-6
    assert match_sharp_event({"away_team": "Lakers", "home_team": "Nuggets"},
                             events) is None


class FakeResp:
    def __init__(self, payload):
        self._payload = payload
        self.headers = {}

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeClient:
    def get(self, url, params=None, timeout=None):
        if url.endswith("/book"):
            return FakeResp({"bids": [{"price": "0.33", "size": "100"}],
                             "asks": [{"price": "0.35", "size": "100"}]})
        raise AssertionError(url)


def _write(path: Path, rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_end_to_end_snapshot_and_ab(tmp_path):
    kickoff = NOW + timedelta(minutes=5)  # inside t_5 window
    _write(tmp_path / "signals_nba_away_shadow" / "predictions.jsonl", [{
        "slug": "nba-min-den-2026-12-28", "match": "Timberwolves vs Nuggets",
        "away_team": "Timberwolves", "home_team": "Nuggets", "side": "away",
        "away_ask": 0.35, "entry_price": 0.34, "model_prob": 0.40,
        "made_at": "2026-12-29T02:40:00+00:00", "kickoff": kickoff.isoformat()}])
    _write(tmp_path / "signals_nba_away_shadow" / "live_orders.jsonl", [{
        "slug": "nba-min-den-2026-12-28", "side": "away", "token_id": "tok1",
        "convert_blocked_reason": "convert_ask_above_hard_cap"}])
    _write(tmp_path / "signals" / "predictions.jsonl", [{
        "slug": "epl-a-b-2026-12-29", "match": "A vs B", "side": "home",
        "entry_price": 0.43, "model_prob": 0.4589, "market_prob": 0.425,
        "edge": 0.0139, "made_at": "2026-12-29T02:46:00+00:00",
        "kickoff": (NOW + timedelta(hours=3)).isoformat(),
        "stats_source": "bsd"}])
    shadow = Shadow(root=tmp_path, client=FakeClient())
    shadow.state["started_at"] = "2026-12-29T02:45:00+00:00"
    result = shadow.cycle(at=NOW + timedelta(minutes=1))
    assert result["snapshots_taken"] >= 1
    sig = next(iter(shadow.state["signals"].values()))
    nba_sig = [s for s in shadow.state["signals"].values()
               if s["line"] == "nba_reverse_away"][0]
    assert nba_sig["snapshots"]["t_5"]["mid"] == 0.34
    assert nba_sig["fill"]["fill_status"] == "convert_blocked"
    assert shadow.ab_state["summary"]["A"]["selected"] == 1
    assert shadow.ab_state["summary"]["B"]["selected"] == 1
    assert (tmp_path / "clv" / "clv_log.jsonl").exists()
    assert (tmp_path / "soccer_ab" / "state.json").exists()
    # sharp: no key in tmp env -> blocked, skeleton records reason
    assert shadow.sharp_state["status"] in ("blocked_no_key", "active",
                                            "key_present_no_upcoming_nba_signal")
    _ = sig


def _total_market(line, under_price, volume=100):
    return {"slug": f"nba-chi-atl-2026-12-29-total-{str(line).replace('.', 'pt')}",
            "sportsMarketType": "totals", "line": line,
            "outcomes": '["Over", "Under"]',
            "outcomePrices": json.dumps([str(1 - under_price), str(under_price)]),
            "clobTokenIds": json.dumps([f"over{line}", f"under{line}"]),
            "volumeNum": volume}


def test_h1_pick_main_total_and_settlement():
    markets = [_total_market(228.5, 0.39), _total_market(232.5, 0.475, 4815),
               _total_market(234.5, 0.525),
               {"slug": "x-1h-total", "sportsMarketType": "first_half_totals",
                "line": 112.5, "outcomes": '["Over", "Under"]',
                "outcomePrices": '["0.5", "0.5"]',
                "clobTokenIds": '["a", "b"]'}]
    main = pick_main_total(markets)
    assert main["line"] == 232.5 and main["under_token_id"] == "under232.5"
    assert pick_main_total([]) is None
    won = {**_total_market(232.5, 1.0), "closed": True}
    assert parse_total_settlement(won)["under_won"] is True
    lost = {**_total_market(232.5, 0.0), "closed": True}
    assert parse_total_settlement(lost)["under_won"] is False
    void = {**_total_market(232.5, 0.5), "closed": True}
    assert parse_total_settlement(void)["outcome"] == "void"
    assert parse_total_settlement(_total_market(232.5, 0.5)) is None


class H1FakeClient:
    """Gamma discovery/event/market + CLOB book, all mocked; no orders."""

    def __init__(self, tipoff):
        self.tipoff = tipoff
        self.book_calls = 0

    def get(self, url, params=None, timeout=None):
        params = params or {}
        if url.endswith("/book"):
            self.book_calls += 1
            # t30 ask 0.50 (qualified), t5 mid 0.52 -> CLV +0.02
            if self.book_calls == 1:
                return FakeResp({"bids": [{"price": "0.48", "size": "100"}],
                                 "asks": [{"price": "0.50", "size": "100"}]})
            return FakeResp({"bids": [{"price": "0.51", "size": "100"}],
                             "asks": [{"price": "0.53", "size": "100"}]})
        if url.endswith("/events") and params.get("tag_slug") == "nba":
            return FakeResp([{"slug": "nba-chi-atl-2026-12-29",
                              "title": "Bulls vs. Hawks",
                              "endDate": self.tipoff.isoformat()},
                             {"slug": "nba-mvp-2026", "title": "MVP",
                              "endDate": self.tipoff.isoformat()}])
        if url.endswith("/events") and params.get("slug"):
            return FakeResp([{"slug": params["slug"], "markets": [
                _total_market(228.5, 0.39), _total_market(232.5, 0.475, 4815),
                _total_market(236.5, 0.57)]}])
        if url.endswith("/markets"):
            return FakeResp([{**_total_market(232.5, 1.0), "closed": True}])
        raise AssertionError(url)


def test_h1_end_to_end_record_t5_settle(tmp_path):
    tipoff = NOW + timedelta(minutes=30)
    shadow = Shadow(root=tmp_path, client=H1FakeClient(tipoff))
    shadow.state["started_at"] = NOW.isoformat()
    out = shadow.h1_cycle(NOW)  # inside 35-25m t30 window
    assert out["discovered"] == 1 and out["recorded"] == 1
    game = shadow.h1_state["games"]["nba-chi-atl-2026-12-29"]
    assert game["line"] == 232.5
    assert game["t30"]["ask"] == 0.50 and game["t30"]["qualified"] is True
    assert game["t30"]["minutes_to_tipoff"] == 30.0
    # dedupe: same window again does not re-record
    shadow.h1_cycle(NOW + timedelta(minutes=1))
    assert shadow.client.book_calls == 1
    # t5 window
    shadow.h1_cycle(tipoff - timedelta(minutes=5))
    assert game["t5"]["mid"] == 0.52
    # settlement backfill after tipoff+3h
    shadow.h1_cycle(tipoff + timedelta(hours=4))
    assert game["settlement"]["under_won"] is True
    assert game["settlement"]["flat10_pnl"] == 5.0
    shadow.save_all()
    summary = shadow.h1_state["summary"]
    assert summary["qualified"]["settled"] == 1
    assert summary["qualified"]["roi"] == 1.0
    assert summary["qualified"]["avg_clv"] == 0.02
    assert (tmp_path / "under_h1" / "under_h1_log.jsonl").exists()
    assert (tmp_path / "under_h1" / "state.json").exists()


def test_h1_missing_when_discovered_late(tmp_path):
    tipoff = NOW + timedelta(minutes=10)  # t30 window already passed
    shadow = Shadow(root=tmp_path, client=H1FakeClient(tipoff))
    shadow.state["started_at"] = NOW.isoformat()
    shadow.h1_cycle(NOW)
    game = shadow.h1_state["games"]["nba-chi-atl-2026-12-29"]
    assert game["t30"]["source"] == "missing"
    assert game["t30"]["missing_reason"] == "discovered_after_window"
