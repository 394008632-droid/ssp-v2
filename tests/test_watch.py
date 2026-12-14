"""watch: book-only sampling for backtests, with no model calls."""

from __future__ import annotations

from pathlib import Path

import pytest

from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.errors import MarketUnavailable
from soccer_signal_pipeline.market_log import MARKET_LOG_NAME, read_market_log
from soccer_signal_pipeline.models import MatchRequest
from soccer_signal_pipeline.polymarket import PolymarketClient
from soccer_signal_pipeline.watch import (
    WatchTarget,
    discover_targets,
    parse_targets,
    record_round,
    run_watch,
    sample_once,
    watch_settings,
)

from .conftest import make_market

TARGET = WatchTarget(home_team="USA", away_team="Mexico", slug="usa-vs-mexico")


class _StubClient(PolymarketClient):
    """Client that serves canned books and counts calls."""

    def __init__(
        self, settings: Settings, *, fail: bool = False, liquidity: float = 5000.0,
        spread: float = 0.02,
    ) -> None:
        """Store whether every call should fail, and the book shape to serve."""
        super().__init__(settings, dry_run=True)
        self.fail = fail
        self.liquidity = liquidity
        self.spread = spread
        self.calls: list[str] = []

    def get_market_snapshots(self, request: MatchRequest) -> dict:  # type: ignore[override]
        """Return three books, or raise when configured to fail."""
        self.calls.append(request.polymarket_slug or "")
        if self.fail:
            raise MarketUnavailable("no book")
        return {
            "home": make_market(0.43, spread=self.spread, liquidity=self.liquidity),
            "draw": make_market(0.27, spread=self.spread, liquidity=self.liquidity),
            "away": make_market(0.29, spread=self.spread, liquidity=self.liquidity),
        }


def test_parse_targets_accepts_pipe_format() -> None:
    """A target line is 'Home|Away|slug'."""
    targets = parse_targets(["USA|Mexico|usa-vs-mexico"])
    assert targets[0].home_team == "USA"
    assert targets[0].away_team == "Mexico"
    assert targets[0].slug == "usa-vs-mexico"
    assert targets[0].request().label == "USA vs Mexico"


@pytest.mark.parametrize("bad", ["USA|Mexico", "a|b|c|d", "||x"])
def test_parse_targets_rejects_bad_shapes(bad: str) -> None:
    """A malformed target explains the expected format."""
    with pytest.raises(ValueError, match="Home team\\|Away team\\|event-slug"):
        parse_targets([bad])


def test_watch_settings_force_event_mode(settings: Settings) -> None:
    """Real match events need the event resolver; watch must not rely on suffixes."""
    assert settings.market.mode == "binary"
    assert watch_settings(settings).market.mode == "event"


def test_sample_once_reads_every_target(settings: Settings) -> None:
    """One round reads each target's books."""
    client = _StubClient(settings)
    result = sample_once(client, [TARGET])
    assert result.ok
    assert "usa-vs-mexico" in result.sampled
    assert set(result.sampled["usa-vs-mexico"]) == {"home", "draw", "away"}


def test_sample_once_records_failures(settings: Settings) -> None:
    """A dead market is recorded, not raised."""
    result = sample_once(_StubClient(settings, fail=True), [TARGET])
    assert not result.ok
    assert result.failures["usa-vs-mexico"] == "no book"


def test_record_round_writes_one_line_per_side(tmp_path: Path) -> None:
    """Each sampled side becomes a log line tagged as live."""
    client = _StubClient(settings=_default_settings())
    result = sample_once(client, [TARGET])
    written = record_round(result, [TARGET], tmp_path)
    records = read_market_log(tmp_path / MARKET_LOG_NAME)
    assert written == 3
    assert len(records) == 3
    assert all(r["mode"] == "live" for r in records)
    assert {r["side"] for r in records} == {"home", "draw", "away"}


def test_run_watch_loops_and_sleeps(tmp_path: Path) -> None:
    """N rounds produce N x 3 lines and sleep between (never after the last)."""
    settings = _default_settings()
    client = _StubClient(settings)
    sleeps: list[float] = []
    result = run_watch(
        settings, [TARGET], tmp_path, rounds=3, interval_sec=0.5,
        client=client, sleeper=sleeps.append,
    )
    assert result.ok
    assert len(client.calls) == 3
    assert sleeps == [0.5, 0.5]
    assert len(read_market_log(tmp_path / MARKET_LOG_NAME)) == 9


def test_run_watch_single_round_does_not_sleep(tmp_path: Path) -> None:
    """A one-round sweep never sleeps."""
    sleeps: list[float] = []
    run_watch(
        _default_settings(), [TARGET], tmp_path, rounds=1, interval_sec=99,
        client=_StubClient(_default_settings()), sleeper=sleeps.append,
    )
    assert sleeps == []


def test_run_watch_zero_rounds_still_samples_once(tmp_path: Path) -> None:
    """A zero round count is clamped to one sweep rather than doing nothing."""
    client = _StubClient(_default_settings())
    run_watch(
        _default_settings(), [TARGET], tmp_path, rounds=0, interval_sec=0,
        client=client, sleeper=lambda _s: None,
    )
    assert len(client.calls) == 1


def test_discover_targets_skips_unreadable_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discovery keeps only events whose sides can all be priced."""
    events = [
        {"slug": "good-1", "title": "USA vs. Mexico",
         "markets": [{"slug": "good-1-usa"}, {"slug": "good-1-draw"}, {"slug": "good-1-mex"}]},
        {"slug": "not-a-match", "title": "Will X happen?", "markets": []},
    ]
    monkeypatch.setattr(
        "soccer_signal_pipeline.watch.httpx.get",
        lambda *a, **k: type("R", (), {"json": staticmethod(lambda: events)})(),
    )
    monkeypatch.setattr(
        "soccer_signal_pipeline.polymarket.match_sides_to_markets",
        lambda markets, home, away, slug: {s: s for s in ("home", "draw", "away")},
    )
    found = discover_targets(_StubClient(_default_settings()), limit=5)
    assert [t.slug for t in found] == ["good-1"]


def _patch_events(monkeypatch: pytest.MonkeyPatch, events: list[dict]) -> None:
    """Serve a canned event list to discovery."""
    monkeypatch.setattr(
        "soccer_signal_pipeline.watch.httpx.get",
        lambda *a, **k: type("R", (), {"json": staticmethod(lambda: events)})(),
    )
    monkeypatch.setattr(
        "soccer_signal_pipeline.polymarket.match_sides_to_markets",
        lambda markets, home, away, slug: {s: s for s in ("home", "draw", "away")},
    )


def _events(*pairs: tuple[str, str]) -> list[dict]:
    """Build match events from ``(slug, endDate)`` pairs."""
    return [
        {"slug": slug, "title": f"Team A {index} vs. Team B {index}", "endDate": end}
        for index, (slug, end) in enumerate(pairs)
    ]


def test_min_liquidity_filters_thin_books(monkeypatch: pytest.MonkeyPatch) -> None:
    """A floor drops events whose best side is too thin to matter."""
    _patch_events(monkeypatch, _events(("a", "2026-03-01"), ("b", "2026-03-02")))
    thin = _StubClient(_default_settings(), liquidity=50.0)
    assert len(discover_targets(thin, limit=5, min_liquidity=100)) == 0
    assert len(discover_targets(thin, limit=5, min_liquidity=10)) == 2
    assert len(discover_targets(thin, limit=5)) == 2


def test_max_spread_filters_placeholder_books(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 0.001 / 0.999 placeholder book quotes very wide and must be skipped."""
    _patch_events(monkeypatch, _events(("a", "2026-03-01")))
    wide = _StubClient(_default_settings(), spread=0.90)
    assert discover_targets(wide, limit=5, max_spread=0.30) == []
    tight = _StubClient(_default_settings(), spread=0.05)
    assert len(discover_targets(tight, limit=5, max_spread=0.30)) == 1


def test_discovery_stops_early_when_ordered_by_kickoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading a book is a network call, so a soonest-order sweep stops at ``limit``."""
    _patch_events(monkeypatch, _events(*[(f"s{i}", f"2026-04-{i + 1:02d}") for i in range(10)]))
    client = _StubClient(_default_settings())
    found = discover_targets(client, limit=2)
    assert len(found) == 2
    assert len(client.calls) == 2, "should not sweep every event"


def test_discovery_liquidity_sort_needs_full_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ranking by liquidity requires seeing every candidate first."""
    _patch_events(monkeypatch, _events(*[(f"s{i}", f"2026-04-{i + 1:02d}") for i in range(4)]))
    client = _StubClient(_default_settings())
    found = discover_targets(client, limit=2, sort_by="liquidity")
    assert len(found) == 2
    assert len(client.calls) == 4


def test_scan_limit_bounds_the_network_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    """A strict filter cannot walk the whole feed: the scan stops at the cap."""
    _patch_events(monkeypatch, _events(*[(f"s{i}", f"2026-04-{i + 1:02d}") for i in range(20)]))
    client = _StubClient(_default_settings(), liquidity=1.0)
    found = discover_targets(client, limit=5, min_liquidity=999, scan_limit=3)
    assert found == []
    assert len(client.calls) == 3


def _default_settings() -> Settings:
    """Repository config without reading .env."""
    from soccer_signal_pipeline.config import load_settings

    from .conftest import PROJECT_ROOT

    return load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
