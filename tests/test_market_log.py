"""Order-book log: append-only history that a backtest can replay."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from soccer_signal_pipeline.market_log import (
    MARKET_LOG_NAME,
    append_market_snapshot,
    history_for,
    read_market_log,
    summarise,
)
from soccer_signal_pipeline.models import MatchRequest

from .conftest import make_market

REQ = MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug="usa-vs-mexico")


def _books() -> dict:
    """One book per side with distinct, recognisable values."""
    return {
        "home": make_market(0.43, spread=0.02, liquidity=5000.0),
        "draw": make_market(0.27, spread=0.04, liquidity=800.0),
        "away": make_market(0.29, spread=0.01, liquidity=3000.0),
    }


def test_one_line_per_side(tmp_path: Path) -> None:
    """Every side becomes its own record."""
    path = append_market_snapshot(REQ, _books(), tmp_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert [json.loads(line)["side"] for line in lines] == ["home", "draw", "away"]


def test_record_carries_the_full_book(tmp_path: Path) -> None:
    """A backtest needs bid, ask, mid, spread and both depths, not just the mid."""
    path = append_market_snapshot(REQ, _books(), tmp_path)
    record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    for field in ("timestamp", "match", "slug", "side", "best_bid", "best_ask",
                  "mid", "spread", "bid_size", "ask_size", "liquidity", "mode"):
        assert field in record
    books = _books()
    assert record["best_bid"] == pytest.approx(books["home"].best_bid)
    assert record["best_ask"] == pytest.approx(books["home"].best_ask)
    assert record["mid"] == pytest.approx(books["home"].mid_price)
    assert record["spread"] == pytest.approx(books["home"].spread)
    assert record["ask_size"] == pytest.approx(books["home"].ask_size)
    assert record["slug"] == "usa-vs-mexico"


def test_log_accumulates_across_runs(tmp_path: Path) -> None:
    """Appending is never destructive: history grows across runs."""
    append_market_snapshot(REQ, _books(), tmp_path, mode="live")
    append_market_snapshot(REQ, _books(), tmp_path, mode="live")
    records = read_market_log(tmp_path / MARKET_LOG_NAME)
    assert len(records) == 6
    assert {r["mode"] for r in records} == {"live"}


def test_mode_is_recorded_so_fixtures_can_be_filtered(tmp_path: Path) -> None:
    """Dry-run rows are tagged, so they never pollute a real backtest."""
    append_market_snapshot(REQ, _books(), tmp_path, mode="dry_run")
    append_market_snapshot(REQ, _books(), tmp_path, mode="live")
    records = read_market_log(tmp_path / MARKET_LOG_NAME)
    live = [r for r in records if r["mode"] == "live"]
    assert len(live) == 3


def test_missing_side_is_skipped(tmp_path: Path) -> None:
    """A side with no book simply has no record."""
    books = _books()
    del books["draw"]
    path = append_market_snapshot(REQ, books, tmp_path)
    records = read_market_log(path)
    assert {r["side"] for r in records} == {"home", "away"}


def test_history_for_filters_and_sorts(tmp_path: Path) -> None:
    """History is filtered to one market/side and ordered oldest first."""
    append_market_snapshot(REQ, _books(), tmp_path)
    append_market_snapshot(REQ, _books(), tmp_path)
    records = read_market_log(tmp_path / MARKET_LOG_NAME)
    history = history_for(records, "usa-vs-mexico", "home")
    assert len(history) == 2
    assert history[0]["timestamp"] <= history[-1]["timestamp"]


def test_malformed_lines_are_skipped(tmp_path: Path) -> None:
    """A corrupted line cannot break the reader."""
    path = tmp_path / MARKET_LOG_NAME
    append_market_snapshot(REQ, _books(), tmp_path)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("{not json\n\n")
    assert len(read_market_log(path)) == 3


def test_summarise_reports_spread_and_depth(tmp_path: Path) -> None:
    """The summary gives the numbers needed to judge log quality."""
    append_market_snapshot(REQ, _books(), tmp_path)
    stats = summarise(read_market_log(tmp_path / MARKET_LOG_NAME))
    assert stats["count"] == 3
    assert stats["markets"] == 3
    assert stats["median_spread"] is not None
    assert stats["median_ask_size"] is not None
    assert stats["first"] <= stats["last"]


def test_empty_log_summarises_cleanly(tmp_path: Path) -> None:
    """An absent log is not an error."""
    assert summarise([]) == {"count": 0}
    assert read_market_log(tmp_path / "nope.jsonl") == []


def test_cli_writes_the_market_log(tmp_path: Path) -> None:
    """A full CLI run leaves a log beside latest.json."""
    from soccer_signal_pipeline.cli import main

    from .conftest import PROJECT_ROOT

    code = main([
        "--config", str(PROJECT_ROOT / "config" / "default.yaml"),
        "run", "--home", "USA", "--away", "Mexico", "--slug", "usa-vs-mexico",
        "--dry-run", "--out", str(tmp_path),
    ])
    assert code == 0
    log = tmp_path / MARKET_LOG_NAME
    assert log.is_file()
    records = read_market_log(log)
    assert len(records) == 3
    assert all(r["mode"] == "dry_run" for r in records)
