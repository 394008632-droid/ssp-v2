"""NBA moneyline: matching, token resolution, discovery and settlement.

All market payloads below are RECORDED from the live Gamma API on
2026-12-07 (no network in tests):

* upcoming: ``nba-sac-den-2026-12-06`` (Kings vs. Nuggets), moneyline
  prices ``["0.115", "0.885"]``;
* home win: ``nba-mem-por-2026-12-05`` (Grizzlies vs. Trail Blazers),
  moneyline ``["1", "0"]``;
* away win: ``nba-phx-hou-2026-12-06`` (Suns vs. Rockets), moneyline
  ``["0", "1"]``.

Note Gamma returns ``outcomes`` / ``outcomePrices`` / ``clobTokenIds`` as
JSON-encoded STRINGS inside event payloads; the fixtures keep that shape.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.discover import find_upcoming
from soccer_signal_pipeline.errors import MarketUnavailable
from soccer_signal_pipeline.models import MatchRequest
from soccer_signal_pipeline.polymarket import (
    PolymarketClient,
    match_moneyline_nba,
)
from soccer_signal_pipeline.results import (
    PREDICTIONS_NAME,
    Prediction,
    fetch_outcome,
    load_predictions,
    save_predictions,
    settle,
)

BASE_UPCOMING = "nba-sac-den-2026-12-06"
MONEYLINE_UPCOMING = {
    "question": "Kings vs. Nuggets",
    "slug": BASE_UPCOMING,
    "outcomes": '["Kings", "Nuggets"]',
    "outcomePrices": '["0.115", "0.885"]',
    "clobTokenIds": '["62636542522435526280752949330674683574902726031339628879461280128689299404230", '
    '"24304942495374846718704884627841110601142347168398643770390713510897559729354"]',
    "closed": False,
}
# Recorded verbatim from the same live event (2026-12-07).
SPREAD_UPCOMING = {
    "question": "Spread: Nuggets (-14.5)",
    "slug": f"{BASE_UPCOMING}-spread-home-14pt5",
    "outcomes": '["Nuggets", "Kings"]',
    "outcomePrices": '["0.525", "0.475"]',
    "closed": False,
}
TOTAL_UPCOMING = {
    "question": "Kings vs. Nuggets: O/U 228.5",
    "slug": f"{BASE_UPCOMING}-total-228pt5",
    "outcomes": '["Over", "Under"]',
    "outcomePrices": '["0.555", "0.445"]',
    "closed": False,
}
PROP_UPCOMING = {
    "question": "Jamal Murray: Points O/U 23.5",
    "slug": f"{BASE_UPCOMING}-points-jamal-murray-23pt5",
    "outcomes": '["Yes", "No"]',
    "outcomePrices": '["0.555", "0.445"]',
    "closed": False,
}
UPCOMING_MARKETS = [
    MONEYLINE_UPCOMING,
    SPREAD_UPCOMING,
    TOTAL_UPCOMING,
    PROP_UPCOMING,
]

# Home win, recorded verbatim (nba-mem-por-2026-12-05, Grizzlies vs. Trail Blazers).
HOME_WIN_MARKETS = [
    {
        "question": "Grizzlies vs. Trail Blazers",
        "slug": "nba-mem-por-2026-12-05",
        "outcomes": '["Grizzlies", "Trail Blazers"]',
        "outcomePrices": '["1", "0"]',
        "closed": True,
    },
    {
        "question": "Spread: Trail Blazers (-6.5)",
        "slug": "nba-mem-por-2026-12-05-spread-home-6pt5",
        "outcomes": '["Trail Blazers", "Grizzlies"]',
        "outcomePrices": '["0", "1"]',
        "closed": True,
    },
    {
        "question": "Grizzlies vs. Trail Blazers: O/U 226.5",
        "slug": "nba-mem-por-2026-12-05-total-226pt5",
        "outcomes": '["Over", "Under"]',
        "outcomePrices": '["0", "1"]',
        "closed": True,
    },
]

# Away win, recorded verbatim in Gamma's own order (nba-phx-hou-2026-12-06,
# Suns vs. Rockets): moneyline first, then spread, then total.
AWAY_WIN_MARKETS = [
    {
        "question": "Suns vs. Rockets",
        "slug": "nba-phx-hou-2026-12-06",
        "outcomes": '["Suns", "Rockets"]',
        "outcomePrices": '["0", "1"]',
        "closed": True,
    },
    {
        "question": "Spread: Rockets (-9.5)",
        "slug": "nba-phx-hou-2026-12-06-spread-home-9pt5",
        "outcomes": '["Rockets", "Suns"]',
        "outcomePrices": '["1", "0"]',
        "closed": True,
    },
    {
        "question": "Suns vs. Rockets: O/U 218.5",
        "slug": "nba-phx-hou-2026-12-06-total-218pt5",
        "outcomes": '["Over", "Under"]',
        "outcomePrices": '["1", "0"]',
        "closed": True,
    },
]


def _nba_settings(settings: Settings) -> Settings:
    """Settings with sport switched to NBA and market mode to event."""
    return settings.model_copy(
        update={
            "sport": "nba",
            "market": settings.market.model_copy(update={"mode": "event"}),
        }
    )


# -- matcher ---------------------------------------------------------------

def test_nba_moneyline_maps_both_sides_to_the_event_slug() -> None:
    """One moneyline market carries both sides; spread/total/props are ignored."""
    refs = match_moneyline_nba(UPCOMING_MARKETS, "Kings", "Nuggets", BASE_UPCOMING)
    assert refs == {"home": BASE_UPCOMING, "away": BASE_UPCOMING}


def test_nba_moneyline_rejects_an_event_without_one() -> None:
    """Spread + total + prop markets alone are not a moneyline."""
    with pytest.raises(MarketUnavailable, match="could not find an NBA moneyline"):
        match_moneyline_nba(
            [SPREAD_UPCOMING, TOTAL_UPCOMING, PROP_UPCOMING],
            "Kings",
            "Nuggets",
            BASE_UPCOMING,
        )


def test_nba_moneyline_rejects_two_different_candidates() -> None:
    """Two markets claiming to be the moneyline is an explicit error, not a guess."""
    extra = dict(MONEYLINE_UPCOMING)
    extra["slug"] = f"{BASE_UPCOMING}-ml2"
    with pytest.raises(MarketUnavailable, match="ambiguous NBA moneyline"):
        match_moneyline_nba(
            [MONEYLINE_UPCOMING, extra], "Kings", "Nuggets", BASE_UPCOMING
        )


# -- token resolution ------------------------------------------------------

class _NbaClient(PolymarketClient):
    """Client serving one canned NBA event and canned books; no network."""

    def __init__(self, settings: Settings, event: dict, books: dict[str, dict]) -> None:
        super().__init__(settings, dry_run=False, fixture_events=True)
        self.event = event
        self.books = books

    def _get_json(self, url: str, params: dict | None = None) -> object:  # type: ignore[override]
        if "/events" in url:
            return [self.event]
        if "/markets" in url:
            slug = (params or {}).get("slug")
            market = next(m for m in self.event["markets"] if m["slug"] == slug)
            return [market]
        raise AssertionError(f"unexpected url {url}")

    def _fetch_book(self, token_id: str) -> dict:  # type: ignore[override]
        return self.books[token_id]


def _book(bid: str, ask: str, size: str = "100") -> dict:
    """Build a CLOB book payload."""
    return {"bids": [{"price": bid, "size": size}], "asks": [{"price": ask, "size": size}]}


def test_nba_token_resolution_uses_team_name_outcomes(settings: Settings) -> None:
    """The home token is index 0 and the away token index 1 of the moneyline.

    Gamma returns outcomes and token ids as JSON strings; both must be parsed
    or the away side would silently receive the home token.
    """
    client = PolymarketClient(_nba_settings(settings), dry_run=True)
    home = client._token_from_market_payload(
        MONEYLINE_UPCOMING, "home", home_team="Kings", away_team="Nuggets"
    )
    away = client._token_from_market_payload(
        MONEYLINE_UPCOMING, "away", home_team="Kings", away_team="Nuggets"
    )
    assert home == "62636542522435526280752949330674683574902726031339628879461280128689299404230"
    assert away == "24304942495374846718704884627841110601142347168398643770390713510897559729354"


def test_nba_side_index_matches_team_names_and_position(settings: Settings) -> None:
    """Team-name matching wins; without names the verified [away, home] order applies."""
    client = PolymarketClient(_nba_settings(settings), dry_run=True)
    names = ["Kings", "Nuggets"]
    assert client._side_index(names, "home", home_team="Kings", away_team="Nuggets") == 0
    assert client._side_index(names, "away", home_team="Kings", away_team="Nuggets") == 1
    # A flipped order still resolves by name, not position.
    assert client._side_index(
        ["Nuggets", "Kings"], "home", home_team="Kings", away_team="Nuggets"
    ) == 1
    assert client._side_index(
        ["Nuggets", "Kings"], "away", home_team="Kings", away_team="Nuggets"
    ) == 0
    # No team names supplied: positional fallback, outcomes are [away, home].
    assert client._side_index(names, "home") == 1
    assert client._side_index(names, "away") == 0
    # String-form outcomes (as Gamma returns them) parse the same way.
    assert (
        client._side_index('["Kings", "Nuggets"]', "away", home_team="Kings", away_team="Nuggets")
        == 1
    )
    with pytest.raises(MarketUnavailable, match="no .* side"):
        client._side_index(names, "draw", home_team="Kings", away_team="Nuggets")


def test_nba_event_mode_reads_both_sides_from_the_one_moneyline(settings: Settings) -> None:
    """Snapshots carry home AND away (never draw) from the two moneyline tokens."""
    event = {
        "slug": BASE_UPCOMING,
        "title": "Kings vs. Nuggets",
        "markets": UPCOMING_MARKETS,
    }
    books = {
        "62636542522435526280752949330674683574902726031339628879461280128689299404230": _book("0.10", "0.12"),
        "24304942495374846718704884627841110601142347168398643770390713510897559729354": _book("0.87", "0.89"),
    }
    client = _NbaClient(_nba_settings(settings), event, books)
    req = MatchRequest(home_team="Kings", away_team="Nuggets", polymarket_slug=BASE_UPCOMING)
    snapshots = client.get_market_snapshots(req)
    assert set(snapshots) == {"home", "away"}
    assert snapshots["home"].mid_price == pytest.approx(0.11)
    assert snapshots["away"].mid_price == pytest.approx(0.88)


def test_nba_event_lookup_failure_never_falls_back_to_suffixes(settings: Settings) -> None:
    """A failed NBA event lookup must not invent ...-draw / ...-away markets."""

    class _NoEvent(PolymarketClient):
        def _get_json(self, url: str, params: dict | None = None) -> object:  # type: ignore[override]
            raise MarketUnavailable("events endpoint down")

    client = _NoEvent(_nba_settings(settings), dry_run=False)
    with pytest.raises(MarketUnavailable, match="events endpoint down"):
        client._market_refs(
            BASE_UPCOMING,
            MatchRequest(home_team="Kings", away_team="Nuggets", polymarket_slug=BASE_UPCOMING),
        )


def test_nba_dry_run_refs_are_the_shared_moneyline_slug(settings: Settings) -> None:
    """Offline NBA refs point both sides at the event slug (no draw invented)."""
    client = PolymarketClient(_nba_settings(settings), dry_run=True)
    refs = client._market_refs(
        BASE_UPCOMING,
        MatchRequest(home_team="Kings", away_team="Nuggets", polymarket_slug=BASE_UPCOMING),
    )
    assert refs == {"home": BASE_UPCOMING, "away": BASE_UPCOMING}


# -- discovery -------------------------------------------------------------

def _nba_event(slug: str, title: str, end: str, markets: list[dict]) -> dict:
    """Build a Gamma event payload for an NBA game."""
    return {"slug": slug, "title": title, "endDate": end, "markets": markets}


def _future(hours: float) -> str:
    """ISO timestamp ``hours`` in the future."""
    return (datetime.now(tz=UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
def nba_feed(monkeypatch: pytest.MonkeyPatch):
    """Serve canned NBA events for every tag; returns an installer."""

    def install(events: list[dict]) -> None:
        monkeypatch.setattr(
            "soccer_signal_pipeline.discover._get_events", lambda _tag: list(events)
        )

    return install


def test_nba_discovery_finds_games_with_the_moneyline(nba_feed) -> None:
    """find_upcoming with the nba tag returns real games, soonest first."""
    nba_feed(
        [
            _nba_event(BASE_UPCOMING, "Kings vs. Nuggets", _future(5), UPCOMING_MARKETS),
            _nba_event(
                "nba-mia-ind-2026-12-07",
                "Heat vs. Pacers",
                _future(2),
                [
                    {
                        "question": "Heat vs. Pacers",
                        "slug": "nba-mia-ind-2026-12-07",
                        "outcomes": '["Heat", "Pacers"]',
                        "outcomePrices": '["0.6", "0.4"]',
                    }
                ],
            ),
        ]
    )
    found = find_upcoming(window_hours=24, tags=("nba",), sport="nba")
    assert [m.slug for m in found] == ["nba-mia-ind-2026-12-07", BASE_UPCOMING]
    # NBA titles are "Away vs. Home": Heat are away, Pacers home.
    assert found[0].home_team == "Pacers" and found[0].away_team == "Heat"


def test_nba_discovery_defaults_to_the_nba_tag(nba_feed) -> None:
    """sport='nba' sweeps the nba tag without the caller passing tags."""
    nba_feed([_nba_event(BASE_UPCOMING, "Kings vs. Nuggets", _future(5), UPCOMING_MARKETS)])
    assert [m.slug for m in find_upcoming(window_hours=24, sport="nba")] == [BASE_UPCOMING]


def test_nba_discovery_skips_derivative_and_moneylineless_events(nba_feed) -> None:
    """'Exact Margin' events and spread-only events are not games."""
    nba_feed(
        [
            _nba_event(BASE_UPCOMING, "Kings vs. Nuggets", _future(5), UPCOMING_MARKETS),
            _nba_event(
                f"{BASE_UPCOMING}-exact-margin",
                "Kings vs. Nuggets - Exact Margin",
                _future(5),
                UPCOMING_MARKETS,
            ),
            _nba_event(
                "nba-cha-was-2026-12-12",
                "Hornets vs. Wizards",
                _future(6),
                [SPREAD_UPCOMING],
            ),
        ]
    )
    assert [m.slug for m in find_upcoming(window_hours=24, sport="nba")] == [BASE_UPCOMING]


def test_nba_discovery_rejects_soccer_shaped_events(nba_feed) -> None:
    """A soccer home/draw/away event is not an NBA moneyline."""
    nba_feed(
        [
            _nba_event(
                "fake-soccer",
                "Kings vs. Nuggets",
                _future(5),
                [
                    {"slug": "fake-soccer-h", "question": "Will Kings win?"},
                    {"slug": "fake-soccer-draw", "question": "Will Kings vs. Nuggets end in a draw?"},
                    {"slug": "fake-soccer-a", "question": "Will Nuggets win?"},
                ],
            )
        ]
    )
    assert find_upcoming(window_hours=24, sport="nba") == []


# -- settlement ------------------------------------------------------------

def test_fetch_outcome_nba_home_win(monkeypatch) -> None:
    """A moneyline resolved [1, 0] is a home win."""
    monkeypatch.setattr(
        "soccer_signal_pipeline.results._get_json",
        lambda url, params: [{"markets": HOME_WIN_MARKETS}],
    )
    assert fetch_outcome("nba-mem-por-2026-12-05", "Grizzlies", "Trail Blazers", sport="nba") == "home"


def test_fetch_outcome_nba_away_win(monkeypatch) -> None:
    """A moneyline resolved [0, 1] is an away win, whatever the spread/total did."""
    monkeypatch.setattr(
        "soccer_signal_pipeline.results._get_json",
        lambda url, params: [{"markets": AWAY_WIN_MARKETS}],
    )
    assert fetch_outcome("nba-phx-hou-2026-12-06", "Suns", "Rockets", sport="nba") == "away"


def test_fetch_outcome_nba_away_win_regardless_of_market_order(monkeypatch) -> None:
    """Only the moneyline decides: an Over market resolving [1, 0] with the home
    name in its question must not settle the game as a home win.

    The old soccer logic read the first market with prices[0] >= 0.99 and
    matched the home name in its question - 'Suns vs. Rockets: O/U 218.5'
    would have settled this Rockets win as a Suns win.
    """
    reordered = [AWAY_WIN_MARKETS[0], AWAY_WIN_MARKETS[2], AWAY_WIN_MARKETS[1]]
    monkeypatch.setattr(
        "soccer_signal_pipeline.results._get_json",
        lambda url, params: [{"markets": reordered}],
    )
    assert fetch_outcome("nba-phx-hou-2026-12-06", "Suns", "Rockets", sport="nba") == "away"


def test_fetch_outcome_nba_ignores_spread_and_total_noise(monkeypatch) -> None:
    """An unresolved moneyline stays pending even when a total already resolved."""
    noisy = [
        MONEYLINE_UPCOMING,  # prices 0.115 / 0.885: still trading
        {
            "question": "Kings vs. Nuggets: O/U 228.5",
            "slug": f"{BASE_UPCOMING}-total-228pt5",
            "outcomes": '["Over", "Under"]',
            "outcomePrices": '["1", "0"]',
            "closed": True,
        },
    ]
    monkeypatch.setattr(
        "soccer_signal_pipeline.results._get_json",
        lambda url, params: [{"markets": noisy}],
    )
    assert fetch_outcome(BASE_UPCOMING, "Kings", "Nuggets", sport="nba") is None


def test_fetch_outcome_nba_moneyline_missing_is_pending(monkeypatch) -> None:
    """No moneyline market in the payload means no outcome, not a guess."""
    monkeypatch.setattr(
        "soccer_signal_pipeline.results._get_json",
        lambda url, params: [{"markets": [SPREAD_UPCOMING, TOTAL_UPCOMING]}],
    )
    assert fetch_outcome(BASE_UPCOMING, "Kings", "Nuggets", sport="nba") is None


def test_settle_nba_away_win(tmp_path, monkeypatch) -> None:
    """settle() threads sport through to the moneyline-only resolver."""
    path = tmp_path / PREDICTIONS_NAME
    save_predictions(
        path,
        [
            Prediction(
                "nba-phx-hou-2026-12-06",
                "Suns vs. Rockets",
                "away",
                0.6,
                0.5,
                "high",
                datetime.now(tz=UTC).isoformat(),
                "simulate",
                kickoff=(datetime.now(tz=UTC) - timedelta(hours=4)).isoformat(),
            )
        ],
    )
    monkeypatch.setattr(
        "soccer_signal_pipeline.results._get_json",
        lambda url, params: [{"markets": AWAY_WIN_MARKETS}],
    )
    assert settle(path, home_of={}, away_of={}, sport="nba") == 1
    rows = load_predictions(path)
    assert rows[0].outcome == "away"
    assert rows[0].won is True
