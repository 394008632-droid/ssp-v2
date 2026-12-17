"""Discover matches that are live or kicking off soon, with no manual team input.

Polymarket does not expose a reliable "all upcoming football" tag: the ``soccer``
tag is dominated by long-dated and finished events, while the real matches live
under league tags (``epl``, ``ucl``, ``bundesliga``...). A live match is therefore
found by sweeping those league tags, keeping events whose kick-off falls inside a
time window, and checking that each has a real moneyline (home / draw / away).

Everything here is read-only and costs no model tokens.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx

from ._compat import logger
from .errors import MarketUnavailable
from .polymarket import GAMMA_BASE_URL, match_moneyline_nba, match_sides_to_markets

# League tags that actually carry moneyline football markets. Verified against
# the live Gamma API; tags with no events are kept out on purpose.
# League tags to sweep. The catch-all ``soccer`` tag is listed last on purpose: it
# is dominated by season-long futures (MVP, "Winner" markets), so a 100-event page
# ordered by end date contains no fixtures at all. It costs one request and covers
# the odd match that only carries the generic tag.
#
# Measured on 2026-11-03: ucl 45, efl-championship 24, copa-del-rey 18,
# brazil-serie-a 12 fixtures, while epl/bundesliga/ligue-1/serie-a had none
# (no midweek fixtures). copa-del-rey and brazil-serie-a were missing entirely,
# which is why discovery reported far fewer matches than the day actually had.
LEAGUE_TAGS: tuple[str, ...] = (
    "epl", "ucl", "uel", "bundesliga", "ligue-1", "ligue-2", "mls",
    "primeira-liga", "efl-championship", "serie-a",
    "copa-del-rey", "brazil-serie-a",
    "soccer",
)
# NBA has a single league tag; the game events live under it directly.
NBA_TAGS: tuple[str, ...] = ("nba",)
# How far ahead "about to kick off" reaches by default.
DEFAULT_WINDOW_HOURS = 24.0
# Events older than this are treated as finished even if still marked open.
FINISHED_GRACE_HOURS = 3.0
# How many tags in a row may fail before the sweep gives up. Observed live: a rate
# limited gateway failed all twenty-three tags, each spending twenty-five seconds of
# retries, so every cycle blew its deadline and found nothing.
CONSECUTIVE_FAILURES_BEFORE_ABORT = 4
# Tags fetched concurrently. Bounded on purpose: unbounded fan-out is what triggers
# the gateway's rate limiting in the first place.
TAG_FETCH_WORKERS = 3
EVENTS_PER_TAG = 100
HTTP_ATTEMPTS = 3
# A tag normally answers in well under ten seconds. Sixty seconds of patience per
# attempt meant one hung tag burned 180s, and five of those filled the whole sweep
# deadline even with three fetched in parallel - two cycles were abandoned this way.
TAG_REQUEST_TIMEOUT_SEC = 25.0
HTTP_BACKOFF_SEC = 1.5


@dataclass(frozen=True)
class UpcomingMatch:
    """One scheduled match with a usable moneyline market."""

    home_team: str
    away_team: str
    slug: str
    kickoff: datetime
    league: str

    @property
    def hours_to_kickoff(self) -> float:
        """Hours remaining until kick-off (negative once started)."""
        return (self.kickoff - datetime.now(tz=UTC)).total_seconds() / 3600.0

    @property
    def label(self) -> str:
        """``"Team A vs Team B"``."""
        return f"{self.home_team} vs {self.away_team}"


def _get_events(tag: str) -> list[dict]:
    """Fetch one tag's open events, retrying transient transport failures."""
    last: Exception | None = None
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        try:
            response = httpx.get(
                f"{GAMMA_BASE_URL}/events",
                params={
                    "limit": EVENTS_PER_TAG,
                    "closed": "false",
                    "tag_slug": tag,
                    "order": "endDate",
                    "ascending": "true",
                },
                timeout=TAG_REQUEST_TIMEOUT_SEC,
            )
            if response.status_code == 200:
                data = response.json()
                return data if isinstance(data, list) else []
            last = RuntimeError(f"HTTP {response.status_code}")
        except Exception as exc:  # transport/TLS hiccup on a single tag
            last = exc
        if attempt < HTTP_ATTEMPTS:
            time.sleep(HTTP_BACKOFF_SEC * attempt)
    logger.bind(tag=tag).warning("could not load tag {!r}: {}", tag, last)
    return []


def _kickoff(event: dict) -> datetime | None:
    """Parse an event's end date into an aware datetime, or ``None``."""
    raw = event.get("endDate") or event.get("startDate") or ""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def _has_moneyline(event: dict, home: str, away: str, *, sport: str = "soccer") -> bool:
    """True when the event publishes a usable moneyline.

    Soccer needs home/draw/away markets; NBA needs the single 2-outcome
    moneyline market (no draw exists to check for).
    """
    try:
        if sport == "nba":
            match_moneyline_nba(event.get("markets") or [], home, away, str(event.get("slug")))
        else:
            match_sides_to_markets(event.get("markets") or [], home, away, str(event.get("slug")))
    except MarketUnavailable:
        return False
    return True


def find_upcoming(
    *,
    window_hours: float = DEFAULT_WINDOW_HOURS,
    tags: tuple[str, ...] | None = None,
    include_started: bool = True,
    sport: str = "soccer",
) -> list[UpcomingMatch]:
    """Matches with a moneyline that kick off within ``window_hours``.

    Args:
        window_hours: How far ahead to look.
        tags: League tags to sweep (defaults to :data:`LEAGUE_TAGS`, or
            :data:`NBA_TAGS` when ``sport`` is ``"nba"``).
        sport: ``"soccer"`` (default) or ``"nba"``; selects the moneyline
            shape the events are checked against.
        include_started: Keep matches that kicked off within the last
            :data:`FINISHED_GRACE_HOURS`. When ``False`` only future kick-offs are
            returned, which is what an automated run normally wants: a match that
            started two hours ago is no longer a pre-match opportunity.

    Returns:
        Matches ordered so the most useful come first: matches about to start,
        then recently started ones, then later fixtures.
    """
    now = datetime.now(tz=UTC)
    horizon = now + timedelta(hours=window_hours)
    floor = now - timedelta(hours=FINISHED_GRACE_HOURS) if include_started else now
    sweep = tags or (NBA_TAGS if sport == "nba" else LEAGUE_TAGS)
    seen: set[str] = set()
    found: list[UpcomingMatch] = []
    # The gateway answers a single tag in 13-40s, so fifteen in a row took up to
    # 649s - close enough to the cycle deadline that a slow afternoon aborted whole
    # sweeps. Three in flight at once keeps the request rate modest while cutting
    # the wall clock to roughly a third.
    with ThreadPoolExecutor(max_workers=TAG_FETCH_WORKERS) as pool:
        pages = list(pool.map(_get_events, sweep))

    misses = 0
    for tag, events in zip(sweep, pages):
        if not events:
            # An empty answer means the request failed after its retries. Several in
            # a row mean the gateway is refusing us, so stop reading the results:
            # the remaining tags were already fetched, so this only stops the parse.
            misses += 1
            # Warn once when the outage becomes clear, not on every tag after it:
            # a fully failed sweep printed fifteen identical warnings.
            if misses == CONSECUTIVE_FAILURES_BEFORE_ABORT:
                logger.bind(step="discover").warning(
                    "{} tags in a row failed; the gateway looks unreachable", misses
                )
            continue
        misses = 0
        for event in events:
            match = _to_match(event, tag, floor, horizon, seen, sport=sport)
            if match is not None:
                found.append(match)
    found.sort(key=lambda item: item.kickoff)
    logger.bind(step="discover").info(
        "found {} match(es) within {:.0f}h (swept {} tags)", len(found), window_hours, len(sweep)
    )
    return found


def _to_match(
    event: dict,
    tag: str,
    floor: datetime,
    horizon: datetime,
    seen: set[str],
    *,
    sport: str = "soccer",
) -> UpcomingMatch | None:
    """Convert one event into a match, or ``None`` when it does not qualify.

    ``seen`` is updated in place so the same fixture listed under several league
    tags is only returned once.
    """
    slug = str(event.get("slug") or "")
    title = str(event.get("title") or "")
    if not slug or slug in seen or " vs. " not in title:
        return None
    kickoff = _kickoff(event)
    if kickoff is None or not (floor <= kickoff <= horizon):
        return None
    first, second = (part.strip() for part in title.split(" vs. ", 1))
    if sport == "nba":
        # Polymarket NBA titles are "Away vs. Home" (verified live
        # 2026-12-17: "Clippers vs. Hornets", spread-home market is Hornets),
        # the reverse of soccer's "Home vs. Away".
        away, home = first, second
        # The nba tag also carries derivative events ("Kings vs. Nuggets -
        # Exact Margin") whose title is not a bare fixture; only a title that
        # is exactly "Away vs. Home" is a game.
        if " - " in home or " - " in away:
            return None
    else:
        home, away = first, second
    if not _has_moneyline(event, home, away, sport=sport):
        return None
    seen.add(slug)
    return UpcomingMatch(home_team=home, away_team=away, slug=slug, kickoff=kickoff, league=tag)


def pick_next(matches: list[UpcomingMatch], *, exclude: set[str] | None = None) -> UpcomingMatch | None:
    """Return the soonest match not in ``exclude``."""
    skip = exclude or set()
    for match in matches:
        if match.slug not in skip:
            return match
    return None


__all__ = [
    "DEFAULT_WINDOW_HOURS",
    "LEAGUE_TAGS",
    "NBA_TAGS",
    "UpcomingMatch",
    "find_upcoming",
    "pick_next",
]
