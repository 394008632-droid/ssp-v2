#!/usr/bin/env python3
"""Read-only summary for the original-config soccer simulate line.

Reads signals_original/predictions.jsonl (written/settled by the original
loop itself). Settled = outcome non-null; win = side == outcome;
flat5 PnL = 5*(1-entry_price) on a win, -5*entry_price on a loss.
Never writes anything; original source/config untouched.
"""
import json
from pathlib import Path

path = Path(__file__).parent / "signals_original" / "predictions.jsonl"
rows = []
if path.is_file():
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
settled = [r for r in rows if r.get("outcome")]
wins = [r for r in settled if r.get("side") == r.get("outcome")]
pnl = sum(5 * (1 - r["entry_price"]) if r in wins else -5 * r["entry_price"] for r in settled)
cost = sum(5 * r["entry_price"] for r in settled)
print(json.dumps({
    "registered": len(rows), "settled": len(settled), "wins": len(wins),
    "losses": len(settled) - len(wins), "flat5_pnl": round(pnl, 2),
    "roi": round(pnl / cost, 4) if cost else None,
    "open": len(rows) - len(settled),
}, ensure_ascii=False))
