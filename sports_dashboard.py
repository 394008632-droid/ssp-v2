#!/usr/bin/env python3
"""足球 / NBA / 电竞漏斗看板生成器（只读）。

读三条线的真实状态，生成一个一眼能看清的 HTML：
  每条线扫了多少场 -> 多少到分析窗/已分析 -> 多少符合下单 -> 不符合的原因逐场列明。
数据源：ssp loop 日志 + Polymarket discovery（只读）+ signals/predictions/live_orders
        + esports outputs/predictions_*.json 与 run 日志。
不下单、不改任何交易状态。
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["NO_PROXY"] = "localhost,127.0.0.1"
os.environ["no_proxy"] = "localhost,127.0.0.1"

CST = timezone(timedelta(hours=8))
UTC = timezone.utc
ROOT = Path.home() / "workspace"
SSP = ROOT / "ssp"
ESPORTS = ROOT / "esports"
ANALYSE_WITHIN_H = 6.0
SOCCER_TAGS = (
    "epl", "ucl", "uel", "bundesliga", "ligue-1", "ligue-2", "mls",
    "primeira-liga", "efl-championship", "serie-a", "copa-del-rey",
    "brazil-serie-a", "afc-champions-league-elite", "soccer-el1",
    "colombia-primera-a",
)
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def cst(dt: datetime) -> str:
    return dt.astimezone(CST).strftime("%m-%d %H:%M")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(errors="ignore").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def service_active(name: str) -> bool:
    try:
        out = subprocess.run(
            ["systemctl", "is-active", name], capture_output=True, text=True, timeout=10
        )
        return out.stdout.strip() == "active"
    except Exception:
        return False


def latest_cycle(log_path: Path) -> dict | None:
    """最近一轮 cycle 的时间(UTC HH:MM:SS)/窗口内场数/到期分析数。"""
    if not log_path.exists():
        return None
    found = None
    for raw in log_path.read_text(errors="ignore").splitlines():
        line = ANSI.sub("", raw)
        m = re.search(
            r"(\d{2}:\d{2}:\d{2}).*cycle (\d+): (\d+) match\(es\) in window, (\d+) due",
            line,
        )
        if m:
            found = {
                "time_utc": m.group(1),
                "cycle": int(m.group(2)),
                "in_window": int(m.group(3)),
                "due": int(m.group(4)),
            }
    return found


def discovery(sport: str, tags: tuple[str, ...]) -> list[dict]:
    sys.path.insert(0, str(SSP / "src"))
    from soccer_signal_pipeline.discover import find_upcoming

    matches = find_upcoming(
        window_hours=24, include_started=True, tags=tags, sport=sport
    )
    return [
        {
            "league": m.league,
            "label": m.label,
            "slug": m.slug,
            "kickoff": m.kickoff,
            "hours": m.hours_to_kickoff,
        }
        for m in matches
    ]


def league_sport_section(
    *, title: str, sport: str, tags: tuple[str, ...], signals_dir: Path,
    log_path: Path, service: str,
) -> dict:
    preds = {r.get("slug"): r for r in read_jsonl(signals_dir / "predictions.jsonl")}
    orders = read_jsonl(signals_dir / "live_orders.jsonl")
    order_slugs = {r.get("slug") for r in orders}
    try:
        matches = discovery(sport, tags)
        disc_err = None
    except Exception as exc:  # discovery 挂了也要出看板，并明说
        matches, disc_err = [], f"{type(exc).__name__}: {exc}"

    rows, reasons = [], Counter()
    n_due_window = n_analysed = n_ordered = 0
    for m in matches:
        h = m["hours"]
        pred = preds.get(m["slug"])
        if m["slug"] in order_slugs:
            n_ordered += 1
            status, reason = "已下单", "已符合并下单"
            n_due_window += 1
            n_analysed += 1
        elif h > ANALYSE_WITHIN_H:
            enter = m["kickoff"] - timedelta(hours=ANALYSE_WITHIN_H)
            status = "未到分析窗"
            reason = f"开赛前6h才分析，{cst(enter)} 进入分析窗（还差 {h - ANALYSE_WITHIN_H:.1f}h）"
            reasons["未到分析窗（>6h）"] += 1
        elif h <= 0:
            status, reason = "已开赛", "赛前分析已过，不追"
            reasons["已开赛"] += 1
        elif pred:
            n_due_window += 1
            n_analysed += 1
            status = "已分析未下单"
            reason = (
                f"side={pred.get('side')} edge={pred.get('edge')} "
                f"入场价={pred.get('entry_price')}，未达下单条件或已处理"
            )
            reasons["已分析未达下单条件"] += 1
        else:
            n_due_window += 1
            status, reason = "待分析", "已进分析窗，等下一轮（每30分钟一轮）"
            reasons["待下一轮分析"] += 1
        rows.append({**m, "status": status, "reason": reason})

    return {
        "title": title,
        "service": service,
        "active": service_active(service),
        "cycle": latest_cycle(log_path),
        "disc_err": disc_err,
        "total": len(matches),
        "due_window": n_due_window,
        "analysed": n_analysed,
        "ordered": n_ordered,
        "reasons": dict(reasons),
        "rows": rows,
        "recent_orders": orders[-3:][::-1],
    }


def esports_section() -> dict:
    files = sorted((ESPORTS / "outputs").glob("predictions_*.json"))
    rows_raw = json.loads(files[-1].read_text()) if files else []
    run_time = None
    if files:
        m = re.search(r"predictions_(\d{8})_(\d{6})", files[-1].name)
        if m:
            run_time = datetime.strptime(
                m.group(1) + m.group(2), "%Y%m%d%H%M%S"
            ).replace(tzinfo=UTC)
    # 最新 run 日志里的扫描漏斗
    scan = {}
    logs = sorted((ESPORTS / "logs").glob("run_*.log"))
    if logs:
        text = logs[-1].read_text(errors="ignore")
        api = sum(int(x) for x in re.findall(r"API 返回 (\d+) 個事件", text))
        liq = re.search(r"流動性過濾後: (\d+)/(\d+) 場", text)
        tot = re.search(r"總場次: (\d+) \| 價值單: (\d+)", text)
        scan = {
            "api_events": api or None,
            "after_liquidity": int(liq.group(1)) if liq else None,
            "analysed": int(tot.group(1)) if tot else len(rows_raw),
            "value": int(tot.group(2)) if tot else None,
            "running": "完成 |" not in text,
            "log": logs[-1].name,
        }
    rows, reasons = [], Counter()
    n_value = 0
    for r in rows_raw:
        m = r.get("match", {})
        price = r.get("market_price_a")
        edge = r.get("edge_a")
        rec = r.get("recommendation", "?")
        locked = (
            price is not None and (price >= 0.98 or price <= 0.02)
        ) or "已鎖死" in (r.get("reasoning") or "")
        if r.get("edge_threshold_met"):
            n_value += 1
            status, reason = "符合", f"edge {edge:+.3f} 达阈值 0.06" if edge is not None else "达阈值"
        elif locked:
            status = "不符合"
            reason = f"市价 {price:.3f} 已锁死（≈0/1），不列价值单"
            reasons["市价锁死（≈0/1）"] += 1
        elif edge is not None and abs(edge) < 0.06:
            status = "不符合"
            reason = f"edge {edge:+.3f}，未达 0.06 阈值"
            reasons["edge 未达 0.06"] += 1
        else:
            status, reason = "不符合", f"{rec}，未达价值单条件"
            reasons["其他未达条件"] += 1
        if m.get("data_quality") in ("nodata", "partial"):
            reason += f"；数据 {m['data_quality']}"
        rows.append(
            {
                "label": f"{m.get('game','')} {m.get('team_a','')} vs {m.get('team_b','')}",
                "kickoff": parse_iso(m.get("start_time")),
                "price": price,
                "edge": edge,
                "rec": rec,
                "status": status,
                "reason": reason,
            }
        )
    orders = read_jsonl(ESPORTS / "signals_live" / "live_orders.jsonl")
    return {
        "title": "电竞",
        "run_time": run_time,
        "scan": scan,
        "total": len(rows_raw),
        "value": n_value,
        "reasons": dict(reasons),
        "rows": rows,
        "recent_orders": orders[-3:][::-1],
    }


def esc(x) -> str:
    return html.escape(str(x if x is not None else "—"))


def pill(status: str) -> str:
    cls = {
        "已下单": "ok", "符合": "ok", "待分析": "warn",
        "未到分析窗": "dim", "已开赛": "dim",
    }.get(status, "bad" if status in ("不符合", "已分析未下单") else "dim")
    return f'<span class="pill {cls}">{esc(status)}</span>'


def funnel_html(stages: list[tuple[str, int | None]]) -> str:
    top = max([v for _, v in stages if v] or [1])
    out = []
    for name, val in stages:
        w = 0 if not val else max(4, round(100 * val / top))
        out.append(
            f'<div class="frow"><span class="fname">{esc(name)}</span>'
            f'<span class="fbar"><i style="width:{w}%"></i></span>'
            f'<b>{esc(val)}</b></div>'
        )
    return "".join(out)


def reasons_html(reasons: dict) -> str:
    if not reasons:
        return '<p class="muted">无不符合项。</p>'
    items = "".join(
        f"<li>{esc(k)}：<b>{v}</b> 场</li>" for k, v in reasons.items()
    )
    return f'<ul class="reasons">{items}</ul>'


def orders_html(orders: list[dict]) -> str:
    if not orders:
        return '<p class="muted">暂无下单记录。</p>'
    rows = []
    for o in orders:
        t = parse_iso(o.get("made_at"))
        rows.append(
            f"<li>{esc(cst(t) if t else '')} {esc(o.get('match'))} "
            f"{esc(o.get('side'))} @{esc(o.get('limit_price'))} "
            f"{esc(o.get('shares'))}股 edge={esc(o.get('edge'))} "
            f"状态={esc(o.get('order_status') or '—')}</li>"
        )
    return '<ul class="orders">' + "".join(rows) + "</ul>"


def render(soccer: dict, nba: dict, esp: dict, now: datetime) -> str:
    def league_card(s: dict) -> str:
        cyc = s["cycle"] or {}
        dot = "🟢 运行中" if s["active"] else "🔴 未运行"
        rows = "".join(
            f"<tr><td>{esc(cst(r['kickoff']))}<br><small>{esc(r['league'])}</small></td>"
            f"<td>{esc(r['label'])}</td><td>{pill(r['status'])}</td>"
            f"<td>{esc(r['reason'])}</td></tr>"
            for r in s["rows"]
        ) or '<tr><td colspan="4">窗口内无比赛（或 discovery 失败，见下）</td></tr>'
        err = f'<p class="err">discovery 异常：{esc(s["disc_err"])}</p>' if s["disc_err"] else ""
        return f"""
<section class="card">
 <h2>{esc(s['title'])} <small>{dot} · {esc(s['service'])}</small></h2>
 <p class="muted">最近一轮 {esc(cyc.get('time_utc','—'))} UTC（每30分钟一轮）：窗口内 {esc(cyc.get('in_window','—'))} 场，到期分析 {esc(cyc.get('due','—'))} 场。分析窗 = 开赛前6h；下单门槛 edge≥0.02、价 0.35–0.65。</p>
 {funnel_html([("24h窗口内", s["total"]), ("到分析窗", s["due_window"]), ("已分析", s["analysed"]), ("符合下单", s["ordered"])])}
 <h3>不符合原因汇总</h3>{reasons_html(s["reasons"])}{err}
 <table><tr><th>开赛(CST)</th><th>比赛</th><th>状态</th><th>原因</th></tr>{rows}</table>
 <h3>最近下单</h3>{orders_html(s["recent_orders"])}
</section>"""

    scan = esp["scan"]
    esp_rows = "".join(
        f"<tr><td>{esc(cst(r['kickoff']) if r['kickoff'] else '—')}</td>"
        f"<td>{esc(r['label'])}<br><small>市价 {esc(r['price'])} edge {esc(r['edge'])} {esc(r['rec'])}</small></td>"
        f"<td>{pill(r['status'])}</td><td>{esc(r['reason'])}</td></tr>"
        for r in esp["rows"]
    )
    esp_card = f"""
<section class="card">
 <h2>电竞 <small>{'🟡 本轮运行中' if scan.get('running') else '🟢 每3小时一轮'} · 最近一轮 {esc(cst(esp['run_time']) if esp['run_time'] else '—')} CST</small></h2>
 <p class="muted">价值单门槛 edge≥0.06；市价≈0/1 视为锁死直接过滤。</p>
 {funnel_html([("API事件", scan.get("api_events")), ("流动性过滤后", scan.get("after_liquidity")), ("已分析", esp["total"]), ("符合价值单", esp["value"])])}
 <h3>不符合原因汇总</h3>{reasons_html(esp["reasons"])}
 <table><tr><th>开赛(CST)</th><th>比赛</th><th>状态</th><th>原因</th></tr>{esp_rows}</table>
 <h3>最近下单</h3>{orders_html(esp["recent_orders"])}
</section>"""

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>足球·NBA·电竞看板</title>
<style>
body{{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#0f1420;color:#e8ecf4;margin:0;padding:16px}}
h1{{font-size:22px;margin:4px 0}} h2{{font-size:19px;margin:0 0 6px}} h2 small{{font-size:13px;color:#9fb0c9;font-weight:400}}
h3{{font-size:15px;margin:16px 0 6px;color:#c7d3e8}}
.card{{background:#171f30;border:1px solid #26334d;border-radius:14px;padding:16px;margin:14px 0}}
.muted{{color:#9fb0c9;font-size:13px;line-height:1.5}} .err{{color:#ff9a9a}}
.frow{{display:flex;align-items:center;gap:10px;margin:6px 0}}
.fname{{width:110px;font-size:14px}} .fbar{{flex:1;background:#232f47;border-radius:6px;height:16px;overflow:hidden}}
.fbar i{{display:block;height:100%;background:#3fa7ff}} .frow b{{width:36px;text-align:right;font-size:17px}}
table{{width:100%;border-collapse:collapse;font-size:14px;margin-top:10px}}
th,td{{border-bottom:1px solid #26334d;padding:8px 6px;text-align:left;vertical-align:top}}
th{{color:#9fb0c9;font-weight:600}} small{{color:#9fb0c9}}
.pill{{border-radius:999px;padding:2px 9px;font-size:12px;white-space:nowrap}}
.ok{{background:#123d27;color:#5eeaa0}} .warn{{background:#453a12;color:#ffd75e}}
.bad{{background:#45202a;color:#ff9ab0}} .dim{{background:#26334d;color:#b9c7dd}}
ul{{margin:6px 0;padding-left:20px;line-height:1.7;font-size:14px}}
.summary{{display:flex;gap:10px;flex-wrap:wrap;margin-top:10px}}
.sum{{flex:1;min-width:100px;background:#171f30;border:1px solid #26334d;border-radius:14px;padding:12px;text-align:center}}
.sum b{{font-size:26px;display:block}} .sum span{{color:#9fb0c9;font-size:13px}}
</style></head><body>
<h1>足球 · NBA · 电竞看板</h1>
<p class="muted">生成于 {cst(now)} CST。数字来自三条线的真实日志与赛程扫描，只读，不下单。</p>
<div class="summary">
 <div class="sum"><b>{soccer['total']} → {soccer['ordered']}</b><span>足球 窗口内→下单</span></div>
 <div class="sum"><b>{nba['total']} → {nba['ordered']}</b><span>NBA 窗口内→下单</span></div>
 <div class="sum"><b>{esp['total']} → {esp['value']}</b><span>电竞 已分析→价值单</span></div>
</div>
{league_card(soccer)}
{league_card(nba)}
{esp_card}
<p class="muted">口径：足球/NBA 窗口=未来24h有盘口的比赛，分析窗=开赛前6h，每30分钟扫一轮；电竞每3小时一轮，edge≥0.06 才算价值单。</p>
</body></html>"""


def main() -> int:
    now = datetime.now(tz=UTC)
    soccer = league_sport_section(
        title="足球", sport="soccer", tags=SOCCER_TAGS,
        signals_dir=SSP / "signals", log_path=SSP / "logs" / "loop.log",
        service="ssp-soccer",
    )
    nba = league_sport_section(
        title="NBA", sport="nba", tags=("nba",),
        signals_dir=SSP / "signals_nba", log_path=SSP / "logs" / "loop_nba.log",
        service="ssp-nba",
    )
    esp = esports_section()
    page = render(soccer, nba, esp, now)
    out1 = SSP / "dashboard.html"
    out1.write_text(page)
    out_dir = ROOT / "your_files" / "sports-dashboard"
    out_dir.mkdir(parents=True, exist_ok=True)
    out2 = out_dir / "足球NBA电竞看板.html"
    out2.write_text(page)
    summary = {
        "generated_at_cst": cst(now),
        "soccer": {k: soccer[k] for k in ("active", "cycle", "total", "due_window", "analysed", "ordered", "reasons")},
        "nba": {k: nba[k] for k in ("active", "cycle", "total", "due_window", "analysed", "ordered", "reasons")},
        "esports": {"scan": esp["scan"], "total": esp["total"], "value": esp["value"], "reasons": esp["reasons"]},
        "html": [str(out1), str(out2)],
    }
    (SSP / "dashboard.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))

    def jsonable(obj):
        if isinstance(obj, datetime):
            return obj.astimezone(CST).isoformat()
        if isinstance(obj, dict):
            return {k: jsonable(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [jsonable(v) for v in obj]
        return obj

    detail = {
        "generated_at_cst": now.astimezone(CST).isoformat(),
        "soccer": jsonable(soccer),
        "nba": jsonable(nba),
        "esports": jsonable(esp),
    }
    (SSP / "dashboard_detail.json").write_text(
        json.dumps(detail, ensure_ascii=False, indent=2)
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
