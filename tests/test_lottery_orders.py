"""Lottery-order selection and accounting helpers."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lottery_orders as lo

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def _market(**over):
    m = {"question": "Spread: Team A (-2.5)", "volume": 500, "liquidity": 5,
         "endDate": (NOW + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    m.update(over)
    return m


def test_market_kind():
    assert lo.market_kind("Phillip Tietz: 3+ goals + assists") == "player_prop"
    assert lo.market_kind("2H Spread: Jaguars (-5.5)") == "spread"
    assert lo.market_kind("Bears vs. Bills: 2Q O/U 5.5") == "ou"
    assert lo.market_kind("Exact Score: Any Other Score?") == "exact_score"
    assert lo.market_kind("Will Team A win?") == "other"


def test_eligible_filters():
    assert lo.eligible(_market(), NOW)
    assert not lo.eligible(_market(volume=50), NOW)
    assert not lo.eligible(_market(liquidity=100), NOW)
    assert not lo.eligible(_market(question="Will Team A win?"), NOW)
    soon = (NOW + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert not lo.eligible(_market(endDate=soon), NOW)
    far = (NOW + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert not lo.eligible(_market(endDate=far), NOW)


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


def test_parse_list():
    assert lo.parse_list('["a", "b"]') == ["a", "b"]
    assert lo.parse_list(["a"]) == ["a"]
    assert lo.parse_list("nope") == []
    assert lo.parse_list(None) == []
