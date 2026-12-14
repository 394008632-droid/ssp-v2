"""Automatic match discovery: find live / soon-to-start football markets."""

from __future__ import annotations

import pytest

from soccer_signal_pipeline.discover import (
    LEAGUE_TAGS,
    UpcomingMatch,
    find_upcoming,
    pick_next,
)


def _event(
    slug: str,
    title: str,
    end: str,
    *,
    markets: list[dict] | None = None,
) -> dict:
    """Build a Gamma event payload with a home/draw/away moneyline."""
    base = slug
    default = [
        {"slug": f"{base}-h", "question": f"Will {title.split(' vs. ')[0]} win?"},
        {"slug": f"{base}-draw", "question": f"Will {title} end in a draw?"},
        {"slug": f"{base}-a", "question": f"Will {title.split(' vs. ')[1]} win?"},
    ]
    return {"slug": slug, "title": title, "endDate": end, "markets": markets or default}


def _past(hours: float) -> str:
    """ISO timestamp ``hours`` in the past."""
    from datetime import UTC, datetime, timedelta

    return (datetime.now(tz=UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _future(hours: float) -> str:
    """ISO timestamp ``hours`` in the future."""
    from datetime import UTC, datetime, timedelta

    return (datetime.now(tz=UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
def fake_feed(monkeypatch: pytest.MonkeyPatch):
    """Serve a canned event list for every tag.

    Returns a callable that installs the events; the moneyline matcher can be
    overridden afterwards by patching the same target again.
    """

    def install(events: list[dict], tags: tuple[str, ...] = ("epl",)) -> None:
        monkeypatch.setattr(
            "soccer_signal_pipeline.discover._get_events", lambda _tag: list(events)
        )
        monkeypatch.setattr("soccer_signal_pipeline.discover.LEAGUE_TAGS", tags)
        monkeypatch.setattr(
            "soccer_signal_pipeline.polymarket.match_sides_to_markets",
            lambda markets, home, away, slug: {"home": "h", "draw": "d", "away": "a"},
        )

    return install


def test_finds_match_kicking_off_soon(fake_feed) -> None:
    """A match in the near future is discovered."""
    fake_feed([_event("epl-a-b", "Team A vs. Team B", _future(2))])
    found = find_upcoming(window_hours=24)
    assert [m.slug for m in found] == ["epl-a-b"]
    assert found[0].hours_to_kickoff == pytest.approx(2, abs=0.2)
    assert found[0].label == "Team A vs Team B"


def test_unstarted_only_by_default_for_auto(fake_feed) -> None:
    """A match that started an hour ago is excluded when include_started=False."""
    fake_feed([
        _event("started", "Old FC vs. Older FC", _past(1)),
        _event("soon", "New FC vs. Newer FC", _future(3)),
    ])
    assert [m.slug for m in find_upcoming(window_hours=24, include_started=False)] == ["soon"]
    assert {m.slug for m in find_upcoming(window_hours=24)} == {"started", "soon"}


def test_long_dated_match_is_outside_the_window(fake_feed) -> None:
    """A fixture six months out is not 'about to start'."""
    fake_feed([_event("far", "A FC vs. B FC", _future(24 * 180))])
    assert find_upcoming(window_hours=24) == []
    assert len(find_upcoming(window_hours=24 * 200)) == 1


def test_finished_match_beyond_grace_is_dropped(fake_feed) -> None:
    """A match that ended hours ago is not offered even with include_started."""
    fake_feed([_event("done", "X FC vs. Y FC", _past(6))])
    assert find_upcoming(window_hours=24, include_started=True) == []


def test_events_without_moneyline_are_skipped(fake_feed, monkeypatch) -> None:
    """A corners / props event has no home-draw-away market and must be ignored."""
    from soccer_signal_pipeline.errors import MarketUnavailable

    fake_feed([
        _event("epl-real", "Real FC vs. Unreal FC", _future(2)),
        _event("epl-corners", "Corners FC vs. Corners Two", _future(2)),
    ])

    def only_real(markets, home, away, slug):
        # Key off the slug: the props event has no moneyline.
        if "corners" in slug:
            raise MarketUnavailable("no moneyline")
        return {"home": "h", "draw": "d", "away": "a"}

    # Patch the exact target discover.py calls, after fake_feed installed its stub.
    monkeypatch.setattr(
        "soccer_signal_pipeline.discover.match_sides_to_markets", only_real
    )
    assert [m.slug for m in find_upcoming(window_hours=24)] == ["epl-real"]


def test_results_are_sorted_by_kickoff(fake_feed) -> None:
    """The soonest match comes first."""
    fake_feed([
        _event("later", "C FC vs. D FC", _future(10)),
        _event("sooner", "E FC vs. F FC", _future(1)),
    ])
    assert [m.slug for m in find_upcoming(window_hours=24)] == ["sooner", "later"]


def test_duplicate_slugs_across_tags_appear_once(fake_feed) -> None:
    """The same match under two league tags is returned once."""
    fake_feed([_event("epl-shared", "G FC vs. H FC", _future(2))], tags=("epl", "ucl"))
    assert len(find_upcoming(window_hours=24)) == 1


def test_titles_without_a_match_are_ignored(fake_feed) -> None:
    """Non-match events (awards, season winners) are not fixtures."""
    fake_feed([
        {"slug": "award", "title": "Player of the Year", "endDate": _future(2), "markets": []},
        _event("real", "I FC vs. J FC", _future(2)),
    ])
    assert [m.slug for m in find_upcoming(window_hours=24)] == ["real"]


def test_pick_next_skips_excluded() -> None:
    """pick_next returns the soonest match not already handled."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(tz=UTC)
    matches = [
        UpcomingMatch("A", "B", "s1", now + timedelta(hours=1), "epl"),
        UpcomingMatch("C", "D", "s2", now + timedelta(hours=2), "epl"),
    ]
    assert pick_next(matches).slug == "s1"  # type: ignore[union-attr]
    assert pick_next(matches, exclude={"s1"}).slug == "s2"  # type: ignore[union-attr]
    assert pick_next(matches, exclude={"s1", "s2"}) is None
    assert pick_next([]) is None


def test_league_tags_cover_major_competitions() -> None:
    """The default sweep includes the leagues that actually list moneylines."""
    for tag in ("epl", "ucl", "bundesliga", "mls"):
        assert tag in LEAGUE_TAGS


def test_auto_request_without_candidates_is_a_clean_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--auto with nothing upcoming logs an actionable error instead of raising."""
    from soccer_signal_pipeline import cli

    monkeypatch.setattr("soccer_signal_pipeline.cli.find_upcoming", lambda **_kw: [])
    args = type("A", (), {"auto": True, "window": 24.0, "next": None, "allow_started": False,
                          "market": "moneyline"})()
    assert cli._auto_request(args) is None


def test_auto_request_selects_the_requested_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--next picks the Nth candidate rather than always the first."""
    from datetime import UTC, datetime

    from soccer_signal_pipeline import cli

    now = datetime.now(tz=UTC)
    matches = [
        UpcomingMatch("A", "B", "s1", now, "epl"),
        UpcomingMatch("C", "D", "s2", now, "epl"),
    ]
    monkeypatch.setattr("soccer_signal_pipeline.cli.find_upcoming", lambda **_kw: matches)
    args = type("A", (), {"auto": True, "window": 24.0, "next": 2, "allow_started": False,
                          "market": "moneyline"})()
    req = cli._auto_request(args)
    assert req is not None
    assert req.polymarket_slug == "s2"
    assert req.home_team == "C"


def test_discovery_tags_are_configurable(settings) -> None:
    """Coverage must grow by editing config, not code.

    Probing 151 football tags on 2026-11-03 found only 10 with fixtures; two of them
    (copa-del-rey, brazil-serie-a) were absent from the built-in list, so discovery
    reported 18 matches for a day that actually had 42.
    """
    assert settings.runtime.discovery_tags is not None
    tags = settings.runtime.discovery_tags
    assert "copa-del-rey" in tags
    assert "brazil-serie-a" in tags
    assert "ucl" in tags
    # No duplicates: a repeated tag costs a wasted request every cycle.
    assert len(tags) == len(set(tags))
