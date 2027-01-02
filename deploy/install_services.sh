#!/bin/bash
# (Re)install SSP systemd units and start them. Canonical unit files live in
# this repo (persistent home storage); /etc/systemd/system copies may be lost
# on VM replacement, so re-run this after a replacement if services are down.
set -e
for u in ssp-tunnel ssp-soccer ssp-soccer-original ssp-nba ssp-shadow ssp-btc-shadow ssp-wallet-track ssp-copytrade ssp-sports-shadow ssp-lottery ssp-ws-monitor ssp-wallet-watch ssp-shadow-sim ssp-wechat-notify openclaw-gateway; do
  cp /home/hatch/workspace/ssp/deploy/$u.service /etc/systemd/system/$u.service
done
rm -f /home/hatch/workspace/ssp/signals/loop.pid \
      /home/hatch/workspace/ssp/signals_original/loop.pid \
      /home/hatch/workspace/ssp-original-runtime/signals/loop.pid \
      /home/hatch/workspace/ssp/signals_nba/loop.pid \
      /home/hatch/workspace/ssp/signals_shadow/loop.pid
# OpenClaw gateway needs the egress proxy (direct egress is blocked);
# capture current proxy env for systemd, which does not inherit it.
if [ -n "$https_proxy" ]; then
  printf 'https_proxy=%s\nHTTPS_PROXY=%s\nhttp_proxy=%s\nHTTP_PROXY=%s\nall_proxy=%s\nALL_PROXY=%s\n' \
    "$https_proxy" "$https_proxy" "$https_proxy" "$https_proxy" "$https_proxy" "$https_proxy" \
    > /home/hatch/workspace/openclaw/proxy.env
  chmod 600 /home/hatch/workspace/openclaw/proxy.env
fi
systemctl daemon-reload
# A loop may have started a detached ssh tunnel in the window before units
# were reinstalled; it holds port 1080 and would crash-loop ssp-tunnel.
# Kill it first so the unit binds cleanly (2026-12-21, three incidents).
# Only when the unit is not already the listener: if ssp-tunnel is active,
# the ssh on 1080 is its own and must not be killed here.
if ! systemctl is-active --quiet ssp-tunnel; then
  pkill -f "[s]sh.*-D 1080.*Administrator@43.161.248.2" 2>/dev/null || true
  sleep 1
fi
# ssp-copytrade runs again since 2026-12-23 15:44 CST user decision:
# Ronaldinfung 5-share trial only (former targets stay shadow-only).
# 2026-12-31 slimming; 2027-01-02 user: only original uploaded soccer config runs
# (ssp-soccer-original, simulate only, original config/source unmodified);
# former ssp-soccer is a stopped line, history ledger soccer_home_midband_v2 kept.
systemctl enable --now ssp-tunnel ssp-soccer-original ssp-wallet-track ssp-copytrade ssp-sports-shadow ssp-wechat-notify openclaw-gateway
# Stopped lines must stay stopped even if a previous enable state survived:
# explicitly disable, then assert both lists (2026-12-21 audit).
systemctl disable --now ssp-soccer ssp-lottery ssp-ws-monitor ssp-wallet-watch ssp-shadow-sim ssp-nba ssp-shadow ssp-btc-shadow 2>/dev/null || true
sleep 2
fail=0
for u in ssp-tunnel ssp-soccer-original ssp-wallet-track ssp-copytrade ssp-sports-shadow ssp-wechat-notify openclaw-gateway; do
  systemctl is-active --quiet "$u" || { echo "INSTALL FAIL: $u not active"; fail=1; }
done
for u in ssp-soccer ssp-lottery ssp-ws-monitor ssp-wallet-watch ssp-shadow-sim ssp-nba ssp-shadow ssp-btc-shadow; do
  if systemctl is-active --quiet "$u"; then echo "INSTALL FAIL: stopped line $u is active"; fail=1; fi
  if systemctl is-enabled --quiet "$u" 2>/dev/null; then echo "INSTALL FAIL: stopped line $u is enabled"; fail=1; fi
done
exit $fail
