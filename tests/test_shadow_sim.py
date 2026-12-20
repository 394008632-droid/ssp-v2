"""Shadow sim audit boundary: PENDING_AUDIT -> CONFIRMED / FALSE_POSITIVE."""
import time

from shadow_sim import (AUDIT_TIMEOUT_S, CONFIRMED, FALSE_POSITIVE,
                        PENDING_AUDIT, Sim, bucket_of)

META = {"tok": {"slug": "nfl-ind-ten-team-tds", "outcome": "Under",
                "kind": "ou", "pool": "target",
                "title": "Titans Total Touchdowns: O/U 2.5",
                "liquidity": 1.36}}


def _sim_with_pending_audit(events):
    sim = Sim(META, log_fn=events.append)
    sim.on_book("tok", asks=[], bids=[{"price": "0.02", "size": "0"}])
    sim.on_price_change("tok", {"price": 0.02, "side": "BUY", "size": 124})
    sim.on_trade("tok", 0.02, "SELL", 200)  # eats queue, fills us 76
    assert sim.positions["tok"]["state"] == PENDING_AUDIT
    return sim


def _fill(pos, **kw):
    rec = {"source": "data_api", "side": "BUY", "token": "tok",
           "price": 0.02, "size": 124, "wallet": "tmills-149",
           "tx_hash": "0xabc", "trade_ts": pos["first_seen_ts"] + 30,
           "audit_lag_s": 45.0}
    rec.update(kw)
    return rec


def test_bucket_total_touchdowns():
    assert bucket_of(META["tok"]) == "ou_touchdown_under"
    assert bucket_of({"title": "X Passing Touchdowns O/U 0.5",
                      "kind": "ou"}) == "ou_touchdown_under"
    assert bucket_of({"title": "2H Spread: Titans (-1.5)",
                      "kind": "spread"}) == "spread"


def test_pending_audit_books_nothing_until_confirmed():
    events = []
    sim = _sim_with_pending_audit(events)
    assert sim.cash == 98.0 and sim.realized == 0.0  # not booked
    pos = sim.positions["tok"]
    assert sim.reconcile_wallet_fills([_fill(pos)]) == 1
    assert pos["state"] == CONFIRMED
    assert abs(sim.cash - (98.0 - 76 * 0.02)) < 1e-9
    conf = [e for e in events if e["event"] == "sim_audit_confirmed"][0]
    assert conf["entry_lead_time_s"] == 30.0
    assert conf["bucket"] == "ou_touchdown_under"
    # Same fill never confirms twice.
    assert sim.reconcile_wallet_fills([_fill(pos)]) == 0


def test_reconcile_rejects_wrong_source_side_price_window():
    events = []
    sim = _sim_with_pending_audit(events)
    pos = sim.positions["tok"]
    bad = [_fill(pos, source="rtds"),
           _fill(pos, side="SELL", tx_hash="0x2"),
           _fill(pos, price=0.50, tx_hash="0x3"),
           _fill(pos, token="other", tx_hash="0x4"),
           _fill(pos, tx_hash="0x5",
                 trade_ts=pos["buy_ts"] + AUDIT_TIMEOUT_S + 60)]
    assert sim.reconcile_wallet_fills(bad) == 0
    assert pos["state"] == PENDING_AUDIT


def test_false_positive_timeout_books_nothing():
    events = []
    sim = _sim_with_pending_audit(events)
    pos = sim.positions["tok"]
    # Provisional exit during audit, then no confirmation ever comes.
    sim.on_trade("tok", 0.98, "BUY", 76)
    assert pos["provisional_exit"]["shares"] == 76
    expired = sim.sweep_audit_timeouts(
        now=pos["buy_ts"] + AUDIT_TIMEOUT_S + 1)
    assert expired == 1
    assert "tok" not in sim.positions
    assert sim.false_positives == 1
    assert sim.cash == 98.0 and sim.realized == 0.0
    fp = [e for e in events if e["event"] == "sim_false_positive"][0]
    assert fp["state"] == FALSE_POSITIVE
    assert fp["had_provisional_exit"] is True
    assert fp["bucket"] == "ou_touchdown_under"


def test_provisional_exit_merges_on_confirm():
    events = []
    sim = _sim_with_pending_audit(events)
    pos = sim.positions["tok"]
    sim.on_price_change("tok", {"price": 0.98, "side": "SELL", "size": 124})
    assert pos["exit_first_seen_ts"] is not None
    sim.on_trade("tok", 0.98, "BUY", 76)   # provisional, unbooked
    assert sim.cash == 98.0 and sim.realized == 0.0
    assert sim.reconcile_wallet_fills([_fill(pos)]) == 1
    assert "tok" not in sim.positions
    assert abs(sim.realized - 76 * 0.96) < 1e-9
    sell = [e for e in events if e["event"] == "sim_sell_fill"][0]
    assert sell["provisional_merged"] is True
    assert sell["instant_fill_unobservable"] is False


def test_instant_fill_unobservable_without_exit_first_seen():
    events = []
    sim = _sim_with_pending_audit(events)
    pos = sim.positions["tok"]
    sim.reconcile_wallet_fills([_fill(pos)])
    sim.on_trade("tok", 0.98, "BUY", 76)  # never saw 0.98 rest
    sell = [e for e in events if e["event"] == "sim_sell_fill"][0]
    assert sell["instant_fill_unobservable"] is True
    assert sell["exit_lead_time_s"] is None


def test_baseline_reset_voids_pending_and_stock_stays_silent():
    events = []
    sim = Sim(META, log_fn=events.append)
    # Unseeded stock level must not fire a signal.
    sim.on_price_change("tok", {"price": 0.02, "side": "BUY", "size": 250})
    assert "tok" not in sim.pending
    assert sim.suppressed_unseeded == 1
    # Baseline snapshot with resting 250: re-report stays silent.
    sim.on_book("tok", asks=[{"price": "0.98", "size": "300"}],
                bids=[{"price": "0.02", "size": "250"}])
    sim.on_price_change("tok", {"price": 0.02, "side": "BUY", "size": 250})
    assert "tok" not in sim.pending
    # A real increment fires; seq gap then voids it + clears baselines.
    sim.on_price_change("tok", {"price": 0.02, "side": "BUY", "size": 374})
    assert "tok" in sim.pending
    assert sim.pending["tok"]["first_seen_ts"] is not None
    assert sim.pending["tok"]["coverage_complete"] is True
    sim.on_seq_gap("tok")
    assert "tok" not in sim.pending
    assert "tok" not in sim.seeded
    assert "tok" not in sim.sell_levels and "tok" not in sim.buy_levels
    # After reset, stock levels re-seed silently again.
    sim.on_price_change("tok", {"price": 0.02, "side": "BUY", "size": 374})
    assert "tok" not in sim.pending


def test_epoch_change_clears_sell_baseline():
    events = []
    sim = Sim(META, log_fn=events.append)
    sim.on_book("tok", asks=[{"price": "0.98", "size": "300"}])
    assert sim.on_epoch("tok", 1) is False
    assert sim.on_epoch("tok", 2) is True
    assert "tok" not in sim.sell_levels
    assert "tok" not in sim.seeded


def test_fixed_shadow_shares_and_complement_guard():
    events = []
    sim = Sim(META, log_fn=events.append)
    sim.on_book("tok", bids=[{"price": "0.02", "size": "0"}])
    sim.on_price_change("tok", {"price": 0.02, "side": "BUY",
                                "size": 1302})
    assert "tok" in sim.pending
    sim.on_trade("tok", 0.02, "SELL", 5000, now=1000.0)
    assert sim.positions["tok"]["shares"] == 100.0  # fixed caliber
    # Complement token (not in meta) never creates state/signals.
    sim.on_price_change("other", {"price": 0.02, "side": "BUY",
                                  "size": 350})
    assert "other" not in sim.pending


def test_complement_mirror_price_band_translation():
    events = []
    meta = {"tok": {**META["tok"], "complement_token": "comp"}}
    sim = Sim(meta, log_fn=events.append)
    # Complement book seeds pooled baseline: comp asks @0.98 are
    # pooled bids @0.02.
    sim.on_book("comp", asks=[{"price": "0.98", "size": "10"}],
                bids=[{"price": "0.02", "size": "5"}])
    assert "tok" in sim.seeded and sim.buy_levels["tok"] == 10.0
    assert sim.sell_levels["tok"] == 5.0
    # Complement SELL @0.98 increment = pooled BUY @0.02 signal.
    sim.on_price_change("comp", {"price": 0.98, "side": "SELL",
                                 "size": 121})
    assert "tok" in sim.pending
    # Complement BUY @0.98 trade = taker SELL @0.02 eating queue.
    sim.on_trade("comp", 0.98, "BUY", 500, now=1000.0)
    assert sim.positions["tok"]["state"] == PENDING_AUDIT
    # Out-of-band complement event creates no state.
    sim.on_price_change("comp", {"price": 0.50, "side": "BUY",
                                 "size": 999})
    assert "comp" not in sim.pending and "comp" not in sim.seeded


def test_concurrency_cap_counts_slots_plus_positions():
    events = []
    meta = {f"t{i}": {"slug": f"s{i}", "kind": "spread",
                      "pool": "target", "title": "x"}
            for i in range(60)}
    sim = Sim(meta, log_fn=events.append)
    for i in range(60):
        sim.on_book(f"t{i}", bids=[{"price": "0.02", "size": "0"}])
        sim.on_price_change(f"t{i}", {"price": 0.02, "side": "BUY",
                                      "size": 100})
    # 49 = pending order slots + positions combined.
    assert len(sim.pending) == 49 and len(sim.positions) == 0
    rej = [e for e in events if e["event"] == "cash_cap_rejected"]
    assert rej and rej[0]["cap_kind"] == \
        "pending_slots_plus_positions"
    assert rej[0]["pending_slots"] == 49


def test_exit_below_098_observed_not_booked_fixed():
    events = []
    sim = _sim_with_pending_audit(events)
    pos = sim.positions["tok"]
    sim.reconcile_wallet_fills([_fill(pos)])
    # 0.97 exit increment + print: distribution only, fixed 0.98
    # shadow sell does NOT fill, position stays.
    sim.on_price_change("tok", {"price": 0.97, "side": "SELL",
                                "size": 1288})
    assert pos["exit_first_seen_price"] == 0.97
    sim.on_trade("tok", 0.97, "BUY", 76)
    assert "tok" in sim.positions and sim.realized == 0.0
    assert sim.exit_stats["below_098_exit_observed"] == 1
    assert sim.exit_stats["actual_exit_price_counts"] == {"0.97": 1}
    obs = [e for e in events
           if e["event"] == "exit_below_098_observed"][0]
    assert obs["fixed_exit_price"] == 0.98
    # Fixed 0.98 then fills and books at 0.98 only.
    sim.on_trade("tok", 0.98, "BUY", 76)
    assert "tok" not in sim.positions
    assert sim.exit_stats["fixed_098_fills"] == 1


def test_exit_levels_per_token_isolation_and_reset():
    # Regression 2026-12-20: flat (token, price) exit_levels was
    # scanned in full per book snapshot -> CPU saturation ->
    # ping timeouts -> reconnect flood. Per-token dict now.
    events = []
    meta = dict(META)
    meta["tok2"] = dict(META["tok"], slug="other")
    sim = Sim(meta, log_fn=events.append)
    sim.on_book("tok", asks=[{"price": "0.97", "size": "500"},
                             {"price": "0.98", "size": "25"}],
                bids=[{"price": "0.02", "size": "0"}])
    sim.on_book("tok2", asks=[{"price": "0.95", "size": "10"}],
                bids=[])
    assert sim.exit_levels["tok"] == {0.97: 500.0, 0.98: 25.0}
    assert sim.exit_levels["tok2"] == {0.95: 10.0}
    # Re-seeding tok must not touch tok2's levels.
    sim.on_book("tok", asks=[{"price": "0.99", "size": "7"}], bids=[])
    assert sim.exit_levels["tok"] == {0.99: 7.0}
    assert sim.exit_levels["tok2"] == {0.95: 10.0}
    # Price change updates only its own token bucket.
    sim.on_price_change("tok2", {"price": 0.96, "side": "SELL",
                                 "size": 42})
    assert sim.exit_levels["tok2"][0.96] == 42.0
    assert 0.96 not in sim.exit_levels["tok"]


def test_reset_shard_baselines_voids_pending_keeps_positions():
    events = []
    sim = _sim_with_pending_audit(events)  # tok has a position
    sim.on_book("tok", asks=[], bids=[{"price": "0.02", "size": "0"}])
    sim.pending["tok2"] = {"signal_ts": 0, "size": 100}
    sim.seeded.add("tok2")
    voided = sim.reset_shard_baselines(["tok", "tok2"],
                                       "shard_reconnect")
    assert voided == 1
    assert "tok2" not in sim.pending and "tok2" not in sim.seeded
    assert "tok" in sim.positions  # positions keep monitoring
    assert sim.stats["voided_pending_reconnect"] == 1
    rec = [e for e in events
           if e["event"] == "baseline_reset_shard"][0]
    assert rec["voided_pending"] == 1 and rec["tokens"] == 2
    # Stock 0.02 after reseed stays silent (baseline, no signal).
    sim.on_book("tok2", asks=[],
                bids=[{"price": "0.02", "size": "300"}])
    sim.on_price_change("tok2", {"price": 0.02, "side": "BUY",
                                 "size": 300})
    assert "tok2" not in sim.pending
