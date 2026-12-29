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
import os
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

        with _egress_opener(_NoRedirect()).open(request, timeout=30) as resp:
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
        with _egress_opener().open(request, timeout=30) as resp:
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
        # Stale fallback (<=24h) beats no injury data at all; touch the
        # cache mtime back only 15 min so we retry soon, not every analysis.
        try:
            if cache.exists() and time.time() - cache.stat().st_mtime < 24 * 3600:
                rows = json.loads(cache.read_text(encoding="utf-8"))
                logger.warning("fpl absences: using stale cache ({} rows)", len(rows))
                return rows
        except Exception:
            pass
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


BSD_BASE = "https://sports.bzzoiro.com/api/v2"


def _bsd_token() -> str:
    """BSD token from env or the SSP .env (never committed).

    The Secure Vault surrogate cannot deliver BSD's ``Authorization: Token``
    format (verified 2026-12-17: valid token, every vault route 401), so the
    token lives in .env like the other SSP keys when the user provides it.
    """
    token = os.environ.get("BSD_API_TOKEN", "").strip()
    if token:
        return token
    env_file = Path(__file__).resolve().parents[2] / ".env"
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("BSD_API_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _bsd_get(path: str) -> dict | None:
    token = _bsd_token()
    if not token:
        return None
    try:
        request = urllib.request.Request(
            f"{BSD_BASE}{path}",
            headers={"Authorization": f"Token {token}", "User-Agent": "Mozilla/5.0"},
        )
        with _egress_opener().open(request, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        logger.warning("bsd fetch failed {}: {}", path, exc)
        return None


def bsd_events(date_str: str) -> list[dict]:
    """BSD events for one date (cached 3h, stale fallback), or []."""
    if not _bsd_token():
        return []
    cache = CACHE_DIR / f"bsd_absences_{date_str}.json"
    try:
        if cache.exists() and time.time() - cache.stat().st_mtime < FPL_CACHE_TTL_SEC:
            return json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        pass
    fail_marker = CACHE_DIR / f"bsd_absences_{date_str}.fail"
    try:
        if fail_marker.exists() and time.time() - fail_marker.stat().st_mtime < 900:
            return []
    except Exception:
        pass
    payload = _bsd_get(f"/events/?date_from={date_str}&date_to={date_str}&limit=200")
    if not payload:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            fail_marker.write_text(str(time.time()), encoding="utf-8")
        except Exception:
            pass
        try:
            if cache.exists():
                return json.loads(cache.read_text(encoding="utf-8"))
        except Exception:
            pass
        return []
    events = payload.get("results") or []
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(events, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return events


def bsd_find_event(home_team: str, away_team: str, date_str: str) -> dict | None:
    """The BSD event matching both team names on ``date_str``, or None."""
    for e in bsd_events(date_str):
        home_name = e.get("home_team") or (e.get("home_team_obj") or {}).get("name", "")
        away_name = e.get("away_team") or (e.get("away_team_obj") or {}).get("name", "")
        if _team_matches(str(home_name), home_team) and _team_matches(str(away_name), away_team):
            return e
    return None


def bsd_absences_lines(home_team: str, away_team: str, date_str: str) -> list[str]:
    """BSD unavailable players for this match (all leagues), or [].

    Finds the event by date + team names, then reads
    ``events/{id}/lineups/`` unavailable_players. Note: a player not listed
    is "not currently listed unavailable", not confirmed fit.
    """
    match = bsd_find_event(home_team, away_team, date_str)
    if not match:
        return []
    lines = []
    unavailable = match.get("unavailable_players")
    if not unavailable:
        payload = _bsd_get(f"/events/{match.get('id')}/lineups/")
        unavailable = (payload or {}).get("unavailable_players")
    if not unavailable:
        return []
    for side, team in (("home", home_team), ("away", away_team)):
        for r in unavailable.get(side) or []:
            lines.append(
                f"{team}: {r.get('name')} - {r.get('status')}. {r.get('reason') or ''}".rstrip()
            )
    return lines


def injuries_block_with_meta(home_team: str, away_team: str,
                             slug: str | None) -> tuple[str, dict]:
    """Injury block + provenance meta (Codex audit 2026-12-29 M2).

    Meta records which sources returned rows and whether each team
    matched, so an all-empty/unmatched feed is distinguishable from
    "no absences" in diagnostics. Degradation behaviour unchanged:
    failures still return a no-data line, never block the pipeline.
    """
    meta: dict = {"source": "api_football+fpl+bsd", "matched": False,
                  "matched_home": False, "matched_away": False,
                  "rows": 0, "entries": 0}
    fpl_lines = fpl_absences_lines(home_team, away_team)
    meta["fpl_entries"] = len(fpl_lines)
    m = re.search(r"(\d{4}-\d{2}-\d{2})$", slug or "")
    if not m:
        meta["reason"] = "no_date_in_slug"
        if fpl_lines:
            meta.update(matched=True, entries=len(fpl_lines))
        return "\n".join(fpl_lines) or "No injury data (match date unknown).", meta
    rows = _fetch_injuries(m.group(1))
    meta["rows"] = len(rows)
    if not rows:
        extra = []
        bsd_lines = bsd_absences_lines(home_team, away_team, m.group(1))
        meta["bsd_entries"] = len(bsd_lines)
        if bsd_lines:
            extra.append("BSD absence data:\n" + "\n".join(bsd_lines))
        if fpl_lines:
            extra.append("FPL absence data (Premier League):\n" + "\n".join(fpl_lines))
        if extra:
            meta.update(matched=True,
                        entries=len(bsd_lines) + len(fpl_lines),
                        reason="api_football_empty_fallback_used")
            return "\n".join(extra), meta
        meta["reason"] = "all_sources_empty"
        return "No API-Football injury data returned for this date.", meta
    lines = []
    for key, team in (("matched_home", home_team), ("matched_away", away_team)):
        hits = [r for r in rows if _team_matches((r.get("team") or {}).get("name", ""), team)]
        meta[key] = bool(hits)
        meta["entries"] += len(hits)
        if not hits:
            lines.append(f"{team}: no absences listed by API-Football.")
            continue
        for r in hits:
            pl = r.get("player") or {}
            lines.append(
                f"{team}: {pl.get('name')} - {pl.get('type')}, {pl.get('reason')}"
            )
    meta["matched"] = bool(meta["matched_home"] and meta["matched_away"])
    if not meta["matched"]:
        meta["reason"] = "team_unmatched"
    if fpl_lines:
        lines.append("FPL absence data (Premier League):")
        lines.extend(fpl_lines)
        meta["entries"] += len(fpl_lines)
    return "\n".join(lines), meta


def injuries_block(home_team: str, away_team: str, slug: str | None) -> str:
    """Formatted real-injury block for the prompt, or a no-data line."""
    return injuries_block_with_meta(home_team, away_team, slug)[0]


ESPN_NBA_INJURIES_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
)
ESPN_CACHE_TTL_SEC = 3 * 3600


def _egress_proxy_url() -> str | None:
    """HTTP egress proxy for non-Polymarket data sources.

    The loop services run with https_proxy=socks5://127.0.0.1:1080 (HK
    tunnel, needed for Polymarket), but ESPN/Akamai 403s the HK exit and
    urllib cannot speak SOCKS anyway, so every NBA analysis on
    2026-12-19 ran with no injury data. Route ESPN through the sandbox
    HTTP egress proxy instead: SSP_EGRESS_PROXY, else the proxy.env the
    install script writes for the OpenClaw gateway, else a non-SOCKS
    https_proxy from the environment.
    """
    candidates = [os.environ.get("SSP_EGRESS_PROXY", "")]
    proxy_env = Path.home() / "workspace" / "openclaw" / "proxy.env"
    try:
        for line in proxy_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("https_proxy="):
                candidates.append(line.split("=", 1)[1].strip())
                break
    except Exception:
        pass
    candidates.append(os.environ.get("https_proxy", ""))
    for url in candidates:
        if url.startswith(("http://", "https://")):
            return url
    return None


def _egress_opener(*handlers):
    """Opener routed via the HTTP egress proxy, never the HK SOCKS tunnel.

    All injury sources (API-Football, FPL, BSD, ESPN) are plain HTTPS data
    APIs; urllib cannot speak SOCKS, so inheriting the loop service's
    https_proxy=socks5://127.0.0.1:1080 made every fetch fail with
    "Remote end closed connection" (78 failures in loop.log by
    2026-12-19, soccer analyses ran with no BSD/FPL injury data).
    """
    proxy = _egress_proxy_url()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(
            {"http": proxy, "https": proxy} if proxy else {}
        ),
        *handlers,
    )


def _fetch_espn_nba_injuries() -> list[dict]:
    """ESPN NBA injury report (no key needed), cached on disk for 3h.

    ESPN soccer injuries are empty for every league tested 2026-12-16, but
    the NBA report is complete (30 teams). A fetch failure falls back to
    the stale cache when one exists (2026-12-21: an IncompleteRead made
    the Kings analysis run with no injury data at all while a usable
    cache sat on disk); [] only when there is no cache either.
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
        with _egress_opener().open(request, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = payload.get("injuries") or []
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows
    except Exception as exc:
        logger.warning("espn nba injuries fetch failed: {}", exc)
        try:
            if cache.exists():
                age_h = (time.time() - cache.stat().st_mtime) / 3600
                rows = json.loads(cache.read_text(encoding="utf-8"))
                if rows:
                    logger.warning(
                        "espn nba injuries: using stale cache ({:.1f}h old, {} teams)",
                        age_h,
                        len(rows),
                    )
                    return rows
        except Exception:
            pass
        return []


def espn_nba_injuries_block_with_meta(home_team: str,
                                      away_team: str) -> tuple[str, dict]:
    """ESPN NBA injury block + provenance meta (M2, see soccer version)."""
    meta: dict = {"source": "espn_nba_injuries", "matched": False,
                  "matched_home": False, "matched_away": False,
                  "rows": 0, "entries": 0}
    rows = _fetch_espn_nba_injuries()
    meta["rows"] = len(rows)
    if not rows:
        meta["reason"] = "feed_empty"
        return "No ESPN injury data returned.", meta
    lines = []
    for key, team in (("matched_home", home_team), ("matched_away", away_team)):
        hits = [r for r in rows if _team_matches(r.get("displayName", ""), team)]
        meta[key] = bool(hits)
        entries = [e for r in hits for e in (r.get("injuries") or [])]
        meta["entries"] += len(entries)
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
    meta["matched"] = bool(meta["matched_home"] and meta["matched_away"])
    if not meta["matched"]:
        meta["reason"] = "team_unmatched"
    return "\n".join(lines), meta


def espn_nba_injuries_block(home_team: str, away_team: str) -> str:
    return espn_nba_injuries_block_with_meta(home_team, away_team)[0]
