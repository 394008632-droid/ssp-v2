#!/bin/bash
# Keep the SOCKS tunnel to the HK server (SSH on 443 via egress proxy) alive.
# The live trader routes its CLOB calls through 127.0.0.1:1080.
# Safe to run every few minutes: no-op when healthy.
#
# Ownership rule (2026-12-21, after three stray-ssh port fights in one day):
# when the ssp-tunnel systemd unit is installed, it is the ONLY owner of
# port 1080. Recovery goes through `systemctl restart ssp-tunnel`, never a
# detached `ssh -f` from a loop: a loop-started ssh holds the port, the unit
# then crash-loops on bind failure, and the stray is reaped unpredictably.
# The detached-ssh path below is only a fallback for the window after a VM
# replacement before deploy/install_services.sh has reinstalled the units;
# the installer kills any such stray before enabling the unit.
set -u
TUNNEL_LOG="/home/hatch/workspace/ssp/logs/socks_tunnel.log"
KEY="/home/hatch/.ssh/ssp_proxy"
HOST="43.161.248.2"
USER="Administrator"
PORT=443
SOCKS_PORT=1080

healthy() {
  # A real request through the proxy: CLOB root must answer HTTP 200
  # (proves the tunnel forwards to Polymarket from an allowed egress).
  [ "$(curl -s --socks5-hostname "127.0.0.1:${SOCKS_PORT}" --max-time 12 \
    -o /dev/null -w "%{http_code}" "https://clob.polymarket.com/")" = "200" ]
}

if [ "${1:-}" = "--check" ]; then
  # Check only: exit 0 healthy, 1 down. No restart.
  healthy && exit 0 || exit 1
fi

if healthy; then
  exit 0
fi

# Serialize recovery: several loops can notice a dead tunnel at once, and
# concurrent restarts would fight over the port. Latecomers wait, then
# re-check health before doing anything.
exec 9>"/tmp/ssp-tunnel-recovery.lock"
if command -v flock >/dev/null 2>&1; then
  flock -w 35 9 || true
fi
if healthy; then
  exit 0
fi

if systemctl cat ssp-tunnel.service >/dev/null 2>&1; then
  # Unit installed: it owns the port. Restart it (its ExecStartPre clears
  # any stray ssh still holding 1080) and wait for the forward to answer.
  systemctl restart ssp-tunnel.service 2>>"${TUNNEL_LOG}"
  for _ in 1 2 3 4 5 6; do
    sleep 3
    if healthy; then
      echo "$(date -u +%FT%TZ) tunnel recovered via ssp-tunnel unit" >> "${TUNNEL_LOG}"
      exit 0
    fi
  done
  echo "$(date -u +%FT%TZ) tunnel FAILED to recover via ssp-tunnel unit" >> "${TUNNEL_LOG}"
  exit 1
fi

# Fallback, unit not installed (post-VM-replacement window only): kill any
# stale tunnel for this exact forward, then start a detached one. The
# [s]sh bracket keeps pkill from matching this script's own command line.
pkill -f "[s]sh.*-D ${SOCKS_PORT}.*${USER}@${HOST}" 2>/dev/null
sleep 1
ssh -f -N -D "${SOCKS_PORT}" \
  -o BatchMode=yes -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
  -o StrictHostKeyChecking=no \
  -o UserKnownHostsFile=/home/hatch/.ssh/known_hosts_ssp \
  -i "${KEY}" -p "${PORT}" \
  -o ProxyCommand="nc -X connect -x hatch-egress-proxy:3128 %h %p" \
  "${USER}@${HOST}" >> "${TUNNEL_LOG}" 2>&1
sleep 3
if healthy; then
  echo "$(date -u +%FT%TZ) tunnel (re)started OK (detached fallback)" >> "${TUNNEL_LOG}"
  exit 0
fi
echo "$(date -u +%FT%TZ) tunnel FAILED to start" >> "${TUNNEL_LOG}"
exit 1
