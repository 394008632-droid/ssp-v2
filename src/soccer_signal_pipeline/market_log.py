"""Append-only order-book log for backtesting.

Every run appends one JSON line per side to ``signals/market_log.jsonl``. A JSONL
file is chosen over the 9-field signal because backtesting needs *time series*:
the same market observed many times, with the full book at each observation.

Each record is self-describing, so a backtest can reconstruct the exact decision
inputs without re-reading the pipeline's own code:

    {timestamp, match, slug, side, token, best_bid, best_ask, mid, spread,
     bid_size, ask_size, liquidity, mode}

Lines are appended with a single ``write`` and never rewritten, so a crashed run
cannot corrupt earlier history.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import SIDES, MarketSnapshot, MatchRequest

MARKET_LOG_NAME = "market_log.jsonl"


def _record(
    request: MatchRequest,
    side: str,
    snapshot: MarketSnapshot,
    mode: str,
    slug: str,
) -> dict[str, Any]:
    """Build one JSONL record for a single side's book."""
    return {
        "timestamp": snapshot.fetched_at.astimezone(UTC).isoformat(),
        "match": request.label,
        "slug": slug,
        "side": side,
        "best_bid": snapshot.best_bid,
        "best_ask": snapshot.best_ask,
        "mid": snapshot.mid_price,
        "spread": snapshot.spread,
        "bid_size": snapshot.bid_size,
        "ask_size": snapshot.ask_size,
        "liquidity": snapshot.liquidity,
        "mode": mode,
    }


def append_market_snapshot(
    request: MatchRequest,
    markets: dict[str, MarketSnapshot],
    out_dir: Path,
    *,
    mode: str = "live",
    slug: str | None = None,
) -> Path:
    """Append one line per side to ``market_log.jsonl``.

    Args:
        request: The match being analysed.
        markets: Side -> book, as the decision layer saw it.
        out_dir: Signal directory; the log lives beside ``latest.json``.
        mode: ``live`` / ``simulate`` / ``dry_run``, so fixtures can be filtered
            out before a backtest uses the history.
        slug: Market slug or condition id (defaults to the request's).

    Returns:
        Path to the log file.

    Raises:
        OSError: The directory or file cannot be written.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / MARKET_LOG_NAME
    market_slug = slug or request.polymarket_slug or request.condition_id or ""
    with open(target, "a", encoding="utf-8", newline="\n") as handle:
        for side in SIDES:
            snapshot = markets.get(side)
            if snapshot is None:
                continue
            record = _record(request, side, snapshot, mode, market_slug)
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
    return target


def read_market_log(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL market log into records, skipping blank or malformed lines."""
    records: list[dict[str, Any]] = []
    if not path.is_file():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            records.append(json.loads(stripped))
        except json.JSONDecodeError:
            continue
    return records


def history_for(records: list[dict[str, Any]], slug: str, side: str) -> list[dict[str, Any]]:
    """Filter a log to one market/side history, oldest first."""
    picked = [r for r in records if r.get("slug") == slug and r.get("side") == side]
    return sorted(picked, key=lambda r: str(r.get("timestamp", "")))


def summarise(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Basic statistics over a log, useful before trusting it for backtests."""
    if not records:
        return {"count": 0}
    spreads = [float(r["spread"]) for r in records if "spread" in r]
    asks = [float(r["ask_size"]) for r in records if "ask_size" in r]
    timestamps = sorted(str(r.get("timestamp", "")) for r in records if r.get("timestamp"))
    return {
        "count": len(records),
        "markets": len({(r.get("slug"), r.get("side")) for r in records}),
        "first": timestamps[0] if timestamps else None,
        "last": timestamps[-1] if timestamps else None,
        "median_spread": sorted(spreads)[len(spreads) // 2] if spreads else None,
        "median_ask_size": sorted(asks)[len(asks) // 2] if asks else None,
    }


def now_iso() -> str:
    """Current UTC timestamp, exposed for callers that need the same format."""
    return datetime.now(tz=UTC).isoformat()


__all__ = [
    "MARKET_LOG_NAME",
    "append_market_snapshot",
    "history_for",
    "now_iso",
    "read_market_log",
    "summarise",
]
