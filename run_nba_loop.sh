#!/bin/bash
# SSP NBA simulate loop launcher (this VM). Sim-only: config/nba.yaml has
# live.enabled=false + live.mode=log_only, so no orders are ever placed.
# - NO_PROXY must stay minimal: the sandbox NO_PROXY contains bracketed IPv6
#   entries that make httpx fail with "Invalid port: ':1]".
# - OPENROUTER_API_KEY must be in the environment (transient, never in this file).
export NO_PROXY=localhost,127.0.0.1
export no_proxy=localhost,127.0.0.1
cd "$(dirname "$0")"
exec .venv/bin/python -m soccer_signal_pipeline --config config/nba.yaml loop --simulate --window 24 --every 1800 --cycles 0 --out signals_nba
