#!/bin/bash
# (Re)install SSP systemd units and start them. Canonical unit files live in
# this repo (persistent home storage); /etc/systemd/system copies may be lost
# on VM replacement, so re-run this after a replacement if services are down.
set -e
for u in ssp-tunnel ssp-soccer ssp-nba ssp-shadow ssp-btc-shadow ssp-wallet-track ssp-copytrade ssp-lottery ssp-ws-monitor ssp-wallet-watch ssp-shadow-sim ssp-wechat-notify openclaw-gateway; do
  cp /home/hatch/workspace/ssp/deploy/$u.service /etc/systemd/system/$u.service
done
rm -f /home/hatch/workspace/ssp/signals/loop.pid \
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
systemctl enable --now ssp-tunnel ssp-soccer ssp-nba ssp-shadow ssp-btc-shadow ssp-wallet-track ssp-copytrade ssp-wechat-notify openclaw-gateway
