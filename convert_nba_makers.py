"""Convert unfilled NBA maker orders to market 30 min before kickoff.

Ryan 2026-12-11 08:50: NBA maker orders convert like soccer
("开球前半小时没成交就转市价，跟足球一样").
Reuses LiveTrader.convert_due_makers() with the soccer live config
(maker_mode, 30-min window, signal-ask+$0.01 hard cap) against the NBA
signals dir, so the NBA predictions ledger and live_orders rows are used.
Idempotent: a converted row is never converted again; rows outside the
window or past kickoff are skipped. Safe to run every 10 minutes.
Run: NO_PROXY=localhost,127.0.0.1 .venv/bin/python convert_nba_makers.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from soccer_signal_pipeline.config import load_settings
from soccer_signal_pipeline.live_trading import LiveTrader


def main() -> int:
    settings = load_settings(ROOT / "config" / "nba.yaml")  # NBA hard cap signal ask+0.01 (user 2026-12-29)
    trader = LiveTrader(settings.live, ROOT / "signals_nba")
    summary = trader.convert_due_makers()
    print(f"NBA convert: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
