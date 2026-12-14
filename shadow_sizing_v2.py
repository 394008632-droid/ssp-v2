#!/usr/bin/env python3
"""SSP shadow tiered sizing v2 (Ryan 2026-12-13).

Purpose: decide per-bet share size (5-40) from the factors the 98-bet
report found discriminating, shadow-only. Live stays flat 20 shares.
Score: base 20
  edge 0.03-0.10 +10 | edge >=0.10 -10
  confidence medium/low +5 | high -5
  entry >=0.45 +10 | entry 0.40-0.45 -10
  Colombia league (slug col*) -10
Clamp 5..40. Forward set = predictions made at/after APPROVAL;
earlier rows are in-sample reference only (rule fitted on them).
Run: NO_PROXY=localhost,127.0.0.1 .venv/bin/python shadow_sizing_v2.py
"""
import json
from datetime import datetime, timezone
from pathlib import Path

from soccer_signal_pipeline.results import load_predictions

APPROVAL = datetime(2026, 12, 13, 2, 4, tzinfo=timezone.utc)  # 10:04 CST
OUT = Path("/home/hatch/workspace/goals/soccer-signal-pipeline-simulation/hidden_files/ssp-shadow-sizing-v2.json")


def shares(r):
    n = 20
    if 0.03 <= r.edge < 0.10:
        n += 10
    elif r.edge >= 0.10:
        n -= 10
    n += 5 if r.confidence in ("medium", "low") else -5
    if r.entry_price >= 0.45:
        n += 10
    elif 0.40 <= r.entry_price < 0.45:
        n -= 10
    if r.slug.startswith("col"):
        n -= 10
    return max(5, min(40, n))


def pnl(r, sh):
    return sh * (1 - r.entry_price) if r.outcome == r.side else -sh * r.entry_price


def stats(rows):
    settled = [r for r in rows if r.outcome and r.outcome != "void"]
    if not settled:
        return {"settled": 0}
    flat = sum(pnl(r, 20) for r in settled)
    flat_stake = sum(20 * r.entry_price for r in settled)
    tier = sum(pnl(r, shares(r)) for r in settled)
    tier_stake = sum(shares(r) * r.entry_price for r in settled)
    return {
        "settled": len(settled),
        "wins": sum(1 for r in settled if r.outcome == r.side),
        "flat20_profit_usd": round(flat, 2),
        "flat20_roi": round(flat / flat_stake, 4),
        "tiered_profit_usd": round(tier, 2),
        "tiered_roi": round(tier / tier_stake, 4),
        "avg_shares": round(sum(shares(r) for r in settled) / len(settled), 1),
    }


def main():
    rows = [r for r in load_predictions(Path("signals/predictions.jsonl")) if r.model_tag]
    def made(r):
        return datetime.fromisoformat(r.made_at.replace("Z", "+00:00"))
    forward = [r for r in rows if made(r) >= APPROVAL]
    baseline = [r for r in rows if made(r) < APPROVAL]
    out = {
        "approval_utc": APPROVAL.isoformat(),
        "rule": "base20; edge.03-.10 +10, edge>=.10 -10; conf med/low +5 high -5; entry>=.45 +10, .40-.45 -10; col -10; clamp 5-40",
        "baseline_insample": stats(baseline),
        "forward": stats(forward),
        "forward_pending": sum(1 for r in forward if not r.outcome),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
