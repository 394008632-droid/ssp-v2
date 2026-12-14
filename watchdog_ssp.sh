#!/usr/bin/env bash
# SSP simulate-loop watchdog script (run by the ssp-loop-watchdog cron every 10 min).
# DETECT-ONLY — it never restarts the loop itself.
# Proven 2026-12-02: loops started by a cron/hook worker die within ~90s of the
# worker ending (pids 2226, 1820, 1982 — setsid does NOT save them; the runtime
# reaps the ephemeral worker's process group/cgroup on exit). Only loops started
# by the main agent survive (pids 5388, 5411, 3736, 2950, 2422, 1986, 2210 — all
# lived until the next VM replacement). So on death this script only logs the
# death and exits 1; the cron worker reports it and the MAIN AGENT restarts the
# loop. The ssp-loop-watch hook still detects tradable signals and 402s.
# LIVENESS (fixed 2026-12-03): the pid check (kill -0) ALWAYS fails inside the
# cron worker's namespace, so it reported DEAD 5 times on 2026-12-02 while the
# loop was demonstrably running (predictions written after the "DEAD" reports).
# The loop cycles every 30 min and logs every cycle, so log freshness within
# 40 min is the real liveness signal; the pid check is kept only as a
# same-namespace bonus. A dead or hung loop goes log-stale within 40 min and
# is still caught, just not instantly.
set -euo pipefail

SSP="$HOME/workspace/ssp"
PID_FILE="$SSP/signals/loop.pid"
LOG_FILE="$SSP/logs/loop.log"
LOG="$SSP/watchdog.log"

now="$(date '+%Y-%m-%d %H:%M:%S')"
alive=0
if [ -f "$PID_FILE" ]; then
  pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || echo none)"
  if [ -n "${pid:-}" ] && [ "$pid" != "none" ] && kill -0 "$pid" 2>/dev/null; then alive=1; fi
fi
log_fresh=0
if [ -f "$LOG_FILE" ] && [ $(( $(date +%s) - $(stat -c %Y "$LOG_FILE") )) -le 2400 ]; then log_fresh=1; fi

main_dead=0
if [ "$log_fresh" -eq 0 ] && [ "$alive" -eq 0 ]; then main_dead=1; fi

# SHADOW loop (widened entry band 0.30-0.75): only checked once its pid file
# exists, i.e. after the shadow has been started. Same log-freshness rule as
# the main loop (the pid check is unreliable inside the cron namespace, see
# LIVENESS note above). A shadow death is logged distinctly and also exits 1
# so the cron worker reports it and the main agent restarts it.
shadow_dead=0
SHADOW_PID_FILE="$SSP/signals_shadow/loop.pid"
SHADOW_LOG_FILE="$SSP/logs/shadow_loop.log"
if [ -f "$SHADOW_PID_FILE" ]; then
  if [ ! -f "$SHADOW_LOG_FILE" ] || [ $(( $(date +%s) - $(stat -c %Y "$SHADOW_LOG_FILE") )) -gt 2400 ]; then
    shadow_dead=1
  fi
fi

if [ "$main_dead" -eq 1 ]; then
  echo "$now loop DEAD (alive=$alive log_fresh=$log_fresh) - NOT restarting (worker restarts die in ~90s); needs main-agent restart" >> "$LOG"
  exit 1
fi
if [ "$shadow_dead" -eq 1 ]; then
  echo "$now shadow loop DEAD (log_fresh=0) - NOT restarting; needs main-agent restart" >> "$LOG"
  exit 1
fi
exit 0
