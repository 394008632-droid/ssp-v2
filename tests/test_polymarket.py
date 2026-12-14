"""Polymarket client: mid calculation, missing books, dry-run isolation, token resolution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.errors import MarketUnavailable
from soccer_signal_pipeline.models import MatchRequest
from soccer_signal_pipeline.polymarket import PolymarketClient


def _book(bid: str, bid_size: str, ask: str, ask_size: str) -> dict[str, object]:
    """Build a CLOB book payload."""
    return {
        "bids": [{"price": bid, "size": bid_size}],
        "asks": [{"price": ask, "size": ask_size}],
    }


def _write_book_fixture(path: Path, books: dict[str, object]) -> Path:
    """Write a ``{"books": {...}}`` fixture file."""
    path.write_text(json.dumps({"books": books}), encoding="utf-8")
    return path


def test_mid_price_is_average_of_top_of_book(settings: Settings, tmp_path: Path) -> None:
    """mid = (best_bid + best_ask) / 2, spread and liquidity from the top levels."""
    fixture = _write_book_fixture(tmp_path / "book.json", {"*": _book("0.40", "900", "0.44", "700")})
    client = PolymarketClient(settings, dry_run=True, fixture_path=fixture)
    snapshot = client.get_mid_price("usa-vs-mexico", "home")
    assert snapshot.mid_price == pytest.approx(0.42)
    assert snapshot.best_bid == pytest.approx(0.40)
    assert snapshot.best_ask == pytest.approx(0.44)
    assert snapshot.spread == pytest.approx(0.04)
    assert snapshot.liquidity == pytest.approx(1600)


def test_best_levels_are_chosen_correctly(settings: Settings, tmp_path: Path) -> None:
    """Highest bid and lowest ask win, regardless of payload order."""
    book = {
        "bids": [{"price": "0.30", "size": "10"}, {"price": "0.39", "size": "20"}],
        "asks": [{"price": "0.45", "size": "30"}, {"price": "0.41", "size": "40"}],
    }
    fixture = _write_book_fixture(tmp_path / "book.json", {"*": book})
    snapshot = PolymarketClient(settings, dry_run=True, fixture_path=fixture).get_mid_price("x", "home")
    assert snapshot.best_bid == pytest.approx(0.39)
    assert snapshot.best_ask == pytest.approx(0.41)
    assert snapshot.mid_price == pytest.approx(0.40)
    assert snapshot.liquidity == pytest.approx(60)


def test_empty_side_raises(settings: Settings, tmp_path: Path) -> None:
    """A book with no asks has no price and must raise."""
    fixture = _write_book_fixture(tmp_path / "book.json", {"*": {"bids": [{"price": "0.4", "size": "1"}], "asks": []}})
    client = PolymarketClient(settings, dry_run=True, fixture_path=fixture)
    with pytest.raises(MarketUnavailable):
        client.get_mid_price("x", "home")


def test_missing_fixture_raises(settings: Settings, tmp_path: Path) -> None:
    """A missing fixture file is an explicit error, never a silent fake price."""
    client = PolymarketClient(settings, dry_run=True, fixture_path=tmp_path / "nope.json")
    with pytest.raises(MarketUnavailable):
        client.get_mid_price("x", "home")


def test_dry_run_never_opens_a_socket(settings: Settings, tmp_path: Path) -> None:
    """In dry-run mode no HTTP client is ever created."""
    fixture = _write_book_fixture(tmp_path / "book.json", {"*": _book("0.40", "900", "0.44", "700")})
    client = PolymarketClient(settings, dry_run=True, fixture_path=fixture)
    client.get_mid_price("x", "home")
    assert client._http is None


def test_network_call_in_dry_run_is_refused(settings: Settings) -> None:
    """Dry-run guards the raw JSON helper against accidental network use."""
    client = PolymarketClient(settings, dry_run=True)
    with pytest.raises(MarketUnavailable):
        client._get_json("https://clob.polymarket.com/book")


def test_binary_mode_derives_slug_suffixes(settings: Settings) -> None:
    """binary mode appends the configured suffixes to the base slug."""
    client = PolymarketClient(settings, dry_run=True)
    assert client._slug_for("usa-vs-mexico", "home") == "usa-vs-mexico"
    assert client._slug_for("usa-vs-mexico", "draw") == "usa-vs-mexico-draw"
    assert client._slug_for("usa-vs-mexico", "away") == "usa-vs-mexico-away"


def test_negrisk_mode_uses_one_event(settings: Settings) -> None:
    """negrisk mode resolves every side from the same event."""
    negrisk = settings.model_copy(update={"market": settings.market.model_copy(update={"mode": "negrisk"})})
    client = PolymarketClient(negrisk, dry_run=True)
    assert client._slug_for("event-123", "home") == "event-123"
    assert client._slug_for("event-123", "away") == "event-123"


def test_token_resolution_from_outcome_names(settings: Settings) -> None:
    """negrisk payloads map home/draw/away to token ids by outcome name."""
    payload = {"outcomes": ["home", "draw", "away"], "clob_token_ids": ["t1", "t2", "t3"]}
    client = PolymarketClient(settings, dry_run=True)
    assert client._token_from_market_payload(payload, "draw") == "t2"


def test_token_resolution_from_json_string(settings: Settings) -> None:
    """Gamma returns ``clobTokenIds`` as a JSON string; it must still parse."""
    payload = {"outcomes": '["Yes", "No"]', "clobTokenIds": '["tok-yes", "tok-no"]'}
    client = PolymarketClient(settings, dry_run=True)
    assert client._token_from_market_payload(payload, "home") == "tok-yes"


def test_get_market_snapshots_skips_missing_side(settings: Settings, tmp_path: Path) -> None:
    """Sides without a book are omitted; the rest are returned."""
    books = {
        "usa-vs-mexico": _book("0.40", "900", "0.44", "700"),
        "usa-vs-mexico-away": _book("0.28", "800", "0.32", "600"),
    }
    fixture = _write_book_fixture(tmp_path / "book.json", books)
    client = PolymarketClient(settings, dry_run=True, fixture_path=fixture)
    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    snapshots = client.get_market_snapshots(req)
    assert set(snapshots) == {"home", "away"}


def test_get_market_snapshots_requires_one_side(settings: Settings, tmp_path: Path) -> None:
    """No side at all is a hard market failure."""
    fixture = _write_book_fixture(tmp_path / "book.json", {})
    client = PolymarketClient(settings, dry_run=True, fixture_path=fixture)
    req = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")
    with pytest.raises(MarketUnavailable):
        client.get_market_snapshots(req)


# ---------------------------------------------------------------------------
# V2-market detection: resolve_side_asset (2026-12-08 Celtics fix)
# ---------------------------------------------------------------------------

# Celtics vs Hawks (NBA, market 7625142): a Polymarket V2 market — Gamma
# version "v2", clobTokenIds == positionIds (values from the Dec 8
# root-cause probe, /tmp/nba_sig_rootcause.md).
CELTICS_TOKEN = "621235203309740459932991957388947120811228304931791657858166675588062904320"
HAWKS_TOKEN = "621235203309740459932991957388947120811228304931791657858166675588062904321"
# Warriors vs Pelicans (V1/CTF market): token ids differ from position ids.
WARRIORS_TOKEN = "67046925213573070770122668701901970444652140442452768676064670841232776877037"
WARRIORS_POSITION = "98765432109876543210987654321098765432109876543210987654321098765432109876"
NBA_BASE = "nba-bos-atl-2026-12-08"


def _nba_event_settings(settings: Settings) -> Settings:
    """NBA settings in event mode (one moneyline market per game)."""
    return settings.model_copy(
        update={
            "sport": "nba",
            "market": settings.market.model_copy(update={"mode": "event"}),
        }
    )


def _nba_market(*, version: str | None, tokens: list[str], positions: list[str]) -> dict:
    """A Gamma market payload the way the events/markets endpoints return it."""
    payload: dict = {
        "slug": NBA_BASE,
        "question": "Celtics vs. Hawks",
        "outcomes": '["Celtics", "Hawks"]',
        "clobTokenIds": json.dumps(tokens),
        "positionIds": json.dumps(positions),
    }
    if version is not None:
        payload["version"] = version
    return payload


class _GammaClient(PolymarketClient):
    """Client serving one canned Gamma market for /events and /markets."""

    def __init__(self, settings: Settings, market_payload: dict) -> None:
        super().__init__(settings, dry_run=False)
        self.market_payload = market_payload

    def _get_json(self, url: str, params: dict | None = None) -> object:  # type: ignore[override]
        if url.endswith("/events"):
            return [{"slug": (params or {}).get("slug"), "markets": [self.market_payload]}]
        if url.endswith("/markets"):
            return [self.market_payload]
        raise AssertionError(f"unexpected GET {url}")


def _nba_request() -> MatchRequest:
    return MatchRequest(
        home_team="Celtics", away_team="Hawks", polymarket_slug=NBA_BASE
    )


def test_resolve_side_asset_v2_market_returns_position_flag(settings: Settings) -> None:
    """A V2 market resolves to (asset, True): the trader must use position_id."""
    market = _nba_market(
        version="v2", tokens=[CELTICS_TOKEN, HAWKS_TOKEN],
        positions=[CELTICS_TOKEN, HAWKS_TOKEN],
    )
    client = _GammaClient(_nba_event_settings(settings), market)
    assert client.resolve_side_asset(_nba_request(), "home") == (CELTICS_TOKEN, True)
    assert client.resolve_side_asset(_nba_request(), "away") == (HAWKS_TOKEN, True)


def test_resolve_side_asset_v1_market_returns_token_flag(settings: Settings) -> None:
    """A V1 (CTF) market resolves to (asset, False): the token_id route."""
    market = _nba_market(
        version="v1", tokens=[WARRIORS_TOKEN, "2"],
        positions=[WARRIORS_POSITION, "3"],
    )
    client = _GammaClient(_nba_event_settings(settings), market)
    assert client.resolve_side_asset(_nba_request(), "home") == (WARRIORS_TOKEN, False)


def test_resolve_side_asset_ids_match_without_version(settings: Settings) -> None:
    """clobTokenIds == positionIds alone marks a V2 market (no version field)."""
    market = _nba_market(
        version=None, tokens=[CELTICS_TOKEN, HAWKS_TOKEN],
        positions=[CELTICS_TOKEN, HAWKS_TOKEN],
    )
    client = _GammaClient(_nba_event_settings(settings), market)
    assert client.resolve_side_asset(_nba_request(), "home") == (CELTICS_TOKEN, True)


def test_resolve_side_token_still_returns_plain_token(settings: Settings) -> None:
    """resolve_side_token keeps working (delegates to the new resolver)."""
    market = _nba_market(
        version="v2", tokens=[CELTICS_TOKEN, HAWKS_TOKEN],
        positions=[CELTICS_TOKEN, HAWKS_TOKEN],
    )
    client = _GammaClient(_nba_event_settings(settings), market)
    assert client.resolve_side_token(_nba_request(), "home") == CELTICS_TOKEN


def test_is_position_market_unit_cases() -> None:
    """The V2 detector: version wins, then the id-equality fallback."""
    is_position = PolymarketClient._is_position_market
    assert is_position(None) is False
    assert is_position({}) is False
    assert is_position({"version": "v2"}) is True
    assert is_position({"version": "V2"}) is True
    assert is_position({"version": "v1"}) is False
    assert is_position(
        {"clobTokenIds": ["a", "b"], "positionIds": ["a", "b"]}
    ) is True
    assert is_position(
        {"clobTokenIds": '["a", "b"]', "positionIds": '["a", "b"]'}
    ) is True
    assert is_position(
        {"clobTokenIds": ["a", "b"], "positionIds": ["a", "c"]}
    ) is False
