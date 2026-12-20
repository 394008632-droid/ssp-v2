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
    from datetime import datetime, timezone
    now = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    toks = tokens_from_markets([market], now=now, rejected_path=None)
    assert toks["tok_no"]["time_source"] == "gameStartTime"
    assert toks["tok_no"]["pool"] == "probe"  # Exact Score Any Other


def test_shadow_sim_epoch_change_voids_pending():
    from shadow_sim import Sim
    sim = Sim(log_fn=lambda rec: None)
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
    # Exit band widened (1288 exited 0.97): general 0.90-0.99,
    # exact_margin 0.94-0.99.
    from ws_monitor import exit_band
    assert exit_band("SELL", 0.97, "exact_score",
                     {"title": "Exact Margin: Tie"})
    assert exit_band("SELL", 0.94, None, {"title": "Exact Margin: Tie"})
    assert not exit_band("SELL", 0.93, None,
                         {"title": "Exact Margin: Tie"})
    assert exit_band("SELL", 0.90, "spread", {"title": "Spread"})
    assert not exit_band("SELL", 0.89, "spread", {"title": "Spread"})
    assert not exit_band("BUY", 0.97, "spread", {"title": "Spread"})
    assert bucket_of({"title": "Exact Margin: Tie",
                      "kind": "exact_score"}) == "exact_margin_tie"
    assert bucket_of({"title": "Exact Margin: Bengals by 7-13",
                      "kind": "exact_score"}) == "exact_margin_002"
    assert not maker_band("BUY", 0.02, "exact_score")
    assert not maker_band("BUY", 0.97, "ou")  # band is exact-score only
    assert bucket_of({"title": "Kyle McCord Passing Touchdowns O/U 0.5",
                      "kind": "ou"}) == "ou_touchdown_under"
    # Team total touchdowns has a colon; it used to fall into "ou".
    assert bucket_of({"title": "Titans Total Touchdowns: O/U 2.5",
                      "kind": "ou"}) == "ou_touchdown_under"
    assert bucket_of({"title": "x", "kind": "spread"}) == "spread"


def test_shadow_exit_queue_and_first_seen():
    from shadow_sim import Sim, bucket_of
    assert bucket_of({"title": "A Passing Touchdowns O/U 0.5",
                      "kind": "ou"}) == "ou_touchdown_under"
    meta = {"tok": {"slug": "s", "outcome": "Under", "kind": "ou",
                    "title": "A Passing Touchdowns O/U 0.5",
                    "liquidity": 1.2}}
    events = []
    sim = Sim(meta, log_fn=events.append)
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
    # Exit fills while PENDING_AUDIT: provisional only, nothing booked.
    cash_before = sim.cash
    sim.on_trade("tok", 0.98, "BUY", 124)
    assert "tok" in sim.positions
    assert sim.cash == cash_before and sim.realized == 0.0
    assert sim.positions["tok"]["provisional_exit"]["shares"] == 76
    # Data API confirms his buy -> merged booking, position closed.
    pos = sim.positions["tok"]
    confirmed = sim.reconcile_wallet_fills([{
        "source": "data_api", "side": "BUY", "token": "tok",
        "price": 0.02, "size": 124, "wallet": "tmills-149",
        "tx_hash": "0xabc", "trade_ts": pos["first_seen_ts"] + 60,
        "audit_lag_s": 42.0}])
    assert confirmed == 1
    assert "tok" not in sim.positions
    assert abs(sim.realized - 76 * 0.96) < 1e-9
    conf = [e for e in events if e["event"] == "sim_audit_confirmed"][0]
    assert conf["entry_lead_time_s"] == 60.0


def _market(slug, title, outcomes, liq, start, volume=0):
    return {"question": title, "slug": slug,
            "clobTokenIds": f'["{slug}-a", "{slug}-b"]',
            "outcomes": outcomes, "liquidity": liq, "volume": volume,
            "gameStartTime": start, "endDate": start}


def test_template_ordering_zero_volume_not_squeezed_out():
    from datetime import datetime, timezone
    from ws_monitor import tokens_from_markets
    now = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    markets = []
    # 10 high-liquidity generic OU markets starting soonest.
    for i in range(10):
        markets.append(_market(
            f"nfl-a-b-2026-12-21-total-{i}", "A vs. B: O/U 44.5",
            '["Over", "Under"]', 1.0, "2026-12-21T18:00:00Z"))
    # Zero-volume touchdown + 2H spread starting later, deep liquidity:
    # liquidity sort would bury them; template rank must win.
    markets.append(_market(
        "nfl-ind-ten-2026-12-25-team-tds-ten-2pt5",
        "Titans Total Touchdowns: O/U 2.5", '["Over", "Under"]',
        900.0, "2026-12-25T18:00:00Z", volume=0))
    markets.append(_market(
        "nfl-ind-ten-2026-12-25-2h-spread-home-1pt5",
        "2H Spread: Titans (-1.5)", '["Titans", "Colts"]',
        900.0, "2026-12-25T18:00:00Z", volume=0))
    toks = tokens_from_markets(markets, limit=5, now=now,
                               rejected_path=None)
    slugs = [m["slug"] for m in toks.values()]
    assert "nfl-ind-ten-2026-12-25-2h-spread-home-1pt5" in slugs
    assert "nfl-ind-ten-2026-12-25-team-tds-ten-2pt5" in slugs
    td = [m for m in toks.values()
          if m["template"] == "ou_touchdown_under"][0]
    assert td["pool"] == "target" and td["volume"] == 0


def test_eviction_started_and_beyond_14d_and_probe_reserve():
    from datetime import datetime, timezone
    from ws_monitor import tokens_from_markets
    now = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    markets = [
        _market("nfl-a-b-2026-12-19-total", "A vs. B: O/U 44.5",
                '["Over", "Under"]', 1.0, "2026-12-19T18:00:00Z"),
        _market("nfl-a-b-2027-01-10-total", "A vs. B: O/U 44.5",
                '["Over", "Under"]', 1.0, "2027-01-10T18:00:00Z"),
        _market("epl-x-exact-score-any-other",
                "Exact Score: Any Other Score?", '["Yes", "No"]',
                5.0, "2026-12-23T20:00:00Z"),
        _market("who-will-become-ufc-champion-in-2026-x",
                "Will X become UFC champion in 2026?", '["Yes", "No"]',
                5.0, "2027-01-01T00:00:00Z"),
    ]
    # Many target markets must not squeeze the probe reserve out.
    for i in range(20):
        markets.append(_market(
            f"nfl-a-b-2026-12-21-total-{i}", "A vs. B: O/U 44.5",
            '["Over", "Under"]', 1.0, "2026-12-21T18:00:00Z"))
    toks = tokens_from_markets(markets, limit=10, now=now,
                               rejected_path=None)
    pools = [m["pool"] for m in toks.values()]
    assert pools.count("probe") == 2       # reserve kept both probes
    slugs = [m["slug"] for m in toks.values()]
    assert "nfl-a-b-2026-12-19-total" not in slugs   # already started
    assert "nfl-a-b-2027-01-10-total" not in slugs   # beyond 14 days


def test_subscription_batches_and_baseline_reset():
    from ws_monitor import LevelTracker, subscription_batches
    batches = subscription_batches(list(range(250)))
    assert [len(b) for b in batches] == [100, 100, 50]
    t = LevelTracker()
    t.seed_book("tok", [{"price": "0.02", "size": "250"}], [])
    t.reset_baseline("tok")
    assert "tok" not in t.seeded
    # Stock level re-reported after reset is baseline, not a delta.
    assert t.apply_change("tok", "BUY", 0.02, 250.0) is None


def test_shadow_pool_type_enumeration_no_liquidity_gate():
    from datetime import datetime, timezone
    from ws_monitor import liquidity_prior, shadow_type_ok, tokens_from_markets
    assert shadow_type_ok("team_touchdowns")
    assert shadow_type_ok("soccer_exact_score")
    assert shadow_type_ok("round_handicap_game_1")
    assert not shadow_type_ok("moneyline")
    assert liquidity_prior(0) == "zero"
    assert liquidity_prior(5000) == "gt_2000"
    now = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    base = {"clobTokenIds": '["a", "b"]', "outcomes": '["Over", "Under"]',
            "gameStartTime": "2026-12-25T18:00:00Z",
            "endDate": "2026-12-25T18:00:00Z"}
    markets = [
        # Unknown league slug + zero liquidity: old gates rejected.
        {**base, "slug": "xyz-unknown-league-team-tds",
         "question": "Saints Total Touchdowns: O/U 1.5",
         "sportsMarketType": "team_touchdowns", "liquidity": 0,
         "volume": 0, "_event_game_id": 123, "_event_slug": "xyz-ev"},
        # Liquidity far above old 2000 cap: prior only, still in.
        {**base, "slug": "nfl-a-b-spread", "clobTokenIds": '["c", "d"]',
         "question": "Spread: A (-2.5)", "outcomes": '["A", "B"]',
         "sportsMarketType": "spreads", "liquidity": 99999},
        # Moneyline type excluded even though title/slug look fine.
        {**base, "slug": "nfl-a-b", "clobTokenIds": '["e", "f"]',
         "question": "A vs. B", "outcomes": '["A", "B"]',
         "sportsMarketType": "moneyline", "liquidity": 1},
        # No gameStartTime: parent event start_time drives window.
        {**base, "slug": "abc-exact-margin", "clobTokenIds": '["g", "h"]',
         "question": "Exact Margin: Tie", "outcomes": '["Yes", "No"]',
         "sportsMarketType": "exact_margin", "liquidity": 3,
         "gameStartTime": None, "_event_start_time": "2026-12-26T18:00:00Z",
         "_event_game_id": 456},
    ]
    toks = tokens_from_markets(markets, now=now, rejected_path=None)
    assert toks["b"]["liquidity_prior"] == "zero"
    assert toks["b"]["game_id"] == 123
    assert toks["b"]["sports_market_type"] == "team_touchdowns"
    assert any(m["liquidity_prior"] == "gt_2000" for m in toks.values())
    assert "e" not in toks and "f" not in toks  # moneyline out
    assert toks["h"]["time_source"] == "event_start_time"
    assert toks["h"]["game_id"] == 456


def test_target_band_state_and_log_policy():
    from ws_monitor import LevelTracker, LogLimiter, should_log_delta
    tr = LevelTracker()
    tr.seed_book("t", bids=[{"price": "0.02", "size": "100"},
                            {"price": "0.50", "size": "999"}],
                 asks=[{"price": "0.98", "size": "50"}])
    assert ("t", "BUY", 0.02) in tr.levels
    assert ("t", "BUY", 0.50) not in tr.levels  # non-target discarded
    assert ("t", "SELL", 0.98) in tr.levels  # exit band 0.90-0.99
    assert should_log_delta("t", 250, 0, 250, True) is True
    assert should_log_delta("t", -100, 100, 0, True) is True
    assert should_log_delta("t", -50, 100, 50, True) is False
    lim = LogLimiter(max_per_min=2)
    assert [lim.allow(60.0), lim.allow(61.0), lim.allow(62.0)] == \
        [True, True, False]
    assert lim.suppressed == 1 and lim.allow(120.0) is True


def test_miss_reason_classify():
    from miss_reason import classify
    fill = {"token": "a", "slug": "s1", "price": 0.02}
    assert classify(fill, {"a"}, {}, {"s1"}) == "in_pool_signal_seen"
    assert classify(fill, {"a"}, {}, set()) == "in_pool_no_signal"
    assert classify(fill, set(), {"s1": "side_not_ok"}) == \
        "not_in_pool_side_not_ok"
    assert classify(fill, set(), {}) == "not_in_pool_unknown"
    assert classify({**fill, "price": 0.5}, {"a"}) == \
        "price_band_outside"
    assert classify({**fill, "price": 0.97}, {"a"}, {}, set()) == \
        "in_pool_no_signal"  # probe band still classified


def test_complement_skip_by_mirrored_price_band():
    from ws_monitor import complement_map, mirror_event, target_band
    # Complement SELL @0.98 IS pooled BUY @0.02 (in band, kept);
    # complement BUY @0.50 mirrors to SELL @0.50 (out of band, skip).
    assert mirror_event("SELL", 0.98) == ("BUY", 0.02)
    assert target_band(*mirror_event("SELL", 0.98), "spread")
    assert not target_band(*mirror_event("BUY", 0.50), "spread")
    # Exact-score: complement SELL @0.03 -> pooled BUY @0.97 maker.
    assert target_band(*mirror_event("SELL", 0.03), "exact_score")
    toks = {"a": {"complement_token": "b"},
            "c": {"complement_token": "d"},
            "d": {"complement_token": "c"}}
    # Both-pooled pair c/d handled direct, only a's complement maps.
    assert complement_map(toks) == {"b": "a"}


def test_log_limiter_priority_and_big_delta_not_sampled():
    from ws_monitor import LogLimiter, should_log_delta
    lim = LogLimiter(max_per_min=1)
    assert lim.allow(60.0) is True
    assert lim.allow(61.0) is False          # background shed
    assert lim.allow(61.0, priority=True) is True  # fingerprint kept
    assert lim.bypassed == 1
    # Aggregated non-fingerprint delta at his size scale always logs.
    assert should_log_delta("any", 161, 0, 161, True) is True
    assert should_log_delta("any", 80, 0, 80, True) is True


def test_first_seen_stamp_and_miss_reason_added_later():
    from miss_reason import classify
    from ws_monitor import stamp_first_seen
    toks = {"a": {}, "b": {}}
    stamp_first_seen(toks, {"a": {"first_seen_ts": 100.0}}, 200.0)
    assert toks["a"]["first_seen_ts"] == 100.0  # preserved
    assert toks["b"]["first_seen_ts"] == 200.0  # new token
    fill = {"token": "b", "slug": "s", "price": 0.02,
            "trade_ts": 150.0}
    # In current pool but entered after the fill: not a queue miss.
    assert classify(fill, {"b"}, {}, set(),
                    pool_first_seen={"b": 200.0},
                    signal_index={}) == \
        "not_in_pool_at_fill_added_later"
    # Signal only after fill is not a recall hit; before is.
    fill2 = {**fill, "token": "a", "trade_ts": 1000.0}
    assert classify(fill2, {"a"}, {}, set(),
                    pool_first_seen={"a": 100.0},
                    signal_index={"s": 2000.0}) == "in_pool_no_signal"
    assert classify(fill2, {"a"}, {}, set(),
                    pool_first_seen={"a": 100.0},
                    signal_index={"a": 900.0}) == "in_pool_signal_seen"


def test_bid002_registry_census_lifecycle():
    from ws_monitor import Bid002Registry
    reg = Bid002Registry()
    meta = {"slug": "s1", "condition_id": "c1", "outcome": "No",
            "outcome_index": 1, "pool": "target", "template": "t",
            "kind": "spread", "liquidity_prior": "le_50"}
    # Baseline stock at seed: active, baseline_existing, no new-order
    # semantics; band includes 0.01/0.03, excludes 0.50.
    reg.seed_book("tok", [{"price": "0.02", "size": "100"},
                          {"price": "0.01", "size": "10"},
                          {"price": "0.50", "size": "999"}], meta, now=1000)
    agg = reg.aggregate(pool_size=100, now=1000)
    assert agg["markets_with_bid_002_active"] == 1
    assert agg["band_by_price"] == {"0.01": 1, "0.02": 1, "0.03": 0}
    assert agg["core_baseline_existing"] == 1
    e = reg.entries[("tok", 0.02)]
    assert e["condition_id"] == "c1" and e["outcome_index"] == 1
    assert e["baseline_seeded"] and e["peak_size"] == 100
    # Growth updates peak; same-size re-report is a no-op.
    reg.apply_level("tok", 0.02, 250, meta, now=1100)
    reg.apply_level("tok", 0.02, 250, meta, now=1200)
    assert reg.entries[("tok", 0.02)]["peak_size"] == 250
    assert reg.entries[("tok", 0.02)]["last_change"] == 1100
    # Zeroing with no recent trade = cancelled; lifetime recorded
    # under baseline (left-censored), not the clean distribution.
    reg.apply_level("tok", 0.02, 0, meta, now=1600)
    assert reg.entries[("tok", 0.02)]["status"] == "cancelled"
    agg = reg.aggregate(pool_size=100, now=1600)
    assert agg["ended_by_status"] == {"cancelled": 1, "eaten": 0}
    assert agg["002_bid_lifetime_dist"] is None
    assert agg["lifetime_baseline_existing_dist"]["median"] == 600
    # Fresh post-seed episode eaten by taker SELL then zeroed.
    reg.apply_level("tok", 0.02, 111, meta, now=2000)
    reg.on_trade("tok", 0.02, "SELL", 111, now=2300)
    reg.apply_level("tok", 0.02, 0, meta, now=2310)
    assert reg.entries[("tok", 0.02)]["status"] == "eaten"
    agg = reg.aggregate(pool_size=100, now=2310)
    assert agg["002_bid_lifetime_dist"]["median"] == 310
    assert agg["census_only"] is True


def test_bid002_registry_complement_and_fill_ratio():
    from ws_monitor import (Bid002Registry, _census_book,
                            _census_change)
    reg = Bid002Registry()
    meta = {"slug": "s1", "condition_id": "c1", "outcome": "No",
            "outcome_index": 1, "complement_outcome": "Yes",
            "complement_outcome_index": 0, "pool": "target",
            "template": "t", "kind": "exact_margin",
            "liquidity_prior": "zero"}
    toks, comp = {"tok": meta}, {"ctok": "tok"}
    # Complement book: BUY 0.02 on Yes (read-only other outcome) and
    # SELL 0.98 (== pooled No BUY 0.02, same level, obs only).
    _census_book(reg, toks, comp, "ctok",
                 bids=[{"price": "0.02", "size": "50"}],
                 asks=[{"price": "0.98", "size": "111"}])
    agg = reg.aggregate(pool_size=10)
    assert agg["markets_with_bid_002_active"] == 1  # canonical only
    assert agg["complement_core_002_active"] == 1
    assert agg["complement_equivalent_obs"] == 1
    assert reg.entries[("tok", 0.02)]["size"] == 111
    assert reg.entries[("ctok", 0.02)]["outcome"] == "Yes"
    assert reg.entries[("ctok", 0.02)]["outcome_index"] == 0
    # Complement price_change SELL 0.98 updates canonical, no dup leg.
    _census_change(reg, toks, comp, "ctok", "SELL", 0.98, 200)
    assert reg.entries[("tok", 0.02)]["size"] == 200
    assert len([e for e in reg.active()]) == 1
    # Fill ratio: entry first_seen (now-ish) vs historical fill.
    now = reg.entries[("tok", 0.02)]["first_seen"]
    fills = [{"side": "BUY", "price": 0.02, "token": "tok",
              "trade_ts": now + 60},
             {"side": "BUY", "price": 0.02, "token": "other",
              "trade_ts": now + 60},
             {"side": "SELL", "price": 0.98, "token": "tok",
              "trade_ts": now + 120}]
    ratio = reg.target_fill_ratio(fills)
    assert ratio["target_buy_fills"] == 2
    assert ratio["seen_before_fill"] == 1
    assert ratio["target_fill_in_registry_ratio"] == 0.5


def test_signal_type_baseline_vs_incremental():
    from miss_reason import classify_signal_type
    fill = {"token": "a", "slug": "s", "size": 1288, "price": 0.02,
            "trade_ts": 1000.0}
    gone = [{"token": "a", "slug": "s", "side": "BUY", "price": 0.02,
             "delta_size": -1288.0, "prev_size": 1288.0, "ts": 998.0,
             "via_complement": True}]
    kind, lead, ev = classify_signal_type(fill, gone)
    assert kind == "baseline_existing_fill" and lead is None
    assert ev["disappearance_delta"] == -1288.0
    pos = gone + [{"token": "a", "slug": "s", "side": "BUY",
                   "price": 0.02, "delta_size": 1288.0, "ts": 400.0}]
    kind, lead, _ = classify_signal_type(fill, pos)
    assert kind == "incremental_fill" and lead == 600.0
    assert classify_signal_type(fill, [])[0] == "no_signal"


def _exact_market(slug, title, smt="soccer_exact_score"):
    return {"question": title, "slug": slug,
            "clobTokenIds": f'["{slug}-yes", "{slug}-no"]',
            "outcomes": '["Yes", "No"]', "liquidity": 5,
            "sportsMarketType": smt,
            "gameStartTime": "2026-12-26T20:00:00Z",
            "endDate": "2026-12-26T20:00:00Z"}


def test_specific_exact_score_no_enters_probe_yes_does_not():
    # 0xf2f66c 2026-12-20 14:23 CST: Everton 1-5 No @0.95 etc. were
    # not_in_pool_unknown because live side_ok admits only Any
    # Other / Exact Margin. Shadow pool admits specific No as its
    # own probe template; Yes never; live side_ok unchanged.
    from datetime import datetime, timezone
    from lottery_orders import side_ok
    from ws_monitor import (bucket_of, maker_band, shadow_side_ok,
                            template_of, tokens_from_markets)
    now = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    title = "Exact Score: Everton FC 1 - 5 Sunderland AFC?"
    slug = "epl-eve-sun-2026-12-26-exact-score-1-5"
    assert not side_ok(title, "No", slug)          # live unchanged
    assert shadow_side_ok(title, "No", slug, "exact_score")
    assert not shadow_side_ok(title, "Yes", slug, "exact_score")
    toks = tokens_from_markets([_exact_market(slug, title)], now=now,
                               rejected_path=None)
    assert f"{slug}-yes" not in toks
    meta = toks[f"{slug}-no"]
    assert meta["pool"] == "probe"
    assert meta["template"] == "probe_exact_score_specific"
    assert meta["kind"] == "exact_score"
    assert meta["sports_market_type"] == "soccer_exact_score"
    assert meta["outcome"] == "No"
    # kind triggers the maker band his 0.95 bid rests in.
    assert maker_band("BUY", 0.95, meta["kind"], meta)
    assert maker_band("BUY", 0.94, meta["kind"], meta)
    assert maker_band("BUY", 0.97, meta["kind"], meta)
    assert not maker_band("BUY", 0.98, meta["kind"], meta)
    assert bucket_of(meta) == "exact_score_specific"
    assert template_of(title, slug, "exact_score", "No") == \
        (3, "probe_exact_score_specific", "probe")
    from shadow_sim import bucket_of as sim_bucket_of
    assert sim_bucket_of(meta) == "exact_score_specific"


def test_any_other_still_probe_exact_margin_still_target():
    from datetime import datetime, timezone
    from ws_monitor import bucket_of, tokens_from_markets
    now = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    markets = [
        _exact_market("epl-eve-sun-2026-12-26-exact-score-any-other",
                      "Exact Score: Any Other Score?"),
        _exact_market("nfl-ne-kc-2026-12-22-exact-margin-tie",
                      "Exact Margin: Tie", smt="exact_margin"),
        _exact_market("epl-cov-che-2026-12-27-exact-score-4-3",
                      "Exact Score: Coventry City FC 4 - 3 Chelsea FC?"),
    ]
    toks = tokens_from_markets(markets, now=now, rejected_path=None)
    by_slug = {m["slug"]: m for m in toks.values()}
    ao = by_slug["epl-eve-sun-2026-12-26-exact-score-any-other"]
    assert (ao["pool"], ao["template"]) == \
        ("probe", "probe_exact_score_any_other")
    assert bucket_of(ao) == "exact_score_any_other"
    em = by_slug["nfl-ne-kc-2026-12-22-exact-margin-tie"]
    assert (em["pool"], em["template"]) == \
        ("target", "target_exact_score")
    assert bucket_of(em) == "exact_margin_tie"
    sp = by_slug["epl-cov-che-2026-12-27-exact-score-4-3"]
    assert (sp["pool"], sp["template"]) == \
        ("probe", "probe_exact_score_specific")
    assert all(m["outcome"] == "No" for m in toks.values())


def test_miss_reason_probe_denominator_and_bucket():
    from miss_reason import (bucket_of_fill, denominator_excluded_of,
                             price_band_of)
    probe = {"token": "x", "price": 0.95,
             "slug": "epl-eve-sun-2026-12-26-exact-score-1-5",
             "title": "Exact Score: Everton FC 1 - 5 Sunderland AFC?"}
    assert price_band_of(probe) == ("probe_094_097", "probe")
    assert bucket_of_fill(probe) == "exact_score_specific"
    # Probe fill never enters the 0.02 recall denominator, in pool
    # or not; it is counted via recall_pool="probe" instead.
    assert denominator_excluded_of(probe, "not_in_pool_unknown")
    assert denominator_excluded_of(probe, "in_pool_signal_seen")
    target = {**probe, "price": 0.02}
    assert price_band_of(target) == ("target_002", "target_002")
    # 0.02 coverage miss stays IN the denominator; only
    # added-after-fill is excluded.
    assert not denominator_excluded_of(target, "not_in_pool_unknown")
    assert not denominator_excluded_of(target, "in_pool_no_signal")
    assert denominator_excluded_of(
        target, "not_in_pool_at_fill_added_later")
    assert bucket_of_fill({**probe, "slug": "x-exact-score-any-other",
                           "title": "Exact Score: Any Other Score?"}) \
        == "exact_score_any_other"


def test_miss_reason_probe_signal_type_not_002_no_signal():
    from miss_reason import classify_signal_type
    fill = {"token": "a", "slug": "s-exact-score-1-5", "price": 0.95,
            "size": 1483, "trade_ts": 1000.0}
    # A 0.02 signal on the token is not a probe signal.
    only_002 = [{"token": "a", "slug": "s-exact-score-1-5",
                 "side": "BUY", "price": 0.02, "delta_size": 500.0,
                 "ts": 400.0}]
    assert classify_signal_type(fill, only_002)[0] == "probe_no_signal"
    maker = only_002 + [{"token": "a", "slug": "s-exact-score-1-5",
                         "side": "BUY", "price": 0.95,
                         "delta_size": 1483.0, "ts": 400.0}]
    kind, lead, _ = classify_signal_type(fill, maker)
    assert kind == "probe_incremental_fill" and lead == 600.0
    gone = [{"token": "a", "slug": "s-exact-score-1-5", "side": "BUY",
             "price": 0.95, "delta_size": -1483.0, "prev_size": 1483.0,
             "ts": 998.0}]
    assert classify_signal_type(fill, gone)[0] == \
        "probe_baseline_existing_fill"
    assert classify_signal_type({**fill, "price": 0.5}, [])[0] == \
        "not_applicable"


def test_miss_reason_checker_probe_coverage_and_fields(tmp_path,
                                                      monkeypatch):
    import miss_reason
    monkeypatch.setattr(miss_reason, "OUT_PATH",
                        str(tmp_path / "miss.jsonl"))
    checker = miss_reason.MissReasonChecker()
    checker._pool, checker._pool_meta = set(), {}
    checker._first_seen, checker._rejected = {}, {}
    checker._signals, checker._signal_index = set(), {}
    checker._signal_records = []
    monkeypatch.setattr(checker, "_refresh", lambda: None)
    rec = checker.check(
        {"wallet": "0xf2f66c", "token": "x", "price": 0.95,
         "size": 1483, "trade_ts": 1000.0,
         "slug": "epl-eve-sun-2026-12-26-exact-score-1-5",
         "title": "Exact Score: Everton FC 1 - 5 Sunderland AFC?",
         "outcome": "No"}, log=False)
    assert rec["miss_reason"] == "not_in_pool_unknown"
    assert rec["coverage_complete"] is False
    assert rec["denominator_excluded"] is True
    assert rec["in_002_recall_denominator"] is False
    assert rec["recall_pool"] == "probe"
    assert rec["price_band"] == "probe_094_097"
    assert rec["bucket"] == "exact_score_specific"
    assert rec["signal_type"] == "probe_no_signal"
    rec2 = checker.check(
        {"wallet": "tmills-149", "token": "y", "price": 0.02,
         "size": 111, "trade_ts": 1000.0, "slug": "nfl-a-b-spread",
         "title": "Spread: A (-2.5)", "outcome": "B"}, log=False)
    assert rec2["coverage_complete"] is False
    assert rec2["denominator_excluded"] is False
    assert rec2["in_002_recall_denominator"] is True
    assert rec2["recall_pool"] == "target_002"


def test_scan_page_retry_and_incomplete_stats():
    from ws_monitor import scan_shadow_markets

    class FlakyHttp:
        def __init__(self):
            self.calls = {}

        def get_json(self, url, params=None):
            key = (params.get("end_date_min"), params.get("offset"),
                   params.get("slug"))
            self.calls[key] = self.calls.get(key, 0) + 1
            if params.get("slug"):
                return []
            if params.get("offset") == "0" and \
                    self.calls[key] < 3:
                raise TimeoutError("The read operation timed out")
            return []

    stats = {}
    assert scan_shadow_markets(FlakyHttp(), stats=stats,
                               sleep_fn=lambda s: None) == []
    assert stats["complete"] is True and stats["pages_failed"] == 0

    class DeadHttp:
        def get_json(self, url, params=None):
            if params.get("slug"):
                return []
            raise TimeoutError("The read operation timed out")

    stats = {}
    scan_shadow_markets(DeadHttp(), stats=stats,
                        sleep_fn=lambda s: None)
    assert stats["complete"] is False
    assert stats["pages_failed"] >= 1
    assert stats["failed_pages"][0]["offset"] == 0


def test_merge_prev_pool_and_shrink_alert(tmp_path):
    from ws_monitor import merge_prev_pool, pool_shrink_check
    now = 1_000_000.0
    prev = {"keep": {"end_ts": now + 86400},
            "soon": {"end_ts": now + 3600},      # inside 6h: prune
            "futures": {"end_ts": None},
            "dup": {"end_ts": now + 86400, "slug": "old"}}
    new = {"dup": {"end_ts": now + 86400, "slug": "new"},
           "fresh": {"end_ts": now + 86400}}
    merged = merge_prev_pool(new, prev, now)
    assert set(merged) == {"keep", "futures", "dup", "fresh"}
    assert merged["dup"]["slug"] == "new"        # new meta wins
    alerts = tmp_path / "pool_alerts.jsonl"
    # 28,068 -> 14,864 incomplete scan must alert, never silent.
    rec = pool_shrink_check(28068, 14864, 28068, False,
                            [{"day": 0, "offset": 200}],
                            alerts_path=str(alerts), now=now)
    assert rec["shrink_ratio"] == round(14864 / 28068, 4)
    assert rec["merged_prev_pool"] is True
    assert alerts.read_text().count("pool_shrink_alert") == 1
    assert pool_shrink_check(100, 95, 95, True,
                             alerts_path=str(alerts), now=now) is None


def test_specific_probe_002_log_suppressed_maker_exit_kept():
    from ws_monitor import should_log_band
    # Hunter-mirror 0.02 noise on 7k scorelines: suppressed.
    assert not should_log_band("probe_exact_score_specific", "BUY", 0.02)
    # His actual bands stay: maker BUY 0.94-0.97, exit SELL.
    assert should_log_band("probe_exact_score_specific", "BUY", 0.95)
    assert should_log_band("probe_exact_score_specific", "SELL", 0.99)
    # Any Other / target 0.02 logging unchanged.
    assert should_log_band("probe_exact_score_any_other", "BUY", 0.02)
    assert should_log_band("target_ou", "BUY", 0.02)
