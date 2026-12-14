#!/bin/bash
# SSP SHADOW loop launcher (widened entry band 0.30-0.75) — record-only.
# Same models, same gates otherwise; writes to signals_shadow/ so the main
# ledger is untouched. NEVER started by a worker: worker-started loops die in
# ~90s; only the main agent starts it (same rule as the main loop).
# Extra OpenRouter burn ~$0.5/day on top of the main loop's ~$0.27/day.
export NO_PROXY=localhost,127.0.0.1
export no_proxy=localhost,127.0.0.1
cd "$(dirname "$0")"
exec .venv/bin/python -m soccer_signal_pipeline --config config/shadow_wideband.yaml loop --simulate --window 24 --every 1800 --cycles 0 --out signals_shadow
