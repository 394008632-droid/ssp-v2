#!/usr/bin/env python3
"""Calibrate ``max_spread`` / ``min_ask_size`` from real order-book history.

Reads ``signals/market_log.jsonl`` and prints:

1. per-side spread quantiles;
2. pass rate for each candidate ``max_spread``;
3. pass rate for each candidate ``min_ask_size``;
4. the **joint** pass rate (both gates at once) plus what your current config
   would admit;
5. concrete threshold suggestions per side.

Usage:
    python analyze_spread.py
    python analyze_spread.py --log signals/market_log.jsonl
    python analyze_spread.py --live-only
    python analyze_spread.py --thresholds 0.10 0.15 0.20 0.30
    python analyze_spread.py --depths 25 50 100 200
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from soccer_signal_pipeline.calibration import (  # noqa: E402
    DEFAULT_DEPTH_THRESHOLDS,
    DEFAULT_SPREAD_THRESHOLDS,
    build_report,
    current_thresholds,
    load_records,
)
from soccer_signal_pipeline.config import load_settings  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command line options."""
    parser = argparse.ArgumentParser(description="Spread/depth calibration report")
    parser.add_argument("--log", default="signals/market_log.jsonl", help="path to market_log.jsonl")
    parser.add_argument(
        "--thresholds", nargs="+", type=float, default=list(DEFAULT_SPREAD_THRESHOLDS),
        help="candidate max_spread values",
    )
    parser.add_argument(
        "--depths", nargs="+", type=float, default=list(DEFAULT_DEPTH_THRESHOLDS),
        help="candidate min_ask_size values",
    )
    parser.add_argument(
        "--live-only", action="store_true",
        help="ignore dry_run / simulate rows (recommended for real calibration)",
    )
    parser.add_argument("--config", default=None, help="config YAML used to show current thresholds")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the report and return a process exit code."""
    args = parse_args(argv)
    log_path = Path(args.log)
    if not log_path.is_file():
        print(f"no market log at {log_path}", file=sys.stderr)
        print("collect some first:  python -m soccer_signal_pipeline watch --discover 3", file=sys.stderr)
        return 1
    records = load_records(log_path, live_only=args.live_only)
    if not records:
        print(f"log at {log_path} has no usable spread records", file=sys.stderr)
        return 1
    try:
        settings = load_settings(args.config)
        spreads, depths = current_thresholds(settings)
    except Exception as exc:  # config is optional for the report
        print(f"(could not read config, skipping current-threshold row: {exc})", file=sys.stderr)
        spreads, depths = None, None
    print(
        build_report(
            records,
            spreads=tuple(args.thresholds),
            depths=tuple(args.depths),
            current_spread=spreads,
            current_depth=depths,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
