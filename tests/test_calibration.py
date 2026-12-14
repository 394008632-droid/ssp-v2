"""Calibration report: quantiles, threshold ladders and the joint gate table."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from soccer_signal_pipeline.calibration import (
    MIN_SAMPLES_FOR_ADVICE,
    SideStats,
    build_report,
    current_thresholds,
    format_joint_table,
    load_records,
    pass_rate,
    percentile,
    suggest,
    summarise_records,
)


def _write_log(path: Path, rows: list[dict]) -> Path:
    """Write records as JSONL."""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
    return path


def _row(side: str, spread: float, ask: float, *, mode: str = "live", match: str = "A vs B") -> dict:
    """Build one log record."""
    return {
        "timestamp": "2026-10-31T00:00:00+00:00",
        "match": match,
        "slug": "slug",
        "side": side,
        "best_bid": 0.1,
        "best_ask": 0.2,
        "mid": 0.15,
        "spread": spread,
        "bid_size": 100,
        "ask_size": ask,
        "liquidity": 200,
        "mode": mode,
    }


def test_percentile_interpolates() -> None:
    """Percentiles use linear interpolation, matching the provided formula."""
    data = [0.0, 1.0, 2.0, 3.0, 4.0]
    assert percentile(data, 0) == pytest.approx(0.0)
    assert percentile(data, 50) == pytest.approx(2.0)
    assert percentile(data, 100) == pytest.approx(4.0)
    assert percentile(data, 25) == pytest.approx(1.0)
    assert percentile([], 50) is None


def test_load_records_skips_malformed_and_blank(tmp_path: Path) -> None:
    """A corrupt line never breaks the report."""
    path = tmp_path / "log.jsonl"
    path.write_text(
        json.dumps(_row("home", 0.1, 500)) + "\n\n{not json\n" + json.dumps(_row("draw", 0.2, 500)) + "\n",
        encoding="utf-8",
    )
    records = load_records(path)
    assert len(records) == 2


def test_live_only_filters_fixtures(tmp_path: Path) -> None:
    """Fixture rows are excluded when asked, so calibration uses real books only."""
    path = _write_log(tmp_path / "log.jsonl", [
        _row("home", 0.01, 5000, mode="dry_run"),
        _row("home", 0.30, 100, mode="live"),
    ])
    assert len(load_records(path)) == 2
    live = load_records(path, live_only=True)
    assert len(live) == 1
    assert live[0]["spread"] == pytest.approx(0.30)


def test_pass_rate_counts_both_gates() -> None:
    """A sample passes only when it clears spread AND depth."""
    stats = SideStats()
    stats.pairs = [(0.05, 500.0), (0.05, 10.0), (0.50, 500.0)]
    stats.spreads = [p[0] for p in stats.pairs]
    assert pass_rate(stats, max_spread=0.10) == pytest.approx(200 / 3)
    assert pass_rate(stats, max_spread=0.10, min_ask=100.0) == pytest.approx(100 / 3)
    assert pass_rate(SideStats(), max_spread=0.1) is None


def test_summary_groups_by_side_match_and_mode() -> None:
    """Grouping counts per side, per match and per mode."""
    records = [
        _row("home", 0.1, 500, match="A vs B"),
        _row("home", 0.2, 500, match="A vs B"),
        _row("draw", 0.3, 100, match="C vs D", mode="simulate"),
    ]
    report = summarise_records(records)
    assert report.total_records == 3
    assert report.side("home").count == 2
    assert report.side("draw").count == 1
    assert report.by_match["A vs B"] == 2
    assert report.by_mode == {"live": 2, "simulate": 1}


def test_report_contains_every_section() -> None:
    """The rendered report has quantiles, both ladders, the joint table and advice."""
    records = [_row(side, 0.05 + i * 0.01, 500, match=f"m{i}") for i in range(3) for side in ("home", "draw", "away")]
    text = build_report(records, current_spread={"home": 0.15, "draw": 0.20, "away": 0.15},
                        current_depth={"home": 100, "draw": 50, "away": 100})
    assert "spread quantiles" in text
    assert "pass rate if max_spread" in text
    assert "pass rate if min_ask_size" in text
    assert "joint pass rate" in text
    assert "with your CURRENT config" in text
    assert "suggestions" in text


def test_joint_table_is_stricter_than_either_gate_alone() -> None:
    """The joint pass rate can never exceed the pass rate of a single gate."""
    records = [
        _row("home", 0.05, 500),
        _row("home", 0.05, 5),
        _row("home", 0.50, 500),
    ]
    report = summarise_records(records)
    joint = "\n".join(
        format_joint_table(report, spreads=(0.10,), depths=(100.0,), current_spread=None)
    )
    # only one of three clears both; the table shows it as a percentage
    assert "33%" in joint


def test_suggest_warns_on_thin_samples() -> None:
    """Fewer than the minimum sample count yields a warning, not a number."""
    stats = SideStats()
    stats.spreads = [0.05, 0.06, 0.07]
    stats.pairs = [(s, 500) for s in stats.spreads]
    message = suggest(stats)
    assert "sample" in message
    assert "p50" not in message


def test_suggest_gives_a_range_with_enough_samples() -> None:
    """With enough data the suggestion quotes p75 and p90."""
    stats = SideStats()
    stats.spreads = [i / 100 for i in range(MIN_SAMPLES_FOR_ADVICE)]
    stats.pairs = [(s, 500) for s in stats.spreads]
    message = suggest(stats)
    assert "p75=" in message and "p90=" in message
    assert "max_spread around" in message


def test_current_thresholds_reads_config(settings) -> None:  # type: ignore[no-untyped-def]
    """The report shows the thresholds actually configured."""
    spreads, depths = current_thresholds(settings)
    assert spreads["draw"] == pytest.approx(settings.decision.spread_ceiling("draw"))
    assert depths["draw"] == pytest.approx(settings.decision.ask_floor("draw"))


def test_cli_calibrate_end_to_end(tmp_path: Path) -> None:
    """The calibrate command prints a report for a real log."""
    from soccer_signal_pipeline.cli import main

    from .conftest import PROJECT_ROOT

    _write_log(tmp_path / "market_log.jsonl", [_row("home", 0.05, 500), _row("draw", 0.15, 80)])
    code = main([
        "--config", str(PROJECT_ROOT / "config" / "default.yaml"),
        "calibrate", "--out", str(tmp_path), "--live-only",
    ])
    assert code == 0


def test_cli_calibrate_without_log(tmp_path: Path) -> None:
    """No history is a clean failure with a hint."""
    from soccer_signal_pipeline.cli import main

    from .conftest import PROJECT_ROOT

    code = main([
        "--config", str(PROJECT_ROOT / "config" / "default.yaml"),
        "calibrate", "--out", str(tmp_path),
    ])
    assert code == 1
