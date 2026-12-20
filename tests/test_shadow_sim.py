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
