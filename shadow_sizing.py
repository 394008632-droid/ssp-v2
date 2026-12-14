#!/usr/bin/env python3
"""SSP shadow sizing tracker (item 1 of the 2026-12-03 ROI work).

Two-tier stake sizing, record-only: stake 2U when model_prob >= 0.55 else 1U.
The main simulation keeps flat 1U stakes; this script only reports what the
two-tier rule WOULD have done, split into:
  - baseline: trades made before Ryan approved shadow tracking
    (2026-12-03 09:31 CST = 01:31 UTC), frozen by construction;
  - forward: trades made at/after approval — the out-of-sample test set.
Run: NO_PROXY=localhost,127.0.0.1 .venv/bin/python shadow_sizing.py
(from ~/workspace/ssp). Writes the watermark the daily stats cron reads.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

from soccer_signal_pipeline.results import load_predictions

APPROVAL = datetime(2026, 12, 3, 1, 31, tzinfo=timezone.utc)
OUT = Path("/home/hatch/workspace/goals/soccer-signal-pipeline-simulation/hidden_files/ssp-shadow-sizing.json")


def ppu(r):
    return (1 - r.entry_price) / r.entry_price if r.outcome == r.side else -1.0


def stake(r):
    return 2 if r.model_prob >= 0.55 else 1


def stats(rows):
    settled = [r for r in rows if r.outcome is not None]
    if not settled:
        return {"settled": 0, "wins": 0, "flat_profit": 0.0, "flat_ev": None,
                "tier_profit": 0.0, "tier_staked": 0, "tier_ev": None}
    wins = sum(1 for r in settled if r.outcome == r.side)
    flat_profit = sum(ppu(r) for r in settled)
    tier_profit = sum(stake(r) * ppu(r) for r in settled)
    tier_staked = sum(stake(r) for r in settled)
    return {"settled": len(settled), "wins": wins,
            "flat_profit": round(flat_profit, 4),
            "flat_ev": round(flat_profit / len(settled), 4),
            "tier_profit": round(tier_profit, 4),
            "tier_staked": tier_staked,
            "tier_ev": round(tier_profit / tier_staked, 4)}


def main():
    preds = load_predictions(Path("signals/predictions.jsonl"))
    new = [p for p in preds if p.model_tag and not p.void]

    def made_at(p):
        m = p.made_at
        if isinstance(m, str):
            return datetime.fromisoformat(m.replace("Z", "+00:00"))
        return m

    baseline = [p for p in new if made_at(p) < APPROVAL]
    forward = [p for p in new if made_at(p) >= APPROVAL]
    wm = {"rule": "stake 2U if model_prob >= 0.55 else 1U (shadow only, main sim stays flat 1U)",
          "approval": "2026-12-03T01:31:00Z",
          "baseline": stats(baseline),
          "forward": {**stats(forward),
                      "pending": [p.slug for p in forward if p.outcome is None]},
          "updated_at": datetime.now(timezone.utc).isoformat()}
    OUT.write_text(json.dumps(wm, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(wm, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
