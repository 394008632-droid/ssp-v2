"""Lottery-order selection and accounting helpers."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lottery_orders as lo

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def _market(**over):
    m = {"question": "Spread: Team A (-2.5)", "volume": 500, "liquidity": 5,
         "slug": "nfl-test-2026-12-20-spread",
         "endDate": (NOW + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    m.update(over)
    return m


def test_market_kind():
    assert lo.market_kind("Phillip Tietz: 3+ goals + assists") == "player_prop"
    assert lo.market_kind("2H Spread: Jaguars (-5.5)") == "spread"
    assert lo.market_kind("Bears vs. Bills: 2Q O/U 5.5") == "ou"
    assert lo.market_kind("Exact Score: Any Other Score?") == "exact_score"
    assert lo.market_kind("Will Team A win?") == "other"
    assert lo.market_kind(
        "Will Alexander Volkov become UFC champion in 2026?"
    ) == "champion_futures"
    # Team total-touchdowns O/U is a totals market, not a player prop
    # (tmills fill 2026-12-19); anytime-TD No stays a player prop.
    assert lo.market_kind("Cowboys Total Touchdowns: O/U 2.5") == "ou"
    assert lo.market_kind("John FitzPatrick: Anytime Touchdown") == "player_prop"
    # NBA player-stat props are Yes/No despite the O/U title
    # (tmills 2026-12-20: Grimes 3-Pointers No @0.02); No side only.
    assert lo.market_kind(
        "Quentin Grimes: 3-Pointers Made O/U 2.5") == "player_prop"
    assert lo.market_kind("LeBron James: Points O/U 24.5") == "player_prop"
    assert lo.side_ok("Quentin Grimes: 3-Pointers Made O/U 2.5", "No",
                      "nba-lal-den-2026-12-19-threes-quentin-grimes-2pt5")
    assert not lo.side_ok("Quentin Grimes: 3-Pointers Made O/U 2.5", "Yes",
                          "nba-lal-den-2026-12-19-threes-quentin-grimes-2pt5")
    # Yardage stays ou (Over low line / Under high line rules).
    assert lo.market_kind(
        "Carnell Tate: Receiving Yards O/U 39.5") == "ou"


def test_eligible_filters():
    assert lo.eligible(_market(), NOW)
    assert lo.eligible(_market(volume=50), NOW)  # zero-volume thin books allowed
    assert not lo.eligible(_market(liquidity=100), NOW)
    assert not lo.eligible(_market(question="Will Team A win?"), NOW)
    assert lo.eligible(_market(
        question="Carnell Tate: Receiving Yards O/U 39.5"), NOW)
    soon = (NOW + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert not lo.eligible(_market(endDate=soon), NOW)
    far = (NOW + timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert not lo.eligible(_market(endDate=far), NOW)
    # UFC champion futures: long expiry, no league prefix, No side only.
    champ = _market(
        question="Will Alexander Volkov become UFC champion in 2026?",
        slug="will-alexander-volkov-become-ufc-champion-in-2026",
        liquidity=27.6, volume=2058,
        endDate=(NOW + timedelta(days=378)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert lo.eligible(champ, NOW)
    assert not lo.eligible({**champ, "liquidity": 5000}, NOW)
    assert not lo.eligible({**champ, "closed": True}, NOW)
    assert lo.side_ok(champ["question"], "No", champ["slug"])
    assert not lo.side_ok(champ["question"], "Yes", champ["slug"])


def test_reserved_and_active_slugs():
    state = {"orders": {
        "a": {"slug": "s1", "side": "BUY", "price": 0.03, "shares": 34,
              "filled": 0, "status": "open"},
        "b": {"slug": "s1", "side": "BUY", "price": 0.03, "shares": 34,
              "filled": 10, "status": "open"},
        "c": {"slug": "s2", "side": "SELL", "price": 0.97, "shares": 34,
              "filled": 0, "status": "open"},
        "d": {"slug": "s3", "side": "BUY", "price": 0.03, "shares": 34,
              "filled": 0, "status": "cancelled"},
    }}
    assert lo.reserved_usdc(state) == 0.03 * (34 + 24)
    assert lo.active_slugs(state) == {"s1", "s2"}


def test_side_ok():
    # Extreme spread: only the underdog (+points) side.
    assert not lo.side_ok("1st Half Spread: Newcastle United FC (-2.5)",
                          "Newcastle United FC")
    assert lo.side_ok("1st Half Spread: Newcastle United FC (-2.5)",
                      "Brentford FC")
    assert not lo.side_ok("2Q Spread: Broncos (-13.5)", "Broncos")
    assert lo.side_ok("2Q Spread: Broncos (-13.5)", "Raiders")
    # Small spread: underdog side only (tmills profile).
    assert not lo.side_ok("Spread: Team A (-1.5)", "Team A")
    # Player props / exact score: excluded by spec.
    assert lo.side_ok("Phillip Tietz: 3+ goals + assists", "No")
    assert not lo.side_ok("Phillip Tietz: 3+ goals + assists", "Yes")
    assert lo.side_ok("Exact Score: Any Other Score?", "No")
    # US O/U: Under default (tmills profile), team-total Over excluded.
    assert not lo.side_ok("Saints 2H Team Total: O/U 13.5", "Over",
                      "nfl-no-tb-2026-12-20-2h-team-total-no-13pt5")
    assert lo.side_ok("Saints 2H Team Total: O/U 13.5", "Under",
                      "nfl-no-tb-2026-12-20-2h-team-total-no-13pt5")
    # Soccer match total: extreme alternate lines are one-sided longshots.
    assert not lo.side_ok("Vancouver Whitecaps FC vs. New England "
                          "Revolution: O/U 8.5", "Over", "mls-vwh-ner-total")
    assert lo.side_ok("Vancouver Whitecaps FC vs. New England "
                      "Revolution: O/U 8.5", "Under", "mls-vwh-ner-total")
    assert lo.side_ok("Team A vs. Team B: O/U 2.5", "Over", "epl-a-b-total")
    assert not lo.side_ok("Team A vs. Team B: O/U 1.5", "Under",
                          "epl-a-b-total")
    # NFL half team-total extremes.
    assert not lo.side_ok("Saints 2H Team Total: O/U 19.5", "Over",
                          "nfl-no-tb-2h-team-total")
    assert lo.side_ok("Saints 2H Team Total: O/U 19.5", "Under",
                      "nfl-no-tb-2h-team-total")
    assert lo.side_ok("Titans 2H Team Total: O/U 6.5", "Under",
                          "nfl-ind-ten-2h-team-total")
    assert not lo.side_ok("Titans 2H Team Total: O/U 6.5", "Over",
                      "nfl-ind-ten-2h-team-total")


def test_game_too_soon():
    # NOW = 2026-12-18 12:00 UTC = 20:00 CST.
    assert not lo.game_too_soon("val-spe-meatzn-2026-12-18-total-games-2pt5", NOW)
    assert lo.game_too_soon("atp-x-y-2026-12-17-match-total", NOW)
    assert not lo.game_too_soon("nfl-bal-pit-2026-12-20-2h-spread", NOW)
    assert not lo.game_too_soon("no-date-slug", NOW)
    # US slugs carry the US date: tonight-CST NBA game is slug-dated
    # yesterday CST and must still hang (Grimes prop 2026-12-20).
    assert not lo.game_too_soon("nba-orl-atl-2026-12-17-threes-x-1pt5", NOW)
    assert lo.game_too_soon("nba-orl-atl-2026-12-16-threes-x-1pt5", NOW)


def test_proactive_categories_side_ok():
    assert lo.side_ok("Exact Margin: Bears by 7-12", "No",
                      "nfl-chi-buf-2026-12-20-exact-margin-long-7-12")
    assert lo.side_ok("Exact Margin: Tie", "No",
                      "nfl-chi-buf-2026-12-20-exact-margin-tie")
    assert not lo.side_ok("Exact Margin: Tie", "Yes",
                          "nfl-chi-buf-2026-12-20-exact-margin-tie")
    assert lo.side_ok("A vs. B: Draw at halftime?", "No",
                      "aus-a-b-2026-12-27-halftime-result-draw")
    assert lo.side_ok("A vs. B: Both Teams to Score", "No",
                      "enl-a-b-2026-12-20-btts")


def test_dynamic_sell_price():
    assert lo.dynamic_sell_price(None) == 0.98
    assert lo.dynamic_sell_price(0.99) == 0.98
    assert lo.dynamic_sell_price(0.51) == 0.98


def test_parse_list():
    assert lo.parse_list('["a", "b"]') == ["a", "b"]
    assert lo.parse_list(["a"]) == ["a"]
    assert lo.parse_list("nope") == []
    assert lo.parse_list(None) == []


def test_non_main_total_lines_flagged():
    items = [
        ("cfb-ill-unc-2026-12-26-total-35pt5", "Illinois vs. North Carolina: O/U 35.5"),
        ("cfb-ill-unc-2026-12-26-total-39pt5", "Illinois vs. North Carolina: O/U 39.5"),
        ("cfb-ill-unc-2026-12-26-total-57pt5", "Illinois vs. North Carolina: O/U 57.5"),
        ("nfl-a-b-2026-12-20-total-44pt5", "A vs. B: O/U 44.5"),
    ]
    bad = lo.non_main_total_slugs(items)
    assert "cfb-ill-unc-2026-12-26-total-35pt5" not in bad
    assert "cfb-ill-unc-2026-12-26-total-57pt5" in bad
    assert "cfb-ill-unc-2026-12-26-total-39pt5" not in bad
    assert "nfl-a-b-2026-12-20-total-44pt5" not in bad


def test_player_yardage_extremes():
    assert not lo.side_ok("Dalton Kincaid: Receiving Yards O/U 9.5", "Under", "nfl-x")
    assert lo.side_ok("Dalton Kincaid: Receiving Yards O/U 9.5", "Over", "nfl-x")
    assert lo.side_ok("Garrett Wilson: Receiving Yards O/U 29.5", "Under", "nfl-x")
    assert not lo.side_ok("J.J. McCarthy: Passing Yards O/U 124.5", "Under", "nfl-x")
    assert lo.side_ok("J.J. McCarthy: Passing Yards O/U 174.5", "Under", "nfl-x")


def test_tmills_profile_alignment():
    # spreads: underdog side only, even small lines
    assert lo.side_ok("Spread: Penn State (-1.5)", "Kentucky", "cfb-x")
    assert not lo.side_ok("Spread: Penn State (-1.5)", "Penn State", "cfb-x")
    assert lo.side_ok("2H Spread: Ravens (-5.5)", "Steelers", "nfl-x")
    # O/U: Under default; team-total / half-total Over excluded
    assert lo.side_ok("Saints 2H Team Total: O/U 19.5", "Under", "nfl-x")
    assert not lo.side_ok("Saints 2H Team Total: O/U 19.5", "Over", "nfl-x")
    assert lo.side_ok("Bengals 1H Team Total: O/U 6.5", "Under", "nfl-x")
    assert not lo.side_ok("Bears vs. Bills: 2H O/U 16.5", "Over", "nfl-x")
    assert lo.side_ok("Bears vs. Bills: 2H O/U 16.5", "Under", "nfl-x")
    # Over per his profile: full totals, corners, yardage.
    assert lo.side_ok("Western Michigan vs. Texas State: O/U 40.5", "Over", "cfb-x")
    assert lo.side_ok("Arsenal FC vs. Manchester United FC: Arsenal FC O/U 3.5 Corners", "Over", "epl-x")
    assert lo.side_ok("Rome Odunze: Receiving Yards O/U 39.5", "Over", "nfl-x")
    # Team total-touchdowns: Under only (his 2026-12-19 fill).
    assert lo.side_ok("Cowboys Total Touchdowns: O/U 2.5", "Under",
                      "nfl-dal-la-2026-12-20-team-tds-dal-2pt5")
    assert not lo.side_ok("Cowboys Total Touchdowns: O/U 2.5", "Over",
                          "nfl-dal-la-2026-12-20-team-tds-dal-2pt5")


def test_guardrail_unsold_and_loss_cap():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)  # 20:00 CST
    state = {"positions": {}, "realized_by_day": {}}
    assert lo.guardrail_reason(state, now) is None
    state["positions"] = {
        "a": {"filled_at": "2026-12-19T18:00:00+08:00", "shares": 300},
        "b": {"filled_at": "2026-12-19T18:30:00+08:00", "shares": 300},
    }
    assert "unsold" in lo.guardrail_reason(state, now)
    state["positions"] = {"a": {"filled_at": "2026-12-19T19:30:00+08:00",
                                 "shares": 300}}
    assert lo.guardrail_reason(state, now) is None
    state["realized_by_day"] = {"2026-12-19": -30.0}
    assert "loss" in lo.guardrail_reason(state, now)


def test_ab_price_and_size_assignment():
    prices = [lo.assigned_price(f"slug-{i}", "Under") for i in range(200)]
    assert set(prices) == {0.03}
    sizes = [lo.assigned_shares(f"slug-{i}", "Under") for i in range(200)]
    assert all(100 <= s <= 400 for s in sizes)
    assert len(set(sizes)) > 50
    assert lo.assigned_price("x", "Under") == lo.assigned_price("x", "Under")
