#!/bin/bash
# (Re)install SSP systemd units (lost on VM replacement) and start them.
set -e
for u in ssp-tunnel ssp-soccer ssp-nba; do
  cp /home/hatch/workspace/ssp/deploy/$u.service /etc/systemd/system/$u.service
done
rm -f /home/hatch/workspace/ssp/signals/loop.pid /home/hatch/workspace/ssp/signals_nba/loop.pid
systemctl daemon-reload
systemctl enable --now ssp-tunnel ssp-soccer ssp-nba
