#!/bin/bash
# 电竞模拟轮次: 预测 + 结算 (v3, 真实数据)
# Key 由 ~/workspace/ssp/.env 提供 (与 SSP 共用 OpenRouter key, 不写死在脚本里)
set -e
cd /home/hatch/workspace/esports
set -a
source /home/hatch/workspace/ssp/.env 2>/dev/null || true
source /home/hatch/workspace/esports/.env 2>/dev/null || true
set +a
export NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1
# fresh VM egress proxy 403s; route via HK SOCKS tunnel like the loops
export http_proxy=socks5h://127.0.0.1:1080 https_proxy=socks5h://127.0.0.1:1080 HTTP_PROXY=socks5h://127.0.0.1:1080 HTTPS_PROXY=socks5h://127.0.0.1:1080 ALL_PROXY=socks5h://127.0.0.1:1080 all_proxy=socks5h://127.0.0.1:1080
VENV=/home/hatch/workspace/ssp/.venv/bin/python
echo "=== esports round $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="
$VENV polymarket_esports_predictor_v2.py --mode sim --limit 3
$VENV settle_esports.py
# Live auto-buy STOPPED by user 2026-12-20 17:41 CST. Sim + settle only.
# $VENV buy_esports_auto.py
echo "=== round done ==="
