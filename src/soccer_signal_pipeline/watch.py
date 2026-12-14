"""Book-only polling: record order books over time without any model calls.

A backtest needs the *same* market observed at several points before kick-off.
Running the full pipeline for that would burn tokens on every tick, so ``watch``
does the cheap half only: resolve the event, read the top of book, append to the
market log. Zero LLM cost, arbitrarily many samples.

Two sampling modes:

* one sweep      - useful from a scheduled task / cron;
* N sweeps       - poll every ``interval`` seconds for ``rounds`` rounds, then stop.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from ._compat import logger
from .config import Settings
from .errors import MarketUnavailable
from .market_log import append_market_snapshot
from .models import SIDES, MarketSnapshot, MatchRequest
from .polymarket import GAMMA_BASE_URL, PolymarketClient, match_sides_to_markets

WATCH_MODE = "live"
TARGET_SEPARATOR = "|"
TARGET_FIELDS = 3
TIME_FORMAT_HINT = "Home team|Away team|event-slug"
# Real match events publish per-side market slugs (``...-gal``) that only the
# event resolver can map, so watching always uses event mode.
WATCH_MARKET_MODE = "event"
# Discovery defaults. Football books are thin: the best observed match showed a
# top-of-book size of ~265, so a high floor would filter out everything.
DEFAULT_MIN_LIQUIDITY = 0.0
# Sorting options for discovery.
SORT_SOONEST = "soonest"
SORT_LIQUIDITY = "liquidity"
# Reading a book is a network round-trip, so a sweep inspects at most this many
# candidate events before giving up (a strict filter can otherwise walk hundreds).
DEFAULT_SCAN_LIMIT = 40
# Gamma caps a page at this size; more than one page is rarely worth the latency.
EVENT_PAGE_SIZE = 200


def watch_settings(settings: Settings) -> Settings:
    """Settings forced into ``event`` market mode for book sampling."""
    return settings.model_copy(
        update={"market": settings.market.model_copy(update={"mode": WATCH_MARKET_MODE})}
    )


@dataclass
class WatchTarget:
    """One match to sample."""

    home_team: str
    away_team: str
    slug: str

    def request(self) -> MatchRequest:
        """Build the match request this target describes."""
        return MatchRequest(
            home_team=self.home_team, away_team=self.away_team, polymarket_slug=self.slug
        )


@dataclass
class WatchResult:
    """Outcome of one sampling round."""

    sampled: dict[str, dict[str, MarketSnapshot]] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """True when at least one market produced a book."""
        return bool(self.sampled)


def parse_targets(raw: Sequence[str]) -> list[WatchTarget]:
    """Parse ``"Home|Away|slug"`` strings into targets.

    Raises:
        ValueError: A line does not have exactly three non-empty fields.
    """
    targets: list[WatchTarget] = []
    for line in raw:
        parts = [part.strip() for part in line.split(TARGET_SEPARATOR)]
        if len(parts) != TARGET_FIELDS or not all(parts):
            raise ValueError(f"invalid target {line!r}; expected '{TIME_FORMAT_HINT}'")
        targets.append(WatchTarget(home_team=parts[0], away_team=parts[1], slug=parts[2]))
    return targets


def discover_targets(
    client: PolymarketClient,
    *,
    limit: int,
    min_liquidity: float = DEFAULT_MIN_LIQUIDITY,
    sort_by: str = SORT_SOONEST,
    max_spread: float | None = None,
    scan_limit: int = DEFAULT_SCAN_LIMIT,
) -> list[WatchTarget]:
    """Live soccer events whose side books pass the filters and are worth sampling.

    ``min_liquidity`` skips thin books, ``max_spread`` drops 0.001/0.999 placeholder
    books, ``sort_by`` picks kick-off order or densest first, and ``scan_limit``
    caps the number of candidates inspected (each one is a network round-trip).
    """
    events = httpx.get(
        f"{GAMMA_BASE_URL}/events",
        params={"limit": EVENT_PAGE_SIZE, "closed": "false", "tag_slug": "soccer",
                "order": "endDate", "ascending": "true"},
        timeout=60,
    ).json()
    options = _DiscoverOptions(limit, min_liquidity, sort_by, max_spread, scan_limit)
    scored = _collect_events(client, events, options)
    if sort_by == SORT_LIQUIDITY:
        scored.sort(key=lambda item: item[0], reverse=True)
    else:
        scored.sort(key=lambda item: item[1])
    return [target for _score, _end, target in scored[:limit]]


@dataclass(frozen=True)
class _DiscoverOptions:
    """Filter settings for one discovery sweep."""

    limit: int
    min_liquidity: float
    sort_by: str
    max_spread: float | None
    scan_limit: int


def _collect_events(
    client: PolymarketClient, events: list[dict], options: _DiscoverOptions
) -> list[tuple[float, str, WatchTarget]]:
    """Read candidate books until enough pass or the scan cap is hit."""
    log = logger.bind(step="watch")
    scored: list[tuple[float, str, WatchTarget]] = []
    inspected = 0
    for event in events:
        title = str(event.get("title") or "")
        if " vs. " not in title:
            continue
        inspected += 1
        if inspected > options.scan_limit:
            log.info("scan limit {} reached; stopping discovery early", options.scan_limit)
            break
        candidate = _scored_event(
            client, event, title, options.min_liquidity, options.max_spread
        )
        if candidate is None:
            continue
        scored.append(candidate)
        # Stop as soon as enough targets are found when ordering by kick-off; a
        # liquidity ranking needs the full (bounded) sweep to compare candidates.
        if options.sort_by != SORT_LIQUIDITY and len(scored) >= options.limit:
            break
    return scored


def _scored_event(
    client: PolymarketClient,
    event: dict,
    title: str,
    min_liquidity: float,
    max_spread: float | None,
) -> tuple[float, str, WatchTarget] | None:
    """Read one candidate event's books; ``None`` when it fails a filter."""
    home, away = (part.strip() for part in title.split(" vs. ", 1))
    target = WatchTarget(home_team=home, away_team=away, slug=str(event.get("slug") or ""))
    score = _book_quality(client, target, min_liquidity, max_spread)
    if score is None:
        return None
    return score, str(event.get("endDate") or ""), target


def _book_quality(
    client: PolymarketClient,
    target: WatchTarget,
    min_liquidity: float,
    max_spread: float | None,
) -> float | None:
    """Best side liquidity for ``target``, or ``None`` when it fails a filter.

    A single number stands in for "how tradeable is this event": the largest
    top-of-book size among its sides. Spreads are checked separately because a
    deep book quoted 0.001/0.999 is still untradeable.
    """
    try:
        books = client.get_market_snapshots(target.request())
    except (MarketUnavailable, ValueError):
        return None
    if not books:
        return None
    best_liquidity = max(snapshot.liquidity for snapshot in books.values())
    if best_liquidity < min_liquidity:
        return None
    if max_spread is not None:
        tightest = min(snapshot.spread for snapshot in books.values())
        if tightest > max_spread:
            return None
    return best_liquidity


def sample_once(client: PolymarketClient, targets: Sequence[WatchTarget]) -> WatchResult:
    """Read every target's books once (books only; no model calls)."""
    log = logger.bind(step="watch")
    result = WatchResult()
    for target in targets:
        req = target.request()
        try:
            books = client.get_market_snapshots(req)
        except MarketUnavailable as exc:
            result.failures[target.slug] = str(exc)
            log.warning("{} ({}): {}", req.label, target.slug, exc)
            continue
        result.sampled[target.slug] = books
        log.info(
            "{}: {}", req.label,
            ", ".join(
                f"{side} {snap.mid_price:.3f} (sp {snap.spread:.3f})"
                for side, snap in books.items()
            ),
        )
    return result


def record_round(result: WatchResult, targets: Sequence[WatchTarget], out_dir: Path) -> int:
    """Append one round of books to the market log; returns the lines written."""
    by_slug = {target.slug: target for target in targets}
    written = 0
    for slug, books in result.sampled.items():
        target = by_slug[slug]
        append_market_snapshot(target.request(), books, out_dir, mode=WATCH_MODE, slug=slug)
        written += sum(1 for side in SIDES if side in books)
    return written


def run_watch(
    settings: Settings,
    targets: Sequence[WatchTarget],
    out_dir: Path,
    *,
    rounds: int,
    interval_sec: float,
    client: PolymarketClient | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> WatchResult:
    """Poll the targets ``rounds`` times, appending every sweep to the market log.

    Args:
        settings: Configuration; the client is built in live mode from here.
        targets: Matches to sample.
        out_dir: Signal directory where ``market_log.jsonl`` lives.
        rounds: Number of sweeps, at least 1.
        interval_sec: Pause between sweeps.
        client: Optional pre-built client (tests).
        sleeper: Injected sleep function (tests).

    Returns:
        The result of the final round.
    """
    log = logger.bind(step="watch")
    client = client or PolymarketClient(watch_settings(settings), mode="live")
    total = max(1, rounds)
    last = WatchResult()
    for index in range(1, total + 1):
        last = sample_once(client, targets)
        written = record_round(last, targets, out_dir)
        log.info(
            "round {}/{}: {} market(s) sampled, {} line(s) logged",
            index, total, len(last.sampled), written,
        )
        if index < total:
            sleeper(interval_sec)
    return last


__all__ = [
    "WATCH_MODE",
    "WatchResult",
    "WatchTarget",
    "discover_targets",
    "parse_targets",
    "record_round",
    "run_watch",
    "sample_once",
]
