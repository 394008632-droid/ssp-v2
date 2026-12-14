#!/usr/bin/env python3
"""Retry the #107 live order through the real LiveTrader code path.

Ryan asked (2026-12-07 21:51): try placing #107 with code, see why it keeps
failing; if it fails, fall back to the device browser. This script calls
LiveTrader.on_signal for the #107 prediction exactly as the loop would.
It APPENDS a new intent row to signals/live_orders.jsonl (same as the loop
re-attempting) and prints the outcome. Idempotency guard prevents a double
order if one already has an order_id.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from soccer_signal_pipeline.config import load_settings
from soccer_signal_pipeline.live_trading import LiveTrader
from soccer_signal_pipeline.models import MarketSnapshot
from soccer_signal_pipeline.results import load_predictions

ROOT = Path(__file__).resolve().parent
SLUG = "acle-est-nef-2026-12-07"
TOKEN_ID = "1283841054499464517589035832742555117800886026871448616058709777854826020864"

settings = load_settings(ROOT / "config" / "default.yaml")
print("mode:", settings.live.mode, "| enabled:", settings.live.enabled,
      "| order_sig:", settings.live.order_signature_type,
      "| balance_sig:", settings.live.signature_type,
      "| socks:", settings.live.socks_proxy)

preds = load_predictions(ROOT / "signals" / "predictions.jsonl")
pred = next((p for p in preds if p.slug == SLUG), None)
if pred is None:
    print("prediction not found:", SLUG)
    sys.exit(1)
print("prediction:", pred.match, pred.side, "model_prob", pred.model_prob,
      "entry", pred.entry_price, "edge", pred.edge, pred.confidence)

# Current book (Gamma Yes 0.415 at 21:51; signal-time ask was 0.42 with
# 1515.99 depth). Snapshot only feeds the intent record / would_fill note;
# the order itself uses entry 0.42 x 10 shares.
now = datetime.now(timezone.utc)
snap = MarketSnapshot(
    mid_price=0.4125,
    best_bid=0.41,
    best_ask=0.415,
    spread=0.005,
    liquidity=1515.99,
    bid_size=1000.0,
    ask_size=1515.99,
    fetched_at=now,
)

trader = LiveTrader(settings.live, ROOT / "signals")
intent = trader.on_signal(pred, snap, TOKEN_ID)
print("--- result ---")
print("order_id:", intent.order_id)
print("order_status:", intent.order_status)
print("blocked_reason:", intent.blocked_reason)
print("placed_at:", intent.placed_at)
print("note:", intent.note)
