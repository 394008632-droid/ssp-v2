"""Real injury data from API-Football (api-sports) for the injury agent.

Ryan 2026-12-14: key connected (custom.api-football, free 100 req/day).
Injuries are fetched by match date (one call covers the whole day) and
cached on disk for 6h, so a day of analyses costs ~2-4 requests.
Free plan blocks season-filtered queries; date queries work.
Any failure returns an empty block: the injury agent degrades to its
previous model-only behaviour, never blocks the pipeline.
"""
from __future__ import annotations

import json
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

from ._compat import logger

CACHE_DIR = Path(__file__).resolve().parents[2] / "logs"
CACHE_TTL_SEC = 6 * 3600
FAIL_CACHE_TTL_SEC = 3600
HOST = "v3.football.api-sports.io"


def _mark_failed(date_str: str) -> None:
    """Negative-cache a failed fetch so a suspended/quota-blocked account
    is not retried (and quota not burned) on every analysis for an hour."""
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (CACHE_DIR / f"api_football_injuries_{date_str}.fail").write_text(
            str(int(time.time())), encoding="utf-8"
        )
    except Exception:
        pass


def _fetch_injuries(date_str: str) -> list[dict]:
    cache = CACHE_DIR / f"api_football_injuries_{date_str}.json"
    try:
        if cache.exists() and time.time() - cache.stat().st_mtime < CACHE_TTL_SEC:
            return json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        pass
    fail_marker = CACHE_DIR / f"api_football_injuries_{date_str}.fail"
    try:
        if (
            fail_marker.exists()
            and time.time() - fail_marker.stat().st_mtime < FAIL_CACHE_TTL_SEC
        ):
            return []
    except Exception:
        pass
    try:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request, read_json_response

        url = f"https://{HOST}/injuries?" + urllib.parse.urlencode({"date": date_str})
        request = urllib.request.Request(url)
        add_surrogate_to_request(request, "custom.api-football", allowed_hosts=[HOST])

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                raise RuntimeError("redirect refused")

        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=30) as resp:
            payload = read_json_response(resp)
        rows = payload.get("response") or []
        if payload.get("errors"):
            logger.warning("api-football injuries {}: {}", date_str, payload["errors"])
            _mark_failed(date_str)
            return []
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows
    except Exception as exc:
        logger.warning("api-football injuries fetch failed {}: {}", date_str, exc)
        _mark_failed(date_str)
        return []


def _norm(name: str) -> set[str]:
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    stop = {"fc", "cf", "sc", "ac", "as", "ss", "us", "rc", "cd", "ud", "sd",
            "club", "de", "the", "1", "04", "05", "1899", "1910"}
    return {t for t in re.split(r"[^a-z0-9]+", text) if t and t not in stop}


def _team_matches(api_team: str, wanted: str) -> bool:
    a, b = _norm(api_team), _norm(wanted)
    if not a or not b:
        return False
    return a == b or a <= b or b <= a or len(a & b) >= 2


FPL_URL = "https://fantasy.premierleague.com/api/bootstrap-static/"
FPL_CACHE_TTL_SEC = 3 * 3600
_FPL_STATUS = {"i": "injured", "d": "doubtful", "s": "suspended", "n": "ineligible"}


def _fetch_fpl_absences() -> list[dict]:
    """FPL (Fantasy Premier League) absences, no key needed, cached 3h.

    Premier League only. ``status`` i/d/s/n plus ``news`` and
    ``chance_of_playing_next_round`` give timely injury/suspension data
    (verified live 2026-12-17). Status ``u`` (left the club) is excluded.
    Any failure returns [].
    """
    cache = CACHE_DIR / "fpl_absences.json"
    try:
        if cache.exists() and time.time() - cache.stat().st_mtime < FPL_CACHE_TTL_SEC:
            return json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        pass
    try:
        request = urllib.request.Request(FPL_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        teams = {t["id"]: t["name"] for t in payload.get("teams") or []}
        rows = []
        for e in payload.get("elements") or []:
            status = e.get("status")
            if status not in _FPL_STATUS:
                continue
            rows.append({
                "team": teams.get(e.get("team"), ""),
                "player": e.get("web_name", ""),
                "status": _FPL_STATUS[status],
                "chance": e.get("chance_of_playing_next_round"),
                "news": (e.get("news") or "").strip(),
            })
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows
    except Exception as exc:
        logger.warning("fpl absences fetch failed: {}", exc)
        return []


def fpl_absences_lines(home_team: str, away_team: str) -> list[str]:
    """FPL absence lines for EPL teams in this match (empty if neither is EPL)."""
    rows = _fetch_fpl_absences()
    if not rows:
        return []
    lines = []
    for team in (home_team, away_team):
        hits = [r for r in rows if _team_matches(r.get("team", ""), team)]
        if not hits:
            continue
        for r in hits:
            chance = r.get("chance")
            chance_txt = f", {chance}% chance of playing" if chance is not None else ""
            lines.append(
                f"{team}: {r['player']} - {r['status']}{chance_txt}. {r['news']}".rstrip()
            )
    return lines


def injuries_block(home_team: str, away_team: str, slug: str | None) -> str:
    """Formatted real-injury block for the prompt, or a no-data line."""
    fpl_lines = fpl_absences_lines(home_team, away_team)
    m = re.search(r"(\d{4}-\d{2}-\d{2})$", slug or "")
    if not m:
        return "\n".join(fpl_lines) or "No injury data (match date unknown)."
    rows = _fetch_injuries(m.group(1))
    if not rows:
        if fpl_lines:
            return "FPL absence data (Premier League):\n" + "\n".join(fpl_lines)
        return "No API-Football injury data returned for this date."
    lines = []
    for team in (home_team, away_team):
        hits = [r for r in rows if _team_matches((r.get("team") or {}).get("name", ""), team)]
        if not hits:
            lines.append(f"{team}: no absences listed by API-Football.")
            continue
        for r in hits:
            p = r.get("player") or {}
            lines.append(
                f"{team}: {p.get('name')} - {p.get('type')}, {p.get('reason')}"
            )
    if fpl_lines:
        lines.append("FPL absence data (Premier League):")
        lines.extend(fpl_lines)
    return "\n".join(lines)


ESPN_NBA_INJURIES_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
)
ESPN_CACHE_TTL_SEC = 3 * 3600


def _fetch_espn_nba_injuries() -> list[dict]:
    """ESPN NBA injury report (no key needed), cached on disk for 3h.

    ESPN soccer injuries are empty for every league tested 2026-12-16, but
    the NBA report is complete (30 teams). Any failure returns [].
    """
    cache = CACHE_DIR / "espn_nba_injuries.json"
    try:
        if cache.exists() and time.time() - cache.stat().st_mtime < ESPN_CACHE_TTL_SEC:
            return json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        pass
    try:
        request = urllib.request.Request(
            ESPN_NBA_INJURIES_URL, headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(request, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = payload.get("injuries") or []
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows
    except Exception as exc:
        logger.warning("espn nba injuries fetch failed: {}", exc)
        return []


def espn_nba_injuries_block(home_team: str, away_team: str) -> str:
    """Formatted ESPN NBA injury block for the prompt, or a no-data line."""
    rows = _fetch_espn_nba_injuries()
    if not rows:
        return "No ESPN injury data returned."
    lines = []
    for team in (home_team, away_team):
        hits = [r for r in rows if _team_matches(r.get("displayName", ""), team)]
        entries = [e for r in hits for e in (r.get("injuries") or [])]
        if not entries:
            lines.append(f"{team}: no absences listed by ESPN.")
            continue
        for e in entries:
            athlete = (e.get("athlete") or {}).get("displayName", "?")
            status = e.get("status", "")
            comment = (e.get("shortComment") or "").strip()
            if len(comment) > 160:
                comment = comment[:157] + "..."
            lines.append(f"{team}: {athlete} - {status}. {comment}".rstrip())
    return "\n".join(lines)
