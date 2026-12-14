#!/bin/bash
# Keep the SOCKS tunnel to Ryan's HK server (SSH on 443 via egress proxy) alive.
# Old PC/Tailscale version backed up as run_socks_tunnel.sh.pc-backup.
# The live trader routes its CLOB calls through 127.0.0.1:1080.
# Safe to run every few minutes (cron): no-op when healthy.
set -u
TUNNEL_LOG="/home/hatch/workspace/ssp/logs/socks_tunnel.log"
KEY="/home/hatch/.ssh/ssp_proxy"
HELPER="/home/hatch/workspace/ssp/tunnel_proxy_cmd.py"
HOST="43.161.248.2"
USER="Administrator"
PORT=443
SOCKS_PORT=1080

healthy() {
  # A real request through the proxy: the CLOB geoblock endpoint must answer
  # with blocked=false (Ryan's PC egress is in an allowed region).
  # CLOB root must answer HTTP 200 through the proxy (proves the tunnel
  # forwards to Polymarket; the egress itself is Malaysia, allowed).
  [ "$(curl -s --socks5-hostname "127.0.0.1:${SOCKS_PORT}" --max-time 12 \
    -o /dev/null -w "%{http_code}" "https://clob.polymarket.com/")" = "200" ]
}

if [ "${1:-}" = "--check" ]; then
  # Check only: exit 0 healthy, 1 down. No restart (a cron/worker-started
  # ssh is reaped within minutes, so only the main agent or the loop itself
  # restarts the tunnel; this mode just reports).
  healthy && exit 0 || exit 1
fi

if healthy; then
  exit 0
fi
# Kill any stale tunnel for this exact forward, then (re)start it.
pkill -f "ssh.*-D ${SOCKS_PORT}.*${USER}@${HOST}" 2>/dev/null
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
  echo "$(date -u +%FT%TZ) tunnel (re)started OK" >> "${TUNNEL_LOG}"
  exit 0
fi
echo "$(date -u +%FT%TZ) tunnel FAILED to start" >> "${TUNNEL_LOG}"
exit 1
