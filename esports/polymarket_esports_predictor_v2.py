#!/usr/bin/env python3
"""
Polymarket 電競預測判斷模型 v3 (真實數據版)
================================================
v3 改動 (2026-12-10):
- 刪除全部隨機/mock/假數據: enrich_form mock、_mock_prediction、_fake_matches
  全部移除。拿不到真數據就標 nodata, AI 不得編造, 預測寧可跳過也不造假。
- 真實戰績數據 (見 real_data.py):
  - Dota2: OpenDota 公開 API (免 key)
  - LoL: Leaguepedia Cargo API (免 key, 系列賽級別)
  - Valorant: VLR.gg 頁面抓取 (免 key)
  - CS2: 暫無免費源 (HLTV/Liquipedia 均被 Cloudflare 攔截),
    返回 nodata, confidence 上限 0.60; 需 PandaScore/Liquipedia API Key 才能接。
- AI 呼叫失敗不再回退 mock: 重試 3 次後直接跳過該場, 不記錄假預測。
- sim 模式也必須有 OPENROUTER_API_KEY (環境變數, 不寫死在檔案裡)。
- 單圖勝率 -> 系列賽勝率數學轉換、機率校準與 soft-clip 保留。
- 完整結構化日誌 (JSONL) + 文字日誌, CSV + JSON 輸出保留。

使用方式 (key 由環境變數提供, 如 source ~/workspace/ssp/.env):
  python polymarket_esports_predictor_v2.py --mode sim --limit 6
  python polymarket_esports_predictor_v2.py --mode live --games cs2,lol --edge 0.07
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

try:
    from openai import OpenAI
    HAS_OPENAI = True
except ImportError:
    HAS_OPENAI = False

from real_data import get_match_context


# ============================== 配置 ==============================
class Config:
    OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")

    MODEL: str = "deepseek/deepseek-v4.1-flash-1017"

    GAMMA_BASE: str = "https://gamma-api.polymarket.com"

    SERIES_IDS: Dict[str, str] = {
        "cs2": "10310",
        "dota2": "10309",
        "lol": "10311",
        "valorant": "10369",
    }

    EDGE_THRESHOLD: float = 0.06
    MIN_CONFIDENCE: float = 0.55
    MIN_VOLUME_24H: float = 3000.0
    PROB_CLIP: Tuple[float, float] = (0.08, 0.92)   # soft clip 範圍
    NODATA_CONF_CAP: float = 0.60                   # 無真數據時 confidence 上限
    DECIDED_PRICE_HI: float = 0.98  # 市價 ≥0.98 或 ≤0.02 視為已鎖死 (比賽已開打且勝負幾乎確定), 不出價值單 (Ryan 2026-12-10 批准)
    DECIDED_PRICE_LO: float = 0.02

    USE_MATH_SERIES: bool = True
    TEMPERATURE: float = 0.12
    MAX_TOKENS: int = 1600
    REQUEST_TIMEOUT: int = 25
    MAX_RETRIES: int = 3
    SLEEP_BETWEEN_CALLS: float = 1.1

    LOG_DIR: Path = Path("logs")
    OUTPUT_DIR: Path = Path("outputs")


cfg = Config()


# ============================== 日誌 ==============================
def setup_logging(run_id: str) -> logging.Logger:
    cfg.LOG_DIR.mkdir(parents=True, exist_ok=True)
    cfg.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("esports_v3")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    fmt_console = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S")
    fmt_file = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s")

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt_console)
    logger.addHandler(ch)

    fh = logging.FileHandler(cfg.LOG_DIR / f"run_{run_id}.log", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt_file)
    logger.addHandler(fh)

    logger.jsonl_path = cfg.LOG_DIR / f"run_{run_id}.jsonl"  # type: ignore
    logger.run_id = run_id  # type: ignore

    logger.info(f"=== Polymarket Esports Predictor v3 | run_id={run_id} ===")
    return logger


def log_event(logger: logging.Logger, event: str, data: Dict[str, Any]) -> None:
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "run_id": getattr(logger, "run_id", ""),
        "event": event,
        **data,
    }
    with open(logger.jsonl_path, "a", encoding="utf-8") as f:  # type: ignore
        f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


# ============================== 數學工具 ==============================
def series_win_prob(map_p: float, best_of: int = 3) -> float:
    """假設每圖獨立同分布, 計算系列賽勝率。BO1 直接返回 map_p。"""
    map_p = max(0.01, min(0.99, map_p))
    if best_of == 1:
        return map_p

    need = best_of // 2 + 1
    from functools import lru_cache

    @lru_cache(None)
    def prob(a: int, b: int) -> float:
        if a >= need:
            return 1.0
        if b >= need:
            return 0.0
        return map_p * prob(a + 1, b) + (1 - map_p) * prob(a, b + 1)

    return prob(0, 0)


def soft_clip(p: float, lo: float = 0.08, hi: float = 0.92) -> float:
    return max(lo, min(hi, p))


def parse_best_of(text: str) -> int:
    t = (text or "").lower()
    if "bo5" in t or "best of 5" in t or "best-of-5" in t:
        return 5
    if "bo1" in t or "best of 1" in t:
        return 1
    return 3  # 預設 BO3


# ============================== 數據結構 ==============================
@dataclass
class MatchInfo:
    event_id: str
    market_id: str
    question: str
    game: str
    team_a: str
    team_b: str
    format: int = 3
    tournament: str = ""
    stage: str = ""
    market_price_a: float = 0.5
    volume_24h: float = 0.0
    liquidity: float = 0.0
    start_time: str = ""
    slug: str = ""
    form_a: str = ""
    form_b: str = ""
    extra_info: str = ""
    data_quality: str = "nodata"   # real / partial / nodata
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PredictionResult:
    match: MatchInfo
    map_win_prob_a: float
    series_win_prob_a: float
    series_win_prob_math: float
    confidence: float
    market_price_a: float
    edge_a: float
    recommendation: str
    edge_threshold_met: bool
    key_factors: List[str]
    risks: List[str]
    reasoning: str
    model: str
    raw_ai_response: str
    prompt_used: str
    latency_sec: float
    data_quality: str = "nodata"
    tokens_prompt: int = 0
    tokens_completion: int = 0
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


# ============================== Polymarket 抓取 ==============================
def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except Exception:
        return default


def _extract_teams(ev: Dict, market: Dict) -> Tuple[str, str]:
    teams = ev.get("teams") or []
    if len(teams) >= 2:
        return str(teams[0].get("name", "TeamA")), str(teams[1].get("name", "TeamB"))

    q = (market.get("question") or ev.get("title") or "").strip()
    for sep in [" vs ", " VS ", " v ", " Vs "]:
        if sep in q:
            left, right = q.split(sep, 1)
            team_a = left.split(":")[-1].strip()
            team_b = right.split("(")[0].split("-")[0].strip()
            return team_a or "TeamA", team_b or "TeamB"
    return "TeamA", "TeamB"


def _is_moneyline_market(m: Dict) -> bool:
    q = (m.get("question") or "").lower()
    bad_keywords = [
        "map 1", "map 2", "map 3", "map 4", "map 5",
        "handicap", "total maps", "total rounds", "over ", "under ",
        "round handicap", "kills", "mvp", "first blood", "pistol"
    ]
    if any(k in q for k in bad_keywords):
        return False
    return True


def fetch_esports_events(
    games: Optional[List[str]] = None,
    limit_per_game: int = 12,
    logger: Optional[logging.Logger] = None,
) -> List[MatchInfo]:
    games = games or list(cfg.SERIES_IDS.keys())
    matches: List[MatchInfo] = []

    for game in games:
        series_id = cfg.SERIES_IDS.get(game.lower())
        if not series_id:
            if logger:
                logger.warning(f"跳過未知遊戲: {game}")
            continue

        url = (
            f"{cfg.GAMMA_BASE}/events"
            f"?series_id={series_id}"
            f"&active=true&closed=false"
            f"&limit={limit_per_game * 2}"
            f"&order=volume24hr&ascending=false"
        )

        try:
            resp = requests.get(url, timeout=cfg.REQUEST_TIMEOUT)
            resp.raise_for_status()
            payload = resp.json()
            events = payload if isinstance(payload, list) else payload.get("events", payload.get("data", []))

            if logger:
                logger.info(f"[{game.upper()}] API 返回 {len(events)} 個事件")

            for ev in events:
                markets = ev.get("markets") or []
                moneyline = None
                for m in markets:
                    if _is_moneyline_market(m):
                        moneyline = m
                        break
                if not moneyline and markets:
                    moneyline = markets[0]
                if not moneyline:
                    continue

                team_a, team_b = _extract_teams(ev, moneyline)
                question = moneyline.get("question") or ev.get("title") or ""
                fmt = parse_best_of(question + " " + (ev.get("description") or ""))

                try:
                    prices = json.loads(moneyline.get("outcomePrices") or "[0.5,0.5]")
                    price_a = _safe_float(prices[0], 0.5)
                except Exception:
                    price_a = 0.5

                vol = _safe_float(ev.get("volume24hr") or moneyline.get("volume24hr") or moneyline.get("volume"))
                liq = _safe_float(ev.get("liquidity") or moneyline.get("liquidity"))

                match = MatchInfo(
                    event_id=str(ev.get("id", "")),
                    market_id=str(moneyline.get("id", "")),
                    question=question,
                    game=game.upper(),
                    team_a=team_a,
                    team_b=team_b,
                    format=fmt,
                    tournament=str(ev.get("seriesSlug") or ev.get("slug") or ""),
                    stage="",
                    market_price_a=price_a,
                    volume_24h=vol,
                    liquidity=liq,
                    start_time=str(ev.get("startTime") or ""),
                    slug=str(moneyline.get("slug") or ""),
                    raw={"event_id": ev.get("id"), "market_id": moneyline.get("id")},
                )
                matches.append(match)

        except Exception as e:
            if logger:
                logger.error(f"抓取 {game} 失敗: {e}")

    before = len(matches)
    seen = set()
    filtered = []
    for m in matches:
        key = (m.team_a.lower(), m.team_b.lower(), m.game)
        if key in seen:
            continue
        if m.volume_24h >= cfg.MIN_VOLUME_24H or m.liquidity >= 800:
            filtered.append(m)
            seen.add(key)

    if logger:
        logger.info(f"流動性過濾後: {len(filtered)}/{before} 場")

    filtered.sort(key=lambda x: x.volume_24h, reverse=True)
    return filtered[: limit_per_game * len(games)]


# ============================== 真實數據增強 (無 mock) ==============================
def enrich_real(match: MatchInfo, logger: Optional[logging.Logger] = None) -> MatchInfo:
    """用真實戰績填充 form; 拿不到就標 nodata, 絕不編造。"""
    try:
        fa, fb, extra, quality = get_match_context(match.game, match.team_a, match.team_b)
    except Exception as e:
        if logger:
            logger.warning(f"真實數據抓取異常 {match.team_a} vs {match.team_b}: {e}")
        fa, fb, extra, quality = "", "", "真實數據抓取異常。", "nodata"
    match.form_a = fa or f"{match.team_a} 無真實近期戰績數據"
    match.form_b = fb or f"{match.team_b} 無真實近期戰績數據"
    match.extra_info = extra
    match.data_quality = quality
    return match


# ============================== AI Prompt ==============================
SYSTEM_PROMPT = """你是一位專業的電競預測分析師, 專門服務 Polymarket 預測市場。

任務: 根據提供的比賽資訊, 輸出「校準後的真實單圖勝率」與相關判斷。

必須嚴格遵守:
1. 只輸出合法 JSON, 不要 markdown、不要解釋文字。
2. map_win_prob_a 範圍嚴格限制在 0.08~0.92。
3. 優先權重: 近期狀態 > 地圖/版本 > 歷史名氣。
4. confidence 反映你對這次判斷的把握 (資料越少 confidence 越低)。
5. key_factors 與 risks 各給 2~4 個簡短要點。
6. 絕對禁止編造戰績、地圖勝率或球員資訊; 沒有數據就明說資料不足。

JSON 格式 (欄位名必須完全一致):
{
  "map_win_prob_a": 0.0,
  "confidence": 0.0,
  "key_factors": ["..."],
  "risks": ["..."],
  "reasoning": "2~4句精煉中文理由"
}
"""


def build_user_prompt(m: MatchInfo) -> str:
    data_note = ""
    if m.data_quality == "nodata":
        data_note = ("\n【數據說明】本場無真實近期戰績數據, 請勿編造任何戰績或地圖數據; "
                     "判斷以市場價格與隊伍名氣為主, confidence 不得超過 0.60。")
    elif m.data_quality == "partial":
        data_note = ("\n【數據說明】僅一隊有真實近期戰績, 另一隊無數據, "
                     "請勿編造缺失方數據; confidence 不得超過 0.60。")
    return f"""比賽資訊:
- 遊戲: {m.game}
- 賽制: BO{m.format}
- 賽事: {m.tournament}
- 對陣: {m.team_a} (A) vs {m.team_b} (B)
- Polymarket 當前價格 (A 勝系列賽): {m.market_price_a:.3f}
- 24h 成交量: {m.volume_24h:,.0f}
- 數據品質: {m.data_quality}{data_note}

近期狀態 (真實戰績, 非模型生成):
{m.form_a}
{m.form_b}

額外資訊:
{m.extra_info}

問題原文: {m.question}

請輸出 JSON。"""


# ============================== AI 呼叫 ==============================
def call_deepseek(match: MatchInfo, logger: logging.Logger) -> Optional[PredictionResult]:
    """失敗重試 3 次後返回 None (跳過該場), 絕不回退 mock/隨機預測。"""
    if not HAS_OPENAI or not cfg.OPENROUTER_API_KEY:
        raise RuntimeError("缺少 OPENROUTER_API_KEY 或 openai 套件, v3 不再提供 mock 預測")

    prompt = build_user_prompt(match)
    client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=cfg.OPENROUTER_API_KEY)
    start = time.time()

    for attempt in range(1, cfg.MAX_RETRIES + 1):
        try:
            resp = client.chat.completions.create(
                model=cfg.MODEL,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                temperature=cfg.TEMPERATURE,
                max_tokens=cfg.MAX_TOKENS,
                response_format={"type": "json_object"},
            )

            content = (resp.choices[0].message.content or "").strip()
            # 去掉可能出現的 markdown 圍欄, 避免解析失敗
            if content.startswith("```"):
                content = content.strip("`").strip()
                if content.lower().startswith("json"):
                    content = content[4:].strip()
            latency = time.time() - start

            usage = getattr(resp, "usage", None)
            tok_p = getattr(usage, "prompt_tokens", 0) or 0
            tok_c = getattr(usage, "completion_tokens", 0) or 0

            data = json.loads(content)
            map_p = soft_clip(float(data.get("map_win_prob_a", 0.5)), *cfg.PROB_CLIP)
            conf = soft_clip(float(data.get("confidence", 0.6)), 0.3, 0.95)
            if match.data_quality != "real":
                conf = min(conf, cfg.NODATA_CONF_CAP)

            series_math = series_win_prob(map_p, match.format)
            if cfg.USE_MATH_SERIES:
                series_p = series_math
            else:
                series_p = soft_clip(float(data.get("series_win_prob_a", series_math)), *cfg.PROB_CLIP)
            series_p = soft_clip(series_p, 0.05, 0.95)

            edge = round(series_p - match.market_price_a, 4)

            # 已鎖死市場過濾: 市價 ≥0.98 或 ≤0.02 表示比賽已開打且勝負幾乎確定,
            # 模型只看賽前戰績、不知即時賽況, 再大 edge 也不出價值單
            decided = (match.market_price_a >= cfg.DECIDED_PRICE_HI
                       or match.market_price_a <= cfg.DECIDED_PRICE_LO)

            if decided:
                rec = "AVOID"
                edge_met = False
            elif abs(edge) >= cfg.EDGE_THRESHOLD and conf >= cfg.MIN_CONFIDENCE:
                rec = "BUY_A" if edge > 0 else "BUY_B"
                edge_met = True
            elif conf < cfg.MIN_CONFIDENCE:
                rec = "AVOID"
                edge_met = False
            else:
                rec = "HOLD"
                edge_met = False

            result = PredictionResult(
                match=match,
                map_win_prob_a=round(map_p, 4),
                series_win_prob_a=round(series_p, 4),
                series_win_prob_math=round(series_math, 4),
                confidence=round(conf, 4),
                market_price_a=match.market_price_a,
                edge_a=edge,
                recommendation=rec,
                edge_threshold_met=edge_met,
                key_factors=data.get("key_factors", [])[:5],
                risks=data.get("risks", [])[:5],
                reasoning=(data.get("reasoning", "")
                           + (" [已鎖死市場過濾: 市價 "
                              f"{match.market_price_a:.3f} 已鎖死, 不列價值單]"
                              if decided else "")),
                model=cfg.MODEL,
                raw_ai_response=content,
                prompt_used=prompt,
                latency_sec=round(latency, 2),
                data_quality=match.data_quality,
                tokens_prompt=tok_p,
                tokens_completion=tok_c,
            )

            log_event(logger, "prediction", {
                "event_id": match.event_id,
                "market_id": match.market_id,
                "game": match.game,
                "teams": f"{match.team_a} vs {match.team_b}",
                "format": match.format,
                "market_price": match.market_price_a,
                "map_prob": map_p,
                "series_prob": series_p,
                "series_math": series_math,
                "edge": edge,
                "confidence": conf,
                "recommendation": rec,
                "data_quality": match.data_quality,
                "latency": latency,
                "tokens_prompt": tok_p,
                "tokens_completion": tok_c,
                "key_factors": result.key_factors,
                "risks": result.risks,
                "reasoning": result.reasoning,
                "raw_response": content,
                "prompt": prompt,
            })

            return result

        except Exception as e:
            logger.warning(f"AI 呼叫失敗 (attempt {attempt}/{cfg.MAX_RETRIES}): {e}")
            if attempt == cfg.MAX_RETRIES:
                logger.error(f"達到最大重試, 跳過該場 (不記錄假預測): {match.team_a} vs {match.team_b}")
                log_event(logger, "prediction_skipped", {
                    "event_id": match.event_id,
                    "teams": f"{match.team_a} vs {match.team_b}",
                    "game": match.game,
                    "reason": str(e)[:200],
                })
                return None
            time.sleep(1.2 * attempt)

    return None


# ============================== 輸出與摘要 ==============================
def save_results(results: List[PredictionResult], run_id: str, logger: logging.Logger) -> None:
    if not results:
        return

    json_path = cfg.OUTPUT_DIR / f"predictions_{run_id}.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump([asdict(r) for r in results], f, ensure_ascii=False, indent=2, default=str)
    logger.info(f"JSON → {json_path}")

    csv_path = cfg.OUTPUT_DIR / f"predictions_{run_id}.csv"
    fieldnames = [
        "timestamp", "game", "format", "team_a", "team_b", "question",
        "market_price_a", "map_win_prob_a", "series_win_prob_a", "series_math",
        "edge_a", "confidence", "recommendation", "edge_met", "data_quality",
        "volume_24h", "model", "latency", "tokens_prompt", "tokens_completion",
        "reasoning", "key_factors", "risks", "event_id", "market_id"
    ]
    rows = []
    for r in results:
        rows.append({
            "timestamp": r.timestamp,
            "game": r.match.game,
            "format": f"BO{r.match.format}",
            "team_a": r.match.team_a,
            "team_b": r.match.team_b,
            "question": r.match.question[:100],
            "market_price_a": r.market_price_a,
            "map_win_prob_a": r.map_win_prob_a,
            "series_win_prob_a": r.series_win_prob_a,
            "series_math": r.series_win_prob_math,
            "edge_a": r.edge_a,
            "confidence": r.confidence,
            "recommendation": r.recommendation,
            "edge_met": r.edge_threshold_met,
            "data_quality": r.data_quality,
            "volume_24h": r.match.volume_24h,
            "model": r.model,
            "latency": r.latency_sec,
            "tokens_prompt": r.tokens_prompt,
            "tokens_completion": r.tokens_completion,
            "reasoning": r.reasoning,
            "key_factors": " | ".join(r.key_factors),
            "risks": " | ".join(r.risks),
            "event_id": r.match.event_id,
            "market_id": r.match.market_id,
        })

    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)
    logger.info(f"CSV  → {csv_path}")


def print_summary(results: List[PredictionResult], logger: logging.Logger) -> None:
    if not results:
        return

    logger.info("=" * 72)
    logger.info("預測摘要")
    logger.info("=" * 72)

    value = [r for r in results if r.edge_threshold_met]

    for r in results:
        flag = "★" if r.edge_threshold_met else " "
        sign = "+" if r.edge_a >= 0 else ""
        logger.info(
            f"{flag} [{r.match.game} BO{r.match.format} {r.data_quality}] "
            f"{r.match.team_a} vs {r.match.team_b} | "
            f"市價 {r.market_price_a:.3f} → 模型 {r.series_win_prob_a:.3f} "
            f"(edge {sign}{r.edge_a:.3f}) | conf {r.confidence:.2f} | {r.recommendation}"
        )
        if r.reasoning:
            logger.info(f"     {r.reasoning[:110]}{'...' if len(r.reasoning) > 110 else ''}")

    logger.info("-" * 72)
    logger.info(f"總場次: {len(results)} | 價值單: {len(value)}")

    if value:
        logger.info("價值單:")
        for r in value:
            side = r.match.team_a if r.recommendation == "BUY_A" else r.match.team_b
            logger.info(f"  → 買 {side:20s} | edge={r.edge_a:+.3f} | conf={r.confidence:.2f} | vol={r.match.volume_24h:,.0f} | {r.data_quality}")

    abs_edges = [abs(r.edge_a) for r in results]
    logger.info(f"平均 |edge|: {sum(abs_edges)/len(abs_edges):.4f} | 最大 |edge|: {max(abs_edges):.4f}")


# ============================== 主流程 ==============================
def run(
    mode: str = "sim",
    games: Optional[List[str]] = None,
    limit: int = 8,
    logger: Optional[logging.Logger] = None,
) -> List[PredictionResult]:
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    if logger is None:
        logger = setup_logging(run_id)

    logger.info(f"模式={mode} | 遊戲={games or 'all'} | limit={limit}")
    logger.info(f"模型={cfg.MODEL} | Edge閾值={cfg.EDGE_THRESHOLD} | 使用數學系列賽轉換={cfg.USE_MATH_SERIES}")

    matches = fetch_esports_events(games=games, limit_per_game=limit, logger=logger)
    if not matches:
        logger.error("無比賽可預測 (Gamma 無返回或過濾後為空), 結束 — 不使用假數據")
        return []

    # 真實數據增強 (無 mock)
    matches = [enrich_real(m, logger) for m in matches]

    log_event(logger, "matches_loaded", {
        "count": len(matches),
        "games": sorted({m.game for m in matches}),
        "data_quality": {m.game: m.data_quality for m in matches},
        "event_ids": [m.event_id for m in matches],
    })

    results: List[PredictionResult] = []
    skipped = 0
    for i, m in enumerate(matches, 1):
        logger.info(f"[{i}/{len(matches)}] {m.game} [{m.data_quality}] | {m.team_a} vs {m.team_b} | 市價={m.market_price_a:.3f}")
        pred = call_deepseek(m, logger)
        if pred is None:
            skipped += 1
            continue
        results.append(pred)
        time.sleep(cfg.SLEEP_BETWEEN_CALLS)

    print_summary(results, logger)
    save_results(results, run_id, logger)

    log_event(logger, "run_finished", {
        "total": len(results),
        "skipped": skipped,
        "value_plays": sum(1 for r in results if r.edge_threshold_met),
        "avg_abs_edge": round(sum(abs(r.edge_a) for r in results) / max(len(results), 1), 4),
        "model": cfg.MODEL,
    })

    logger.info(f"完成 | run_id={run_id} | 預測 {len(results)} 場, 跳過 {skipped} 場 | 日誌與結果已寫入 logs/ 與 outputs/")
    return results


# ============================== CLI ==============================
def main() -> None:
    parser = argparse.ArgumentParser(description="Polymarket 電競預測模型 v3 (真實數據版)")
    parser.add_argument("--mode", choices=["sim", "live"], default="sim")
    parser.add_argument("--games", type=str, default="cs2,lol,dota2,valorant")
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--edge", type=float, default=None, help="Edge 閾值, 預設 0.06")
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--no-math-series", action="store_true", help="不使用數學系列賽轉換, 完全信任 AI")
    parser.add_argument("--min-volume", type=float, default=None)
    args = parser.parse_args()

    if args.edge is not None:
        cfg.EDGE_THRESHOLD = args.edge
    if args.model:
        cfg.MODEL = args.model
    if args.no_math_series:
        cfg.USE_MATH_SERIES = False
    if args.min_volume is not None:
        cfg.MIN_VOLUME_24H = args.min_volume

    games = [g.strip().lower() for g in args.games.split(",") if g.strip()]

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    logger = setup_logging(run_id)

    # v3: 任何模式都必須有 Key (環境變數提供, 不寫死在檔案裡)
    if not cfg.OPENROUTER_API_KEY:
        logger.error("缺少環境變數 OPENROUTER_API_KEY (v3 不再提供 mock 預測)")
        sys.exit(1)

    if not HAS_OPENAI:
        logger.error("未安裝 openai 套件。安裝指令: pip install openai")
        sys.exit(1)

    run(mode=args.mode, games=games, limit=args.limit, logger=logger)


if __name__ == "__main__":
    main()
