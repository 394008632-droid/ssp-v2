"""Real team statistics for the stats agent (BSD soccer, ESPN NBA).

Until 2026-12-21 the stats agent had no data feed: the LLM recalled (or
invented) form/xG/ratings from memory, and the calibration audit showed
model probabilities far worse than market price (118 settled, model mean
0.472 vs realised 37.3%). This module fetches real numbers from sources
already connected and free:

- Soccer: BSD ``/teams/{id}/form/`` (last-10 W/D/L, goals, xG averages,
  home/away splits) and ``/leagues/{id}/standings/`` (position, points,
  xGF/xGA). Team/league ids come from the same BSD event match the injury
  agent already uses, so no second name-matching layer exists.
- NBA: ESPN standings (record, home/road, last-10, points for/against,
  streak, seed), same egress-proxy route and cache discipline as ESPN
  injuries.

Every function returns ``(block, meta)``: ``block`` is prompt text (a
no-data line when unavailable, never an exception), ``meta`` records the
source and whether both teams matched, so predictions can be split by
data quality later instead of pooling contaminated and clean samples.
"""
from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path

from ._compat import logger
from .injuries_api import (
    CACHE_DIR,
    _bsd_get,
    _egress_opener,
    _team_matches,
    bsd_find_event,
)

BSD_FORM_TTL_SEC = 12 * 3600
BSD_STANDINGS_TTL_SEC = 6 * 3600
ESPN_STANDINGS_TTL_SEC = 3 * 3600
ESPN_NBA_STANDINGS_URL = (
    "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings"
)

NO_DATA = "No real statistics feed matched this match; estimates only."


def _cached_json(name: str, ttl: int, fetch) -> dict | None:
    """Disk-cached JSON fetch with stale fallback (never raises)."""
    cache = CACHE_DIR / name
    try:
        if cache.exists() and time.time() - cache.stat().st_mtime < ttl:
            return json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        pass
    payload = None
    try:
        payload = fetch()
    except Exception as exc:
        logger.warning("stats fetch failed {}: {}", name, exc)
    if payload:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        return payload
    try:
        if cache.exists():
            age_h = (time.time() - cache.stat().st_mtime) / 3600
            logger.warning("stats {}: using stale cache ({:.1f}h old)", name, age_h)
            return json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _avg(stats: dict, key: str) -> float | None:
    row = (stats or {}).get(key) or {}
    val = row.get("average")
    return float(val) if isinstance(val, (int, float)) else None


def _form_line(label: str, form: dict | None) -> str | None:
    if not form:
        return None
    overall = form.get("overall") or {}
    if not overall.get("matches"):
        return None
    stats = overall.get("stats") or {}
    xg = _avg(stats, "expected_goals")
    xga = _avg(stats, "expected_goals_against")
    parts = [
        f"{label} last {overall['matches']}: "
        f"{overall.get('won', 0)}W-{overall.get('drawn', 0)}D-{overall.get('lost', 0)}L "
        f"({overall.get('form', '')}), "
        f"GF {overall.get('goals_for', 0) / overall['matches']:.2f}/match, "
        f"GA {overall.get('goals_against', 0) / overall['matches']:.2f}/match, "
        f"{overall.get('points_per_match', 0):.2f} pts/match"
    ]
    if xg is not None:
        parts.append(f"xG {xg:.2f}/match" + (f", xGA {xga:.2f}/match" if xga is not None else ""))
    for split in ("home", "away"):
        s = form.get(split) or {}
        if s.get("matches"):
            parts.append(
                f"{split} split: {s.get('won', 0)}W-{s.get('drawn', 0)}D-{s.get('lost', 0)}L, "
                f"{s.get('points_per_match', 0):.2f} pts/match"
            )
    return "; ".join(parts) + "."


def _standing_line(label: str, rows: list, team_id) -> str | None:
    for r in rows or []:
        if r.get("team_id") == team_id:
            played = r.get("played") or 0
            line = (
                f"{label} league position {r.get('position')}: "
                f"{r.get('won', 0)}W-{r.get('drawn', 0)}D-{r.get('lost', 0)}L, "
                f"{r.get('pts', 0)} pts, GF {r.get('gf', 0)} GA {r.get('ga', 0)}, "
                f"form {r.get('form', '')}"
            )
            if played and r.get("xgf") is not None:
                line += (
                    f", season xGF {r['xgf'] / played:.2f}/match, "
                    f"xGA {(r.get('xga') or 0) / played:.2f}/match"
                )
            return line + "."
    return None


def soccer_stats_block(
    home_team: str, away_team: str, slug: str | None
) -> tuple[str, dict]:
    """BSD form + standings block for this match, plus provenance meta."""
    meta: dict = {"source": "bsd", "matched": False}
    m = re.search(r"(\d{4}-\d{2}-\d{2})$", slug or "")
    if not m:
        meta["reason"] = "no_date_in_slug"
        return NO_DATA, meta
    event = bsd_find_event(home_team, away_team, m.group(1))
    if not event:
        meta["reason"] = "event_not_found"
        return NO_DATA, meta
    home_id, away_id = event.get("home_team_id"), event.get("away_team_id")
    league_id = event.get("league_id")
    meta.update({"league_id": league_id, "home_team_id": home_id,
                 "away_team_id": away_id})
    lines: list[str] = []
    for label, team_id in ((f"HOME {home_team}", home_id),
                           (f"AWAY {away_team}", away_id)):
        if not team_id:
            continue
        form = _cached_json(
            f"bsd_form_{team_id}.json", BSD_FORM_TTL_SEC,
            lambda tid=team_id: _bsd_get(f"/teams/{tid}/form/"))
        line = _form_line(label, form)
        if line:
            lines.append(line)
    if league_id:
        standings = _cached_json(
            f"bsd_standings_{league_id}.json", BSD_STANDINGS_TTL_SEC,
            lambda: _bsd_get(f"/leagues/{league_id}/standings/"))
        rows = (standings or {}).get("standings") or []
        for label, team_id in ((f"HOME {home_team}", home_id),
                               (f"AWAY {away_team}", away_id)):
            line = _standing_line(label, rows, team_id)
            if line:
                lines.append(line)
    if len(lines) < 2:
        meta["reason"] = "form_unavailable"
        return NO_DATA, meta
    meta["matched"] = True
    header = (
        "REAL STATISTICS (BSD feed, fetched today). These numbers override "
        "your memory: copy form/xG/points-per-match from here into the JSON "
        "fields instead of estimating them."
    )
    return header + "\n" + "\n".join(lines), meta


def _fetch_espn_standings() -> dict | None:
    request = urllib.request.Request(
        ESPN_NBA_STANDINGS_URL, headers={"User-Agent": "Mozilla/5.0"})
    with _egress_opener().open(request, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _espn_entries(payload: dict | None) -> list[dict]:
    entries: list[dict] = []
    for conf in (payload or {}).get("children") or []:
        for e in ((conf.get("standings") or {}).get("entries") or []):
            e = dict(e)
            e["_conference"] = conf.get("name", "")
            entries.append(e)
    return entries


def _espn_line(label: str, entry: dict) -> str:
    stats = {s.get("name"): s.get("displayValue") for s in entry.get("stats") or []}
    return (
        f"{label} ({entry.get('_conference', '')} seed {stats.get('playoffSeed', '?')}): "
        f"record {stats.get('overall', '?')}, home {stats.get('Home', '?')}, "
        f"road {stats.get('Road', '?')}, last 10 {stats.get('Last Ten Games', '?')}, "
        f"streak {stats.get('streak', '?')}, "
        f"{stats.get('avgPointsFor', '?')} pts/game scored, "
        f"{stats.get('avgPointsAgainst', '?')} allowed, "
        f"differential {stats.get('differential', '?')}."
    )


def nba_stats_block(home_team: str, away_team: str) -> tuple[str, dict]:
    """ESPN standings block for both teams, plus provenance meta."""
    meta: dict = {"source": "espn_standings", "matched": False}
    payload = _cached_json("espn_nba_standings.json", ESPN_STANDINGS_TTL_SEC,
                           _fetch_espn_standings)
    entries = _espn_entries(payload)
    if not entries:
        meta["reason"] = "standings_unavailable"
        return NO_DATA, meta
    lines = []
    for label, team in ((f"HOME {home_team}", home_team),
                        (f"AWAY {away_team}", away_team)):
        hit = next((e for e in entries
                    if _team_matches((e.get("team") or {}).get("displayName", ""), team)),
                   None)
        if hit:
            lines.append(_espn_line(label, hit))
    if len(lines) < 2:
        meta["reason"] = "team_not_found"
        return NO_DATA, meta
    meta["matched"] = True
    header = (
        "REAL STATISTICS (ESPN standings, fetched today). These numbers "
        "override your memory: derive form, home/road win rates and scoring "
        "averages from here instead of estimating them. Ratings/pace are "
        "not in this feed; estimate those only, consistent with the "
        "scoring differential shown."
    )
    return header + "\n" + "\n".join(lines), meta


def real_stats_block(
    sport: str, home_team: str, away_team: str, slug: str | None
) -> tuple[str, dict]:
    """Dispatch by sport; unknown sports get the no-data line."""
    try:
        if sport == "soccer":
            return soccer_stats_block(home_team, away_team, slug)
        if sport == "nba":
            return nba_stats_block(home_team, away_team)
    except Exception as exc:  # a stats outage must never block analysis
        logger.warning("real stats block failed ({}): {}", sport, exc)
        return NO_DATA, {"source": sport, "matched": False, "reason": "error"}
    return NO_DATA, {"source": sport, "matched": False, "reason": "unknown_sport"}
