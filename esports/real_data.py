#!/usr/bin/env python3
"""
電競真實戰績數據 (v3, 無任何 mock/隨機數據)
================================================
- Dota2: OpenDota 公開 API (免 key)
- LoL: Leaguepedia Cargo API (免 key, MatchSchedule 系列賽級別)
- Valorant: VLR.gg 頁面抓取 (免 key, 輕量)
- CS2: PandaScore 免費版 API (Token 由環境變數 PANDASCORE_API_TOKEN 提供,
  存於 ~/workspace/esports/.env, 600 權限; 免費額度每小時 1000 次)。
  隊名解析 (search[name], 戰隊 id 緩存) + 近 10 場已完賽戰績
  (/matches/past, winner_id 判定勝負, 戰績緩存 6 小時); 無 Token 或
  查不到隊時返回 nodata, 絕不編造戰績。

原則: 拿不到真數據就明確標 nodata, confidence 上限 0.60,
AI 不得編造戰績, 預測寧可跳過也不造假。
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# 常見 LoL 隊名縮寫 -> Leaguepedia 全名
LOL_ALIASES = {
    "BLG": "Bilibili Gaming", "JDG": "JD Gaming", "WBG": "Weibo Gaming",
    "LNG": "LNG Esports", "TES": "Top Esports", "IG": "Invictus Gaming",
    "FPX": "FunPlus Phoenix", "EDG": "EDward Gaming", "RNG": "Royal Never Give Up",
    "OMG": "Oh My God", "TT": "ThunderTalk Gaming", "UP": "Ultra Prime",
    "LGD": "LGD Gaming", "WE": "Team WE", "RA": "Rare Atom",
    "AL": "Anyone's Legend", "NIP": "Ninjas in Pyjamas",
    "GEN": "Gen.G", "GEN.G": "Gen.G", "GENG": "Gen.G",
    "HLE": "Hanwha Life Esports", "DK": "Dplus KIA", "KT": "KT Rolster",
    "T1": "T1", "G2": "G2 Esports", "FNC": "Fnatic",
    "TL": "Team Liquid", "C9": "Cloud9", "100T": "100 Thieves",
}


def _http_get(url: str, timeout: int = 20, headers: Optional[dict] = None,
              retries: int = 2) -> Optional[requests.Response]:
    h = dict(UA)
    if headers:
        h.update(headers)
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(url, headers=h, timeout=timeout)
            if r.status_code == 200:
                return r
            if r.status_code in (429, 500, 502, 503):
                time.sleep(2 * attempt)
                continue
            return None  # 4xx 等: 直接放棄, 不重試
        except Exception:
            time.sleep(1.5 * attempt)
    return None


def _form_line(team: str, wins: int, total: int, source: str,
               recent: Optional[List[str]] = None) -> str:
    s = f"{team} 近{total}場 {wins}勝{total - wins}負 (真實戰績 · {source})"
    if recent:
        s += "；最近: " + "、".join(recent[:5])
    return s


# ============================== Dota2: OpenDota ==============================
def _opendota_teams() -> List[dict]:
    cache = DATA_DIR / "opendota_teams.json"
    if cache.exists():
        try:
            d = json.loads(cache.read_text(encoding="utf-8"))
            if time.time() - d.get("_ts", 0) < 7 * 86400:
                return d["teams"]
        except Exception:
            pass
    r = _http_get("https://api.opendota.com/api/teams", timeout=25)
    if not r:
        return []
    try:
        teams = r.json()
    except Exception:
        return []
    try:
        cache.write_text(json.dumps({"_ts": time.time(), "teams": teams},
                                    ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return teams


def _resolve_opendota_team(name: str) -> Optional[dict]:
    teams = _opendota_teams()
    if not teams:
        return None
    key = name.strip().lower()
    for t in teams:
        if (t.get("name") or "").strip().lower() == key:
            return t
    for t in teams:
        if (t.get("tag") or "").strip().lower() == key:
            return t
    for t in teams:
        if key and key in (t.get("name") or "").lower():
            return t
    return None


def dota2_form(team: str, n: int = 10) -> Tuple[str, str]:
    """返回 (form_line, extra_info); 失敗返回 ('', '')"""
    t = _resolve_opendota_team(team)
    if not t:
        return "", ""
    r = _http_get(f"https://api.opendota.com/api/teams/{t['team_id']}/matches?limit={n}",
                  timeout=20)
    if not r:
        return "", ""
    try:
        matches = r.json()
    except Exception:
        return "", ""
    if not matches:
        return "", ""
    matches = matches[:n]  # OpenDota 忽略 limit 參數, API 按時間倒序, 手動取最近 n 場
    wins = 0
    recent = []
    for m in matches:
        radiant = bool(m.get("radiant"))
        rw = bool(m.get("radiant_win"))
        won = (radiant == rw)
        wins += 1 if won else 0
        opp = m.get("opposing_team_name") or "未知對手"
        recent.append(f"{'勝' if won else '負'} {opp}")
    line = _form_line(team, wins, len(matches), "OpenDota", recent)
    extra = f"Dota2: {team} 近期對手: " + "、".join(recent[:5])
    return line, extra


# ============================== LoL: Leaguepedia ==============================
def _cargo_match_schedule(team: str, n: int = 10) -> List[dict]:
    url = "https://lol.fandom.com/api.php"
    params = {
        "action": "cargoquery", "format": "json",
        "tables": "MatchSchedule",
        "fields": "Team1,Team2,Team1Score,Team2Score,DateTime_UTC",
        "where": f"Team1='{team}' OR Team2='{team}'",
        "order_by": "DateTime_UTC DESC",
        "limit": str(n * 2),
    }
    r = _http_get(url + "?" + urllib.parse.urlencode(params), timeout=20)
    if not r:
        return []
    try:
        rows = [x["title"] for x in r.json().get("cargoquery", [])]
    except Exception:
        return []
    # 過濾未開賽 (無比分) 的行
    out = []
    for row in rows:
        try:
            s1, s2 = int(row.get("Team1Score") or 0), int(row.get("Team2Score") or 0)
        except Exception:
            continue
        if s1 == 0 and s2 == 0:
            continue
        out.append(row)
        if len(out) >= n:
            break
    return out


def lol_form(team: str, n: int = 10) -> Tuple[str, str]:
    names = [team]
    alias = LOL_ALIASES.get(team.strip().upper())
    if alias and alias not in names:
        names.append(alias)
    # 全名去後綴再試 (如 "Gen.G Esports" -> "Gen.G")
    base = re.sub(r"\s+(Esports|Gaming)$", "", team.strip(), flags=re.I)
    if base not in names:
        names.append(base)
    for name in names:
        rows = _cargo_match_schedule(name, n)
        if not rows:
            continue
        wins = 0
        recent = []
        for row in rows:
            is_t1 = (row.get("Team1") or "").strip().lower() == name.strip().lower()
            try:
                s1, s2 = int(row["Team1Score"]), int(row["Team2Score"])
            except Exception:
                continue
            won = (s1 > s2) if is_t1 else (s2 > s1)
            wins += 1 if won else 0
            opp = row.get("Team2") if is_t1 else row.get("Team1")
            ours, theirs = (s1, s2) if is_t1 else (s2, s1)
            recent.append(f"{'勝' if won else '負'} {opp} {ours}:{theirs}")
        line = _form_line(team, wins, len(rows), "Leaguepedia", recent)
        extra = f"LoL: {team} 近期對手: " + "、".join(recent[:5])
        return line, extra
    return "", ""


# ============================== Valorant: VLR.gg ==============================
def _strip_accents(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


_VLR_GENERIC = {"team", "esports", "esport", "gaming", "club", "gg"}


def _vlr_search_team(name: str) -> Optional[Tuple[str, str]]:
    # VLR 搜尋不支援重音符號 ("Leviatán" 查不到), 且常需簡稱 ("Team Envy"->"Envy")
    base = _strip_accents(name).strip()
    tokens = base.split()
    # 變體: 全名, 再加非通用詞 (如 Envy、Leviatan); "Team" 這類通用詞不單獨查
    variants = [base] + [t for t in tokens if t.lower() not in _VLR_GENERIC]
    seen, ordered = set(), []
    for v in variants:
        if v.lower() not in seen:
            seen.add(v.lower())
            ordered.append(v)
    for q_name in ordered:
        q = urllib.parse.quote(q_name)
        r = _http_get(f"https://www.vlr.gg/search/?q={q}", timeout=20)
        if not r:
            continue
        links = re.findall(r'href="/team/(\d+)/([a-z0-9\-]+)"', r.text)
        if not links:
            continue
        q_norm = re.sub(r"[^a-z0-9]", "", q_name.lower())
        for tid, slug in links:
            if re.sub(r"[^a-z0-9]", "", slug) == q_norm:
                return tid, slug
        # 單詞變體 (如 Envy) 才接受第一個結果; 全名不匹配就換下一個變體
        if len(q_name.split()) == 1:
            return links[0]
    return None


def valorant_form(team: str, n: int = 10) -> Tuple[str, str]:
    found = _vlr_search_team(team)
    if not found:
        return "", ""
    tid, slug = found
    time.sleep(1.0)
    r = _http_get(f"https://www.vlr.gg/team/matches/{tid}/{slug}/", timeout=25)
    if not r:
        return "", ""
    blocks = re.findall(r'class="wf-card fc-flex m-item">(.*?)</a>', r.text, re.S)
    wins = 0
    total = 0
    recent = []
    team_key = re.sub(r"[^a-z0-9]", "", team.lower())
    for b in blocks:
        m = re.search(r'class="m-item-result (mod-win|mod-loss)[^"]*"', b)
        if not m:
            continue  # 未開賽, 跳過
        names = re.findall(r'm-item-team-name">\s*([^<]+?)\s*</span>', b)
        if len(names) < 2:
            continue
        left, right = names[0].strip(), names[1].strip()
        left_key = re.sub(r"[^a-z0-9]", "", left.lower())
        right_key = re.sub(r"[^a-z0-9]", "", right.lower())
        if team_key == left_key:
            ours_left = True
        elif team_key == right_key:
            ours_left = False
        elif team_key in left_key or left_key in team_key:
            ours_left = True
        elif team_key in right_key or right_key in team_key:
            ours_left = False
        else:
            continue  # 兩隊都不是目標隊 (搜尋頁混入的其他比賽)
        left_won = (m.group(1) == "mod-win")
        won = left_won if ours_left else (not left_won)
        sc = re.search(r'm-item-result[^>]*>.*?<span>(\d+)</span>\s*<div>:</div>\s*<span>(\d+)</span>',
                       b, re.S)
        if sc:
            ls, rs = int(sc.group(1)), int(sc.group(2))
            ours, theirs = (ls, rs) if ours_left else (rs, ls)
            score = f"{ours}:{theirs}"
        else:
            score = ""
        opp = right if ours_left else left
        wins += 1 if won else 0
        total += 1
        recent.append(f"{'勝' if won else '負'} {opp} {score}".strip())
        if total >= n:
            break
    if total == 0:
        return "", ""
    line = _form_line(team, wins, total, "VLR.gg", recent)
    extra = f"Valorant: {team} 近期對手: " + "、".join(recent[:5])
    return line, extra


# ============================== CS2: PandaScore ==============================
PANDASCORE_TOKEN = os.environ.get("PANDASCORE_API_TOKEN", "")
PANDASCORE_BASE = "https://api.pandascore.co/csgo"
_FORM_TTL = 6 * 3600  # 戰績緩存 6 小時, 省額度

_CS2_GENERIC = {"team", "esports", "esport", "gaming", "club", "gg"}


def _ps_get(path: str, params: dict) -> Optional[dict]:
    if PANDASCORE_TOKEN:
        q = dict(params)
        q["token"] = PANDASCORE_TOKEN
        url = PANDASCORE_BASE + path + "?" + urllib.parse.urlencode(q)
        r = _http_get(url, timeout=20)
        if not r:
            return None
        try:
            return r.json()
        except Exception:
            return None
    # No env token: use the Muse custom connector (custom.pandascore),
    # whose credential lives in Secure Vault and is attached via surrogate.
    try:
        import sys
        import urllib.request

        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request, read_json_response

        url = PANDASCORE_BASE + path + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url)
        add_surrogate_to_request(
            request, "custom.pandascore", allowed_hosts=["api.pandascore.co"]
        )

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                raise RuntimeError("redirect refused")

        with urllib.request.build_opener(_NoRedirect()).open(
            request, timeout=20
        ) as resp:
            return read_json_response(resp)
    except Exception:
        return None


def _ps_team_cache() -> dict:
    f = DATA_DIR / "pandascore_teams.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _ps_save_team_cache(cache: dict) -> None:
    try:
        (DATA_DIR / "pandascore_teams.json").write_text(
            json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _ps_resolve_team(name: str) -> Optional[int]:
    cache = _ps_team_cache()
    key = name.strip().lower()
    if key in cache:
        return cache[key]
    # 變體: 全名, 再去通用詞後的簡稱 ("Team Vitality" -> "Vitality")
    base = _strip_accents(name).strip()
    tokens = [t for t in base.split() if t.lower() not in _CS2_GENERIC]
    joined = " ".join(tokens)
    variants = [base] + ([joined] if joined and joined != base else [])
    for q_name in variants:
        data = _ps_get("/teams", {"search[name]": q_name, "page[size]": 5})
        if not isinstance(data, list) or not data:
            continue
        q_norm = re.sub(r"[^a-z0-9]", "", q_name.lower())
        picked = None
        for t in data:
            t_norm = re.sub(r"[^a-z0-9]", "", (t.get("name") or "").lower())
            if t_norm == q_norm:
                picked = t
                break
        if picked is None:
            for t in data:
                t_norm = re.sub(r"[^a-z0-9]", "", (t.get("name") or "").lower())
                if q_norm and (q_norm in t_norm or t_norm in q_norm):
                    picked = t
                    break
        if picked:
            cache[key] = picked["id"]
            _ps_save_team_cache(cache)
            return picked["id"]
        time.sleep(0.3)
    return None


def _ps_form_cache() -> dict:
    f = DATA_DIR / "pandascore_form.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _ps_save_form_cache(cache: dict) -> None:
    try:
        (DATA_DIR / "pandascore_form.json").write_text(
            json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def cs2_form(team: str, n: int = 10) -> Tuple[str, str]:
    """返回 (form_line, extra_info); 失敗返回 ('', '')"""
    if not PANDASCORE_TOKEN:
        return "", ""
    key = team.strip().lower()
    cache = _ps_form_cache()
    ent = cache.get(key)
    if ent and time.time() - ent.get("_ts", 0) < _FORM_TTL:
        return ent.get("line", ""), ent.get("extra", "")
    tid = _ps_resolve_team(team)
    if not tid:
        return "", ""
    time.sleep(0.3)
    data = _ps_get("/matches/past", {
        "filter[opponent_id]": tid, "sort": "-begin_at", "page[size]": 20})
    if not isinstance(data, list):
        return "", ""
    wins = 0
    total = 0
    recent = []
    for m in data:
        if m.get("status") != "finished":
            continue  # 取消/未開賽不計
        opp_name = None
        ours_score = theirs_score = None
        for o in (m.get("opponents") or []):
            opp = (o or {}).get("opponent") or {}
            if opp.get("id") == tid:
                continue
            opp_name = opp.get("name")
        for res in (m.get("results") or []):
            if res.get("team_id") == tid:
                ours_score = res.get("score")
            else:
                theirs_score = res.get("score")
        won = (m.get("winner_id") == tid)
        wins += 1 if won else 0
        total += 1
        sc = f" {ours_score}:{theirs_score}" if ours_score is not None else ""
        recent.append(f"{'勝' if won else '負'} {opp_name or '未知對手'}{sc}".strip())
        if total >= n:
            break
    if total == 0:
        return "", ""
    line = _form_line(team, wins, total, "PandaScore", recent)
    extra = f"CS2: {team} 近期對手: " + "、".join(recent[:5])
    cache[key] = {"_ts": time.time(), "line": line, "extra": extra}
    _ps_save_form_cache(cache)
    return line, extra


# ============================== 統一入口 ==============================
def get_match_context(game: str, team_a: str, team_b: str
                      ) -> Tuple[str, str, str, str]:
    """
    返回 (form_a, form_b, extra_info, data_quality)
    data_quality: 'real' (兩隊皆有真數據) / 'partial' (僅一隊有) / 'nodata' (皆無)
    拿不到就明說, 絕不編造。
    """
    g = (game or "").upper()
    if g == "DOTA2":
        fn = dota2_form
    elif g == "LOL":
        fn = lol_form
    elif g == "VALORANT":
        fn = valorant_form
    elif g == "CS2":
        fn = cs2_form
    else:  # 未知項目: 暫無來源
        return ("", "", "未知項目, 無戰績來源。", "nodata")

    fa, ea = fn(team_a)
    time.sleep(0.6)
    fb, eb = fn(team_b)
    if fa and fb:
        q = "real"
    elif fa or fb:
        q = "partial"
    else:
        q = "nodata"
    if not fa:
        fa = f"{team_a} 無真實近期戰績數據 (來源未命中該隊名)"
    if not fb:
        fb = f"{team_b} 無真實近期戰績數據 (來源未命中該隊名)"
    extra = "；".join(x for x in (ea, eb) if x)
    if not extra:
        extra = "無額外真實資訊。"
    return fa, fb, extra, q


if __name__ == "__main__":
    import sys
    tests = [("DOTA2", "Team Liquid"), ("LOL", "T1"),
             ("VALORANT", "Fnatic"), ("CS2", "Vitality")]
    for game, team in tests:
        fn = {"DOTA2": dota2_form, "LOL": lol_form,
              "VALORANT": valorant_form, "CS2": cs2_form}.get(game)
        if fn is None:
            print(f"[{game}] {team}: nodata (無來源)")
            continue
        line, extra = fn(team)
        print(f"[{game}] {line}")
        print(f"    {extra}")
        time.sleep(1)
