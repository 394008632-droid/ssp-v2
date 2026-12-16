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


def injuries_block(home_team: str, away_team: str, slug: str | None) -> str:
    """Formatted real-injury block for the prompt, or a no-data line."""
    m = re.search(r"(\d{4}-\d{2}-\d{2})$", slug or "")
    if not m:
        return "No API-Football injury data (match date unknown)."
    rows = _fetch_injuries(m.group(1))
    if not rows:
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
    return "\n".join(lines)
