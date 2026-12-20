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


def test_liquidity_tier_and_game_start_preference():
    from ws_monitor import liquidity_tier, tokens_from_markets
    assert liquidity_tier(5.0) == "low"
    assert liquidity_tier(500.0) == "high"
    assert liquidity_tier(None) == "unknown"
    market = {
        "question": "Exact Score: Any Other Score?",
        "slug": "epl-xxx-exact-score-any-other",
        "clobTokenIds": '["tok_yes", "tok_no"]',
        "outcomes": '["Yes", "No"]',
        "liquidity": 10,
        "gameStartTime": "2026-12-23T20:00:00Z",
        "endDate": "2026-12-24T20:00:00Z",
    }
    toks = tokens_from_markets([market])
    assert toks["tok_no"]["time_source"] == "gameStartTime"


def test_shadow_sim_epoch_change_voids_pending():
    from shadow_sim import Sim
    sim = Sim()
    sim.on_book("tok")
    sim.pending["tok"] = {"signal_ts": 0, "size": 250.0,
                          "fingerprint": True}
    assert sim.on_epoch("tok", 1) is False   # first sighting
    assert sim.on_epoch("tok", 1) is False   # same epoch
    assert sim.on_epoch("tok", 2) is True    # epoch change -> resync
    assert "tok" not in sim.pending
    assert "tok" not in sim.seeded


def test_exact_score_maker_band_and_bucket():
    from ws_monitor import bucket_of, maker_band
    assert maker_band("BUY", 0.97, "exact_score")
    assert maker_band("BUY", 0.94, "exact_score")
    assert maker_band("SELL", 0.98, "exact_score")
    assert maker_band("SELL", 0.99, "exact_score")
    assert not maker_band("BUY", 0.02, "exact_score")
    assert not maker_band("BUY", 0.97, "ou")  # band is exact-score only
    assert bucket_of({"title": "Kyle McCord Passing Touchdowns O/U 0.5",
                      "kind": "ou"}) == "ou_touchdown_under"
    assert bucket_of({"title": "x", "kind": "spread"}) == "spread"


def test_shadow_exit_queue_and_first_seen():
    from shadow_sim import Sim, bucket_of
    assert bucket_of({"title": "A Passing Touchdowns O/U 0.5",
                      "kind": "ou"}) == "ou_touchdown_under"
    meta = {"tok": {"slug": "s", "outcome": "Under", "kind": "ou",
                    "title": "A Passing Touchdowns O/U 0.5",
                    "liquidity": 1.2}}
    sim = Sim(meta)
    sim.on_book("tok", [{"price": "0.98", "size": "500"}])  # baseline ahead
    sim.on_price_change("tok", {"price": 0.02, "side": "BUY", "size": 124})
    sim.on_trade("tok", 0.02, "SELL", 200)   # eats ahead, fills us
    assert "tok" in sim.positions
    assert sim.positions["tok"]["sell_ahead"] == 500
    assert sim.positions["tok"]["bucket"] == "ou_touchdown_under"
    # 0.98 increment after buy = exit first seen (baseline never counts)
    sim.on_price_change("tok", {"price": 0.98, "side": "SELL", "size": 624})
    assert sim.positions["tok"]["exit_first_seen_ts"] is not None
    # Taker BUY that only eats the queue ahead must not fill us.
    sim.on_trade("tok", 0.98, "BUY", 500)
    assert "tok" in sim.positions
    sim.on_trade("tok", 0.98, "BUY", 124)
    assert "tok" not in sim.positions
