#!/usr/bin/env python3
"""Push SSP lottery/copytrade events to WeChat via OpenClaw ClawBot.

Polls the ledgers every 30s and sends new buy_filled / sell_filled /
settled / error events through the openclaw-weixin channel. State
(byte offsets) lives in ~/workspace/openclaw/wechat_notify_state.json.
"""
import json
import os
import subprocess
import time

SSP = os.path.expanduser("~/workspace/ssp")
OPENCLAW = os.path.expanduser("~/workspace/openclaw")
STATE = os.path.join(OPENCLAW, "wechat_notify_state.json")
ACCOUNT = "f2cdd539ced7-im-bot"
TARGET = "o9cq802zDU-ecKk5F_B4lINB1J9k@im.wechat"
LEDGERS = {
    "lottery": os.path.join(SSP, "lottery/ledger.jsonl"),
    "copytrade": os.path.join(SSP, "copytrade/ledger.jsonl"),
}
ACTIONS = {"buy_filled", "sell_filled", "settled", "error", "placed"}


def format_event(source: str, e: dict) -> str | None:
    action = e.get("action")
    if action not in ACTIONS:
        return None
    title = e.get("title") or ""
    outcome = e.get("outcome") or ""
    if action == "buy_filled":
        return (f"彩票单成交：{title}，{outcome}，"
                f"{e.get('price')} × {float(e.get('filled_shares') or 0):g} 股")
    if action == "sell_filled":
        return (f"彩票单卖出：{title}，{outcome}，"
                f"{e.get('price')} × {float(e.get('filled_shares') or 0):g} 股，"
                f"盈亏 ${float(e.get('est_pnl') or 0):.2f}")
    if action == "settled":
        return (f"彩票单结算：{title}，{outcome}，"
                f"赔付 ${float(e.get('payout') or 0):.2f}，"
                f"盈亏 ${float(e.get('est_pnl') or 0):.2f}")
    if action == "placed" and source == "copytrade":
        return f"跟单下单：{title}，{outcome}，{e.get('price')} × {e.get('shares')} 股"
    if action == "error":
        return f"SSP 异常（{source}）：{e.get('error')}"
    return None


def send(text: str) -> bool:
    try:
        r = subprocess.run(
            [os.path.join(OPENCLAW, "node_modules/.bin/openclaw"),
             "message", "send", "--channel", "openclaw-weixin",
             "--account", ACCOUNT, "--target", TARGET,
             "--message", text],
            capture_output=True, text=True, timeout=120, cwd=OPENCLAW)
        return "Sent via" in (r.stdout + r.stderr)
    except Exception as exc:
        print(f"send failed: {exc}", flush=True)
        return False


def check_unsold(alerted: set) -> None:
    """Alert once when a fresh fill is still unsold after ~10 minutes.

    The strategy only works if the sell leg completes quickly (tmills
    median round trip ~9 min); a fill unsold at 10 min is the first
    adverse-selection warning. Pre-2026-12-18T19:30+08:00 fills are the
    known old adverse positions and are excluded.
    """
    from datetime import datetime, timezone
    path = os.path.join(SSP, "lottery/state.json")
    try:
        state = json.load(open(path))
    except Exception:
        return
    now = datetime.now(timezone.utc)
    for pos in state.get("positions", {}).values():
        filled_at = pos.get("filled_at")
        if not filled_at or filled_at < "2026-12-18T11:30":
            continue
        key = (pos.get("slug"), filled_at)
        if key in alerted:
            continue
        try:
            age_min = (now - datetime.fromisoformat(
                filled_at.replace("Z", "+00:00"))).total_seconds() / 60
        except ValueError:
            continue
        if age_min >= 10:
            alerted.add(key)
            text = (f"彩票单买入已 {age_min:.0f} 分钟未卖出："
                    f"{pos.get('title')}，{pos.get('outcome')}，"
                    f"{pos.get('price')} × {float(pos.get('shares') or 0):g} 股，"
                    f"卖单 {pos.get('sell_price')}")
            ok = send(text)
            print(f"{'sent' if ok else 'FAILED'}: {text}", flush=True)


def main() -> None:
    alerted: set = set()
    offsets: dict[str, int] = {}
    if os.path.exists(STATE):
        offsets = json.load(open(STATE))
    else:
        # First run: skip history, only push new events.
        for name, path in LEDGERS.items():
            offsets[name] = os.path.getsize(path) if os.path.exists(path) else 0
    while True:
        for name, path in LEDGERS.items():
            if not os.path.exists(path):
                continue
            size = os.path.getsize(path)
            start = offsets.get(name, 0)
            if size < start:
                start = 0
            if size > start:
                with open(path, "rb") as f:
                    f.seek(start)
                    chunk = f.read()
                offsets[name] = size
                for line in chunk.decode("utf-8", "ignore").splitlines():
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    text = format_event(name, event)
                    if text:
                        ok = send(text)
                        print(f"{'sent' if ok else 'FAILED'}: {text}", flush=True)
                json.dump(offsets, open(STATE, "w"))
        check_unsold(alerted)
        time.sleep(30)


if __name__ == "__main__":
    main()
