"""Event-mode resolution: map a real Polymarket match event to its three markets."""

from __future__ import annotations

import pytest

from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.errors import MarketUnavailable
from soccer_signal_pipeline.models import MatchRequest
from soccer_signal_pipeline.polymarket import (
    PolymarketClient,
    _team_code,
    match_sides_to_markets,
)

BASE = "trsk-gal-tra-2026-05-01"
REAL_MARKETS = [
    {"slug": f"{BASE}-gal", "question": "Will Galatasaray SK win on 2026-05-01?"},
    {"slug": f"{BASE}-draw", "question": "Will Galatasaray SK vs. Trabzonspor end in a draw?"},
    {"slug": f"{BASE}-tra", "question": "Will Trabzonspor win on 2026-05-01?"},
]


def _event_mode(settings: Settings) -> Settings:
    """Settings with market.mode switched to event."""
    return settings.model_copy(
        update={"market": settings.market.model_copy(update={"mode": "event"})}
    )


def test_team_code_from_club_names() -> None:
    """Three-letter codes follow Polymarket's convention."""
    assert _team_code("Galatasaray SK") == "gal"
    assert _team_code("Trabzonspor") == "tra"
    assert _team_code("Chennaiyin FC") == "che"
    assert _team_code("Punjab FC") == "pun"


def test_sides_map_to_real_market_slugs() -> None:
    """The three per-side slugs are identified from question and suffix."""
    refs = match_sides_to_markets(REAL_MARKETS, "Galatasaray SK", "Trabzonspor", BASE)
    assert refs == {
        "home": f"{BASE}-gal",
        "draw": f"{BASE}-draw",
        "away": f"{BASE}-tra",
    }


def test_draw_market_is_recognised_even_without_the_suffix() -> None:
    """A draw market found by its question alone still resolves."""
    markets = [
        {"slug": f"{BASE}-gal", "question": "Will Galatasaray SK win?"},
        {"slug": f"{BASE}-tie", "question": "Will the match end in a draw?"},
        {"slug": f"{BASE}-tra", "question": "Will Trabzonspor win?"},
    ]
    refs = match_sides_to_markets(markets, "Galatasaray SK", "Trabzonspor", BASE)
    assert refs["draw"] == f"{BASE}-tie"


def test_unmappable_event_is_an_explicit_error() -> None:
    """An event whose markets cannot be matched never guesses a side."""
    markets = [{"slug": f"{BASE}-xyz", "question": "Will something happen?"}]
    with pytest.raises(MarketUnavailable, match="could not map sides"):
        match_sides_to_markets(markets, "Galatasaray SK", "Trabzonspor", BASE)


class _EventClient(PolymarketClient):
    """Client that serves a canned event payload and canned books."""

    def __init__(self, settings: Settings, books: dict[str, dict]) -> None:
        """Store the events payload and one book per slug."""
        super().__init__(settings, dry_run=True, fixture_events=True)
        self.books = books
        self.requested: list[str] = []

    def _get_json(self, url: str, params: dict | None = None) -> object:  # type: ignore[override]
        """Return the canned event payload for the Gamma events endpoint."""
        assert "/events" in url
        return [{"slug": (params or {}).get("slug"), "markets": REAL_MARKETS}]

    def _fetch_book(self, token_id: str) -> dict:  # type: ignore[override]
        """Serve a canned book keyed by slug."""
        self.requested.append(token_id)
        return self.books[token_id]

    def _resolve_token(  # type: ignore[override]
        self,
        slug_or_condition_id: str,
        outcome: str,
        *,
        home_team: str | None = None,
        away_team: str | None = None,
    ) -> str:
        """Pass the slug straight through, as a real event lookup would."""
        return slug_or_condition_id


def _book(bid: str, ask: str, size: str) -> dict:
    """Build a CLOB book payload."""
    return {
        "bids": [{"price": bid, "size": size}],
        "asks": [{"price": ask, "size": size}],
    }


def test_live_event_mode_reads_each_side_book(settings: Settings) -> None:
    """Live event mode resolves slugs from the API and reads a book for each."""
    books = {
        f"{BASE}-gal": _book("0.45", "0.47", "900"),
        f"{BASE}-draw": _book("0.25", "0.27", "800"),
        f"{BASE}-tra": _book("0.28", "0.30", "700"),
    }
    client = _EventClient(_event_mode(settings), books)
    req = MatchRequest(
        home_team="Galatasaray SK", away_team="Trabzonspor", polymarket_slug=BASE
    )
    snapshots = client.get_market_snapshots(req)
    assert set(snapshots) == {"home", "draw", "away"}
    assert snapshots["home"].mid_price == pytest.approx(0.46)
    assert sorted(client.requested) == sorted(books)


def test_event_mode_without_api_falls_back_to_suffixes(settings: Settings) -> None:
    """If the event lookup fails the suffix rule still runs (and fails loudly later)."""

    class _NoEvent(PolymarketClient):
        def _get_json(self, url: str, params: dict | None = None) -> object:  # type: ignore[override]
            raise MarketUnavailable("events endpoint down")

    client = _NoEvent(_event_mode(settings), dry_run=False)
    refs = client._market_refs(BASE, MatchRequest(home_team="A", away_team="B", polymarket_slug=BASE))
    # binary suffixes from config are applied to the event slug as a last resort
    assert set(refs) == {"home", "draw", "away"}


def test_offline_events_use_fixture_slugs(settings: Settings) -> None:
    """In dry-run the fixture slugs win, so no API call is attempted."""
    client = PolymarketClient(_event_mode(settings), dry_run=True)
    refs = client._market_refs(BASE, MatchRequest(home_team="A", away_team="B", polymarket_slug=BASE))
    assert refs["home"] == BASE
