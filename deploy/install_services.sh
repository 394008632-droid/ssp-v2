#!/bin/bash
# (Re)install SSP systemd units and start them. Canonical unit files live in
# this repo (persistent home storage); /etc/systemd/system copies may be lost
# on VM replacement, so re-run this after a replacement if services are down.
set -e
for u in ssp-tunnel ssp-soccer ssp-nba ssp-shadow ssp-copytrade ssp-lottery ssp-wechat-notify openclaw-gateway; do
  cp /home/hatch/workspace/ssp/deploy/$u.service /etc/systemd/system/$u.service
done
rm -f /home/hatch/workspace/ssp/signals/loop.pid \
      /home/hatch/workspace/ssp/signals_nba/loop.pid \
      /home/hatch/workspace/ssp/signals_shadow/loop.pid
systemctl daemon-reload
systemctl enable --now ssp-tunnel ssp-soccer ssp-nba ssp-shadow ssp-copytrade ssp-lottery ssp-wechat-notify openclaw-gateway
