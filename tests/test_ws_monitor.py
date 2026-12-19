"""WS shadow monitor: delta tracking, fingerprint, joint grade."""
import time

from ws_monitor import LevelTracker, fingerprint_match, grade


def test_repeated_level_size_is_not_a_new_order():
    t = LevelTracker()
    t.seed_book("tok", [{"price": "0.02", "size": "100"}], [])
    # Same aggregate size re-reported on book touches -> delta 0.
    assert t.apply_change("tok", "BUY", 0.02, 100.0) == 0.0
    assert t.apply_change("tok", "BUY", 0.02, 100.0) == 0.0


def test_first_sighting_is_baseline_not_signal():
    t = LevelTracker()
    assert t.apply_change("tok", "BUY", 0.02, 250.0) is None
    assert t.apply_change("tok", "BUY", 0.02, 500.0) == 250.0


def test_delta_after_seed():
    t = LevelTracker()
    t.seed_book("tok", [{"price": "0.02", "size": "93"}], [])
    assert t.apply_change("tok", "BUY", 0.02, 343.0) == 250.0
    assert t.apply_change("tok", "BUY", 0.02, 93.0) == -250.0


def test_fingerprint_tiers_and_tmills_range():
    assert fingerprint_match(250.0) == "tier_250"
    assert fingerprint_match(300.4) == "tier_300"
    assert fingerprint_match(1302.0) == "tier_1302"
    assert fingerprint_match(107.0) == "tmills_100_130"
    assert fingerprint_match(160.0) is None
    assert fingerprint_match(93.0) is None


def test_joint_grade_size_alone_is_not_high():
    now = time.time()
    thin_soon = {"liquidity": 5.0, "end_ts": now + 3 * 86400}
    deep = {"liquidity": 5000.0, "end_ts": now + 3 * 86400}
    imminent = {"liquidity": 5.0, "end_ts": now + 3600}
    assert grade(250.0, thin_soon, now) == "high"
    assert grade(250.0, deep, now) == "medium"
    assert grade(250.0, imminent, now) == "medium"
    assert grade(160.0, thin_soon, now) == "low"
