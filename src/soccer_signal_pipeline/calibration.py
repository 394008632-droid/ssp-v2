"""Spread / depth calibration report built from ``market_log.jsonl``.

Answers one question: **what would each ``max_spread`` / ``min_ask_size`` setting
actually let through?** Instead of guessing the thresholds, look at the measured
distribution of a real book history and read the pass rate off it.

Report sections:

1. per-side spread quantiles (p10..p99, max);
2. pass rate for a ladder of ``max_spread`` candidates, per side and overall;
3. the same ladder for ``min_ask_size``;
4. a **joint** table: a side only trades when both gates pass, so the two effects
   multiply - shown per side and combined;
5. threshold suggestions from the observed quantiles, and a sample-size warning.

Nothing here calls a model or the network: it is pure arithmetic over the log.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SIDES: tuple[str, ...] = ("home", "draw", "away")
DEFAULT_SPREAD_THRESHOLDS: tuple[float, ...] = (0.10, 0.12, 0.15, 0.18, 0.20, 0.25, 0.30, 0.50)
DEFAULT_DEPTH_THRESHOLDS: tuple[float, ...] = (25.0, 50.0, 100.0, 200.0, 500.0)
QUANTILES: tuple[float, ...] = (10, 25, 50, 75, 90, 95, 99)
# Below this many samples per side, a percentile is noise rather than a signal.
MIN_SAMPLES_FOR_ADVICE = 30


@dataclass
class SideStats:
    """Observed spreads and ask depths for one side."""

    spreads: list[float] = field(default_factory=list)
    ask_sizes: list[float] = field(default_factory=list)
    pairs: list[tuple[float, float]] = field(default_factory=list)

    @property
    def count(self) -> int:
        """Number of observations for this side."""
        return len(self.spreads)


@dataclass
class LogReport:
    """Everything the report needs, computed once."""

    total_records: int
    by_side: dict[str, SideStats]
    by_match: dict[str, int]
    by_mode: dict[str, int]

    def side(self, name: str) -> SideStats:
        """Stats for one side (empty when absent)."""
        return self.by_side.get(name, SideStats())


def load_records(path: Path, *, live_only: bool = False) -> list[dict[str, Any]]:
    """Read the JSONL log, skipping blank, malformed and (optionally) fixture lines."""
    records: list[dict[str, Any]] = []
    if not path.is_file():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if live_only and record.get("mode") != "live":
            continue
        if record.get("spread") is None:
            continue
        records.append(record)
    return records


def summarise_records(records: list[dict[str, Any]]) -> LogReport:
    """Group records by side and count them by match and by mode."""
    by_side: dict[str, SideStats] = defaultdict(SideStats)
    by_match: dict[str, int] = defaultdict(int)
    by_mode: dict[str, int] = defaultdict(int)
    for record in records:
        side = str(record.get("side", "")).lower()
        if side not in SIDES:
            continue
        stats = by_side[side]
        spread = float(record["spread"])
        ask = float(record.get("ask_size") or 0.0)
        stats.spreads.append(spread)
        stats.ask_sizes.append(ask)
        stats.pairs.append((spread, ask))
        by_match[str(record.get("match", "?"))] += 1
        by_mode[str(record.get("mode", "?"))] += 1
    return LogReport(
        total_records=len(records),
        by_side=dict(by_side),
        by_match=dict(by_match),
        by_mode=dict(by_mode),
    )


def percentile(values: list[float], pct: float) -> float | None:
    """Linear-interpolated percentile (``pct`` in 0..100)."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * pct / 100.0
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def pass_rate(stats: SideStats, *, max_spread: float, min_ask: float = 0.0) -> float | None:
    """Share of observations that clear BOTH gates, as a percentage."""
    if not stats.pairs:
        return None
    passed = sum(1 for spread, ask in stats.pairs if spread <= max_spread and ask >= min_ask)
    return passed / len(stats.pairs) * 100.0


def suggest(stats: SideStats) -> str:
    """Turn a side's quantiles into a concrete threshold suggestion."""
    if stats.count < MIN_SAMPLES_FOR_ADVICE:
        return f"only {stats.count} sample(s); collect more before tuning"
    p50 = percentile(stats.spreads, 50)
    p75 = percentile(stats.spreads, 75)
    p90 = percentile(stats.spreads, 90)
    assert p50 is not None and p75 is not None and p90 is not None
    return (
        f"p50={p50:.3f} p75={p75:.3f} p90={p90:.3f} -> max_spread around "
        f"{p75:.2f} (admits ~25%) to {p90:.2f} (admits ~10%)"
    )


def format_quantile_table(report: LogReport) -> list[str]:
    """Section 1: spread quantiles per side."""
    header = f"{'side':<6}{'count':>7}" + "".join(f"{f'p{int(q)}':>7}" for q in QUANTILES) + f"{'max':>7}"
    lines = ["", "spread quantiles (live book)", header, "-" * len(header)]
    for side in SIDES:
        stats = report.side(side)
        if not stats.count:
            lines.append(f"{side:<6}{0:>7}")
            continue
        cells = "".join(f"{percentile(stats.spreads, q):>7.3f}" for q in QUANTILES)
        lines.append(f"{side:<6}{stats.count:>7}{cells}{max(stats.spreads):>7.3f}")
    return lines


def format_spread_ladder(report: LogReport, thresholds: tuple[float, ...]) -> list[str]:
    """Section 2: pass rate per spread threshold."""
    header = f"{'max_spread':>11}" + "".join(f"{s:>9}" for s in SIDES) + f"{'overall':>9}"
    lines = ["", "pass rate if max_spread were set to...", header, "-" * len(header)]
    for threshold in thresholds:
        cells = ""
        passed = total = 0
        for side in SIDES:
            stats = report.side(side)
            rate = pass_rate(stats, max_spread=threshold)
            cells += f"{'n/a' if rate is None else f'{rate:.0f}%':>9}"
            if rate is not None:
                passed += sum(1 for s, _ in stats.pairs if s <= threshold)
                total += stats.count
        overall = f"{passed / total * 100:.0f}%" if total else "n/a"
        lines.append(f"{threshold:>11.2f}{cells}{overall:>9}")
    return lines


def format_depth_ladder(report: LogReport, thresholds: tuple[float, ...]) -> list[str]:
    """Section 3: pass rate per ask-depth floor."""
    header = f"{'min_ask':>11}" + "".join(f"{s:>9}" for s in SIDES)
    lines = ["", "pass rate if min_ask_size were set to...", header, "-" * len(header)]
    for floor in thresholds:
        cells = ""
        for side in SIDES:
            stats = report.side(side)
            if not stats.count:
                cells += f"{'n/a':>9}"
                continue
            rate = sum(1 for _, ask in stats.pairs if ask >= floor) / stats.count * 100
            cells += f"{rate:>8.0f}%"
        lines.append(f"{floor:>11.0f}{cells}")
    return lines


def _joint_percent(report: LogReport, spread: float, depth: float) -> str:
    """Share of all samples clearing both ``spread`` and ``depth``, as text."""
    passed = total = 0
    for side in SIDES:
        stats = report.side(side)
        passed += sum(1 for s, a in stats.pairs if s <= spread and a >= depth)
        total += stats.count
    return "n/a" if not total else f"{passed / total * 100:.0f}%"


def _current_rows(
    report: LogReport, current_spread: dict[str, float], current_depth: dict[str, float]
) -> list[str]:
    """One line per side showing what the configured thresholds would admit."""
    lines = ["", "with your CURRENT config:"]
    for side in SIDES:
        stats = report.side(side)
        rate = pass_rate(stats, max_spread=current_spread[side], min_ask=current_depth[side])
        shown = "no samples yet" if rate is None else f"{rate:.0f}% of {stats.count} samples"
        lines.append(
            f"  {side:<5} spread<={current_spread[side]:.2f} & ask>={current_depth[side]:.0f}"
            f"  ->  {shown}"
        )
    return lines


def format_joint_table(
    report: LogReport,
    spreads: tuple[float, ...],
    depths: tuple[float, ...],
    *,
    current_spread: dict[str, float] | None = None,
    current_depth: dict[str, float] | None = None,
) -> list[str]:
    """Section 4: both gates at once, per side, using a single (spread, depth) pair.

    A side trades only when it clears the spread ceiling AND the ask floor, so the
    combined pass rate is the number that matters, not the two alone.
    """
    lines = [
        "",
        "joint pass rate (spread <= X AND ask >= Y), overall across sides",
        f"{'':>11}" + "".join(f"{f'ask>={int(d)}':>12}" for d in depths),
        "-" * (11 + 12 * len(depths)),
    ]
    for spread in spreads:
        cells = "".join(f"{_joint_percent(report, spread, d):>12}" for d in depths)
        lines.append(f"{'spread<=':>9}{spread:>6.2f}{cells}")
    if current_spread and current_depth:
        lines += _current_rows(report, current_spread, current_depth)
    return lines


def format_advice(report: LogReport) -> list[str]:
    """Section 5: per-side suggestions."""
    lines = ["", "suggestions", "-" * 60]
    for side in SIDES:
        lines.append(f"  {side:<5} {suggest(report.side(side))}")
    weakest = min((report.side(s).count for s in SIDES), default=0)
    if weakest < MIN_SAMPLES_FOR_ADVICE:
        lines.append("")
        lines.append(
            f"  NOTE: only {weakest} sample(s) on the thinnest side. Collect several "
            f"days of `watch` data before trusting these numbers; {MIN_SAMPLES_FOR_ADVICE}+ "
            f"per side is the minimum for a usable percentile."
        )
    return lines


def build_report(
    records: list[dict[str, Any]],
    *,
    spreads: tuple[float, ...] = DEFAULT_SPREAD_THRESHOLDS,
    depths: tuple[float, ...] = DEFAULT_DEPTH_THRESHOLDS,
    current_spread: dict[str, float] | None = None,
    current_depth: dict[str, float] | None = None,
) -> str:
    """Render the whole calibration report as text."""
    report = summarise_records(records)
    header = [
        "=" * 72,
        f"records: {report.total_records}   matches: {len(report.by_match)}   "
        f"by mode: {report.by_mode or '{}'}",
        "=" * 72,
    ]
    lines = header + format_quantile_table(report)
    lines += format_spread_ladder(report, spreads)
    lines += format_depth_ladder(report, depths)
    lines += format_joint_table(
        report, spreads, depths, current_spread=current_spread, current_depth=current_depth
    )
    lines += format_advice(report)
    return "\n".join(lines)


def current_thresholds(settings: Any) -> tuple[dict[str, float], dict[str, float]]:
    """Read the configured ceilings and floors into plain dicts."""
    decision = settings.decision
    spreads = {side: decision.spread_ceiling(side) for side in SIDES}
    depths = {side: decision.ask_floor(side) for side in SIDES}
    return spreads, depths


__all__ = [
    "DEFAULT_DEPTH_THRESHOLDS",
    "DEFAULT_SPREAD_THRESHOLDS",
    "LogReport",
    "SideStats",
    "build_report",
    "current_thresholds",
    "format_advice",
    "format_depth_ladder",
    "format_joint_table",
    "format_quantile_table",
    "format_spread_ladder",
    "load_records",
    "pass_rate",
    "percentile",
    "summarise_records",
    "suggest",
]
