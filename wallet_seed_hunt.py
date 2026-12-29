#!/usr/bin/env python3
"""Seed-fingerprint wallet hunt: find young Polymarket SPORTS wallets that
look like rotated mature strategies (Ronaldinfung / bouncyotter3565):
first position large, short history, main positions >= $500, formula-like
sizing, true profit after hidden-loss (unredeemed loser) correction.

Read-only. All traffic via HK SOCKS tunnel (curl --socks5-hostname).

Usage:
  python3 wallet_seed_hunt.py [--max-rank 3000] [--audit-limit 220]
                              [--out ~/workspace/your_files/种子钱包猎取-YYYYMMDD.md]
"""
from __future__ import annotations
import argparse, collections, datetime, json, re, subprocess, sys, time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TZ = datetime.timezone(datetime.timedelta(hours=8))
KNOWN = {
    "0x5091f69b787e121e036d865cd1c4d55ad61e215c",  # Ronaldinfung (seed)
    "0xe46c0743f750c11a6c95e9472ffdbea825232080",  # bouncyotter3565 (seed)
    "0xf60aac5de7b026ab4a06670f7f182b9f05d780f4",  # DolphinBaller
    "0x6acc53b652be5105fe12e90abe825b24bcfe6a11",  # fekefee
    "0xbe5334f738b8df35ae2885fbbd552fe2bafbc1db",  # goofyseal8299
    "0xac73d16c424724405f483f406d9075a4cbbc7f25",  # capitalalley569
    "0x508787dd6b0070a26fccc06fd58fbad492c11c10",  # goofytoad7185
    "0x4b72b21f7e9999d568d9b93f0be110257d9938d5",  # fountaim
    "0xfa3b313affbcbd34120f4a2f63bf2897e9ea59ce",  # tuesdaycoffee
    "0x45f15151ab1e522481361a59e2dba91671fe904d",
    "0x71e04ffee15e8f1b023ba211d9e8720c5d72b2f5",
    "0x8d173f2e562a49791c1c2d06ebcc7813a5257ee3",  # Amiree (shadow, found 2026-12-24)
    "0xd81bda7215453a7436d04fc24aeb9d954366ab61",  # omgbrowtf (abandoned 2026-12-24)
}

def get(url: str):
    last = None
    for _ in range(3):
        out = subprocess.run(
            ["curl", "-s", "--socks5-hostname", "127.0.0.1:1080",
             "--max-time", "30", url], capture_output=True, text=True).stdout
        try:
            return json.loads(out)
        except Exception as e:
            last = e; time.sleep(2)
    raise last

def known_wallets() -> set[str]:
    s = set(KNOWN)
    f = ROOT / "wallet_hunt_20261220.md"
    if f.exists():
        s |= {m.lower() for m in re.findall(r"0x[a-fA-F0-9]{40}", f.read_text())}
    return s

def leaderboard(period: str, max_rank: int) -> list[dict]:
    rows, cursor = [], None
    while len(rows) < max_rank:
        url = ("https://data-api.polymarket.com/v2/leaderboard"
               f"?category=SPORTS&timePeriod={period}&orderBy=PNL&limit=100")
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor)
        d = get(url)
        data = d.get("data", [])
        if not data:
            break
        rows += data
        cursor = d.get("pagination", {}).get("next_cursor")
        if not cursor:
            break
    return rows[:max_rank]

def activity(user: str) -> list[dict]:
    rows, cursor = [], None
    for _ in range(6):  # >3000 activity rows = not seed-like, stop paging
        url = f"https://data-api.polymarket.com/v2/activity?user={user}&limit=500"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor)
        d = get(url)
        data = d.get("data", [])
        rows += data
        cursor = d.get("pagination", {}).get("next_cursor")
        if not cursor or not data:
            break
    else:
        if cursor:
            rows.append({"type": "_TRUNCATED"})
    return rows

def gamma_closed(slug: str, outcome: str):
    for suffix in ("&closed=true", ""):
        d = get("https://gamma-api.polymarket.com/markets?slug="
                + urllib.parse.quote(slug) + suffix)
        if d:
            m = d[0]
            try:
                outs = json.loads(m["outcomes"]); prices = json.loads(m["outcomePrices"])
                idx = outs.index(outcome)
                return bool(m.get("closed")), float(prices[idx])
            except Exception:
                return bool(m.get("closed")), None
    return None, None

def audit(user: str, gamma_verify: bool = False) -> dict | None:
    rows = activity(user)
    if any(r.get("type") == "_TRUNCATED" for r in rows):
        return {"early_reject": "活动量过大(>3000行,非种子型)"}
    trades = [r for r in rows if r.get("type") == "TRADE"]
    if not trades:
        return None
    pos: dict = {}
    for r in rows:
        k = (r["slug"], r["outcome"])
        p = pos.setdefault(k, {"slug": r["slug"], "title": r["title"],
                               "outcome": r["outcome"], "cost": 0.0, "size": 0.0,
                               "sell": 0.0, "sellsize": 0.0, "redeem": 0.0,
                               "first": r["timestamp"]})
        p["first"] = min(p["first"], r["timestamp"])
        if r["type"] == "REDEEM":
            p["redeem"] += r["usdc_size"]
        elif r.get("side") == "BUY":
            p["cost"] += r["usdc_size"]; p["size"] += r["size"]
        else:
            p["sell"] += r["usdc_size"]; p["sellsize"] += r["size"]
    plist = [p for p in pos.values() if p["cost"] > 0]
    for p in plist:
        p["pnl"] = p["sell"] + p["redeem"] - p["cost"]
        p["avg"] = p["cost"] / p["size"] if p["size"] else 0
    plist.sort(key=lambda x: x["first"])
    # Cheap pre-reject before expensive Gamma checks: age / first bet /
    # position count. Unredeemed positions count as losses in p["pnl"]
    # already (hidden-loss correction); Gamma only distinguishes still-open
    # positions (excluded) and unredeemed winners (payout added back).
    now0 = time.time()
    if (now0 - min(r["timestamp"] for r in trades)) / 86400 > 45:
        return {"early_reject": "年龄>45天"}
    if plist[0]["cost"] < 300:
        return {"early_reject": "首仓<$300"}
    if len(plist) < 15:
        return {"early_reject": "已结算<15笔"}
    settled, open_value_cost = [], 0.0
    for p in plist:
        if gamma_verify and p["size"] - p["sellsize"] > 0.01 and p["redeem"] == 0:
            closed, sp = gamma_closed(p["slug"], p["outcome"])
            if closed is False:
                open_value_cost += p["cost"] - p["sell"]
                continue
            if closed and sp is not None and sp > 0.01:
                p["pnl"] += sp * (p["size"] - p["sellsize"])
        settled.append(p)
    now = time.time()
    age_days = (now - min(r["timestamp"] for r in trades)) / 86400
    last_days = (now - max(r["timestamp"] for r in trades)) / 86400
    cost = sum(p["cost"] for p in settled)
    pnl = sum(p["pnl"] for p in settled)
    wins = sum(p["pnl"] > 0.01 for p in settled)
    losses = sum(p["pnl"] < -0.01 for p in settled)
    by_day = collections.defaultdict(float)
    for p in settled:
        by_day[datetime.datetime.fromtimestamp(p["first"], TZ).strftime("%Y-%m-%d")] += p["pnl"]
    neg_days = sum(v < 0 for v in by_day.values())
    main = [p for p in settled if p["cost"] >= 500]
    extreme = [p for p in settled if p["avg"] > 0.9]
    # category guess from slugs/titles
    cats = collections.Counter()
    for p in settled:
        s = (p["slug"] + " " + p["title"]).lower()
        for name, keys in [("NBA", ["nba-"]), ("足球", ["fc ", "vs. ", "o/u"]),
                           ("电竞", ["counter-strike", "dota", "league of legends", "valorant"]),
                           ("网球", ["atp", "wta", "tennis"]), ("NFL", ["nfl-"]),
                           ("NHL", ["nhl-"]), ("MLB", ["mlb-"]), ("UFC", ["ufc"])]:
            if any(k in s for k in keys):
                cats[name] += 1; break
        else:
            cats["其他"] += 1
    return {
        "age_days": age_days, "last_days": last_days,
        "first_cost": plist[0]["cost"], "settled": len(settled),
        "wins": wins, "losses": losses, "pnl": pnl, "cost": cost,
        "roi": pnl / cost if cost else 0,
        "neg_day_ratio": neg_days / len(by_day) if by_day else 1,
        "days": len(by_day), "neg_days": neg_days,
        "main_ratio": len(main) / len(settled) if settled else 0,
        "main_pnl": sum(p["pnl"] for p in main),
        "max_win_share": (max((p["pnl"] for p in settled), default=0) / pnl) if pnl > 0 else 1,
        "max_loss_cost_ratio": (abs(min((p["pnl"] for p in settled), default=0)) / cost) if cost else 1,
        "extreme_ratio": len(extreme) / len(settled) if settled else 0,
        "open_cost": open_value_cost,
        "cats": "/".join(f"{k}{v}" for k, v in cats.most_common(3)),
    }

def reject_reason(a: dict) -> str | None:
    if a["age_days"] > 45: return "年龄>45天"
    if a["first_cost"] < 300: return "首仓<$300"
    if a["settled"] < 15: return "已结算<15笔"
    if a["pnl"] <= 0: return "藏亏修正后不盈利"
    if a["roi"] < 0.08: return "ROI<8%"
    if a["neg_day_ratio"] > 0.35: return "负日占比>35%"
    if a["max_loss_cost_ratio"] > 0.08: return "单笔最大亏损占比过高"
    if a["extreme_ratio"] > 0.15: return "极端价>0.9收割特征"
    if a["max_win_share"] >= 0.5: return "单事件集中(最大单笔≥50%利润)"
    if a["last_days"] > 7: return "停更>7天"
    return None

def similarity(a: dict) -> float:
    """Seed fingerprint score: young, big first bet, main-tier profit, ROI."""
    s = 0.0
    s += max(0, 45 - a["age_days"]) / 45 * 25
    s += min(a["first_cost"], 1500) / 1500 * 20
    s += a["main_ratio"] * 20
    s += min(a["roi"], 0.6) / 0.6 * 20
    s += (1 - a["neg_day_ratio"]) * 15
    return round(s, 1)

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-rank", type=int, default=3000)
    ap.add_argument("--audit-limit", type=int, default=220)
    ap.add_argument("--audit-offset", type=int, default=0)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    today = datetime.datetime.now(TZ).strftime("%Y%m%d")
    out = Path(args.out or f"~/workspace/your_files/种子钱包猎取-{today}.md").expanduser()

    pool: dict[str, dict] = {}
    for period in ("WEEK", "MONTH"):
        rows = leaderboard(period, args.max_rank)
        print(f"{period} leaderboard rows: {len(rows)}", flush=True)
        for r in rows:
            pool[r["user_id"].lower()] = r
    known = known_wallets()
    cand = [r for uid, r in pool.items()
            if uid not in known and 2000 <= r["pnl"] <= 80000
            and 20000 <= r["volume"] < 2_000_000
            and 0.03 <= r["pnl"] / r["volume"] <= 0.6]
    # prefilter by pnl/volume (seed-like ROI), audit the most promising first
    cand.sort(key=lambda r: -(r["pnl"] / max(r["volume"], 1)))
    print(f"pool {len(pool)}, pnl/vol filtered {len(cand)}, auditing {min(len(cand)-args.audit_offset, args.audit_limit)} from offset {args.audit_offset}", flush=True)

    passed, rejects = [], collections.Counter()
    from concurrent.futures import ThreadPoolExecutor
    def _audit(r):
        try:
            return r, audit(r["user_id"]), None
        except Exception as e:
            return r, None, e
    with ThreadPoolExecutor(max_workers=10) as ex:
        results = list(ex.map(_audit, cand[args.audit_offset:args.audit_offset+args.audit_limit]))
    for i, (r, a, err) in enumerate(results):
        if err is not None:
            rejects[f"审计失败:{type(err).__name__}"] += 1; continue
        if a is None:
            rejects["无成交记录"] += 1; continue
        if "early_reject" in a:
            rejects[a["early_reject"]] += 1; continue
        reason = reject_reason(a)
        if reason:
            rejects[reason] += 1
        else:
            a.update(name=r.get("user_name") or r["user_id"][:10],
                     addr=r["user_id"], score=similarity(a))
            passed.append(a)
    verified = []
    for a in passed:
        try:
            v = audit(a["addr"], gamma_verify=True)
        except Exception:
            v = None
        if v and "early_reject" not in v and reject_reason(v) is None:
            v.update(name=a["name"], addr=a["addr"], score=similarity(v))
            verified.append(v)
        else:
            rejects["Gamma复核后淘汰"] += 1
    passed = verified
    passed.sort(key=lambda x: -x["score"])

    lines = [f"# 种子钱包猎取 {today}（Ronaldinfung/bouncyotter 指纹）", "",
             f"SPORTS WEEK+MONTH 榜各深翻 {args.max_rank} 名，合并池 {len(pool)}，"
             f"pnl $1k–80k 且 volume<$2M 且非已知钱包 {len(cand)} 个，"
             f"按 pnl/volume 预筛审计第 {args.audit_offset+1}–{args.audit_offset+min(len(cand)-args.audit_offset, args.audit_limit)} 个，合格 {len(passed)} 个。", "",
             "| 排名 | 名字 | 地址 | 年龄(天) | 首仓$ | 已结算 | 胜率 | 净盈亏$ | ROI | 负日 | 主仓占比 | 品类 | 相似度 | 判断 |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, a in enumerate(passed, 1):
        wr = a["wins"] / a["settled"] * 100 if a["settled"] else 0
        judge = ("主仓利润占优、指纹接近种子" if a["main_pnl"] > 0.7 * a["pnl"]
                 else "利润不全在主仓，跟单需谨慎")
        if a["open_cost"] > a["pnl"]:
            judge += "；未结库存大于利润"
        lines.append(
            f"| {i} | {a['name']} | {a['addr']} | {a['age_days']:.0f} | {a['first_cost']:.0f} "
            f"| {a['wins']}W-{a['losses']}L | {wr:.0f}% | {a['pnl']:+.0f} | {a['roi']*100:.1f}% "
            f"| {a['neg_days']}/{a['days']} | {a['main_ratio']*100:.0f}% | {a['cats']} "
            f"| {a['score']} | {judge} |")
    lines += ["", "## 淘汰统计", ""]
    for k, v in rejects.most_common():
        lines.append(f"- {k}: {v}")
    lines += ["", "口径：全史 activity 合并 slug+outcome，未赎回仓 Gamma closed=true 核对结算（藏亏修正）；"
              "硬过滤 年龄≤45天/首仓≥$300/已结算≥15/净盈亏>0/ROI≥8%/负日≤35%/"
              "单笔最大亏损≤总成本8%/极端价占比≤15%/最大单笔利润<50%/停更≤7天。只读审计，未下单。"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n")
    print(f"passed {len(passed)} -> {out}")
    for a in passed[:5]:
        print(a["name"], a["addr"], f"age{a['age_days']:.0f}d first${a['first_cost']:.0f}",
              f"{a['wins']}W-{a['losses']}L pnl${a['pnl']:+.0f} ROI{a['roi']*100:.1f}% score{a['score']}")
    print("rejects", dict(rejects))
    return 0

if __name__ == "__main__":
    sys.exit(main())
