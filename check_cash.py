#!/usr/bin/env python3
"""Check the funder wallet's real Polymarket cash (one command).

Reads the live CLOB cash for the funder (deposit wallet, signature_type 3)
through the trader's own code path, plus the local ledger cash and the open
positions value (Data API v2, no auth), and prints the portfolio total.

    NO_PROXY=localhost,127.0.0.1 .venv/bin/python check_cash.py

The live cash is the ground truth: it sees browser-placed orders and the
shared PolymarketBot wallet. The ledger can drift (it only counts rows WITH
an order_id). Exit 0 always; a failed live read prints "unavailable" and
the ledger figure instead of a wrong number. Prints no secrets.
"""

import json
import os
import urllib.request
from pathlib import Path

# Override (not setdefault): an inherited no_proxy containing ::1 makes
# httpx fail client build with "Invalid port: ':1]'" (2027-01-02).
os.environ["NO_PROXY"] = "localhost,127.0.0.1"
os.environ["no_proxy"] = "localhost,127.0.0.1"

PROJECT_ROOT = Path(__file__).resolve().parent


def open_positions_value(funder: str) -> tuple[float | None, int]:
    """Sum of current_value over OPEN positions (Data API v2, cursor pages).

    Returns (total, open_count); (None, 0) when the positions read fails
    entirely, so the caller prints "unavailable" instead of a wrong $0.00.
    """
    total = 0.0
    count = 0
    cursor = None
    for _ in range(10):  # safety cap; the funder has only a few pages
        url = (
            "https://data-api.polymarket.com/v2/positions"
            f"?user={funder}&limit=100"
        )
        if cursor:
            url += f"&cursor={cursor}"
        try:
            # The Data API 403s the default Python-urllib UA (Cloudflare
            # error 1010); a browser UA is required.
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read())
        except Exception:
            return (None, 0) if count == 0 and total == 0.0 else (total, count)
        if "error" in data:
            return (None, 0) if count == 0 and total == 0.0 else (total, count)
        for row in data.get("data", []):
            if row.get("status") == "OPEN":
                total += float(row.get("current_value", 0.0))
                count += 1
        page = data.get("pagination", {})
        if not page.get("has_more") or not page.get("next_cursor"):
            break
        cursor = page["next_cursor"]
    return round(total, 4), count


def main() -> int:
    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.live_trading import LiveTrader

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml")
    # Soccer live is paused (log_only) but copy-trading still trades this
    # wallet; funder_cash_usdc() refuses in log_only, so flip the mode
    # in-memory for this read-only balance check (no order is placed).
    settings.live.mode = "live"
    trader = LiveTrader(settings.live, PROJECT_ROOT / "signals")
    funder = settings.live.funder or ""
    live = trader.funder_cash_usdc()
    ledger = trader.ledger_cash_usdc()
    positions_value, open_count = open_positions_value(funder)

    print(f"funder: {funder}")
    if live is None:
        print("live CLOB cash (sig_type=3): unavailable (tunnel/API down)")
    else:
        print(f"live CLOB cash (sig_type=3): ${live:.2f}")
    print(f"local ledger cash: ${ledger:.2f}")
    if positions_value is None:
        print("open positions value: unavailable (Data API down)")
    else:
        print(f"open positions value: ${positions_value:.2f} ({open_count} open)")
    if live is not None and positions_value is not None:
        print(f"portfolio total: ${live + positions_value:.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
