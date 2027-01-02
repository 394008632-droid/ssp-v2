#!/bin/bash
# Original-config soccer simulate loop (user upload 2027-01-02), parallel to ssp-soccer.
# Original source/config under ~/workspace/ssp-original-upload are NEVER modified;
# this wrapper only injects OPENROUTER_API_KEY from ssp/.env at runtime (no copy,
# no signing keys) and points output to signals_original/. Simulate only: no --trade.
export NO_PROXY=localhost,127.0.0.1
export no_proxy=localhost,127.0.0.1
OPENROUTER_API_KEY=$(grep -E '^OPENROUTER_API_KEY=' /home/hatch/workspace/ssp/.env | head -1 | cut -d= -f2-)
export OPENROUTER_API_KEY
export PYTHONPATH=/home/hatch/workspace/ssp-original-upload/soccer-signal-pipeline/src
mkdir -p /home/hatch/workspace/ssp-original-runtime /home/hatch/workspace/ssp/signals_original
cd /home/hatch/workspace/ssp-original-runtime
exec /home/hatch/workspace/ssp/.venv/bin/python -m soccer_signal_pipeline loop --simulate --window 24 --every 1800 --cycles 0 --out /home/hatch/workspace/ssp/signals_original
