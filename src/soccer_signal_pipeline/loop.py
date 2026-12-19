"""Continuous mode: run the pipeline over every match of the day, unattended.

``loop`` is the "leave it running" entry point. Each cycle:

1. settle any recorded prediction whose match has finished (cheap, no models);
2. discover the matches that kick off inside the window and have a moneyline;
3. run the pipeline on those not yet handled this session;
4. record whatever edge was found, then sleep and repeat.

Nothing here blocks on user input, so it can run from a scheduled task or a
terminal left open overnight.
"""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ._compat import logger
from .config import Settings
from .discover import UpcomingMatch, find_upcoming
from .errors import MarketUnavailable, PipelineError
from .polymarket import PolymarketClient
from .pipeline import run_pipeline_full
from .results import PREDICTIONS_NAME, record_prediction, settle
from .signal_writer import write_diagnostics, write_signal
from .market_log import append_market_snapshot

# Default pause between cycles. Matches rarely change in under a few minutes.
DEFAULT_CYCLE_SEC = 900.0
# httpx's own timeout does not cover DNS resolution. A stalled resolver leaves the
# cycle blocked with no socket open and no log output, which happened twice: one run
# sat for 73 minutes without a single connection. A process-wide default bounds it.
HARD_SOCKET_TIMEOUT_SEC = 60.0
# Hard ceilings on the two network phases that run before any analysis. Generous
# enough for eleven tag sweeps on a slow link, short enough that a stuck resolver
# cannot eat a whole cycle.
# Fifteen tags at the gateway's slow-but-working pace costs roughly 200-280s, so
# 420s was one hiccup away from aborting a perfectly healthy sweep. The cycle runs
# every 1800s, which leaves ample room.
DISCOVERY_DEADLINE_SEC = 700.0
SETTLE_DEADLINE_SEC = 240.0
# Hard cap per match. Without it a single hung book request or completion blocks
# the whole cycle: two runs sat for 50+ minutes each and had to be killed by the
# watchdog, which is a blunt instrument compared to skipping one match.
ANALYSIS_DEADLINE_SEC = 420.0
# Do not re-run the same match within this many hours (prices rarely move enough).
RERUN_AFTER_HOURS = 2.0
# A 'no trade' verdict rests on the model's opinion, not the price, so it is rarely
# worth re-running the four completions that produced it.
RERUN_NO_TRADE_HOURS = 8.0
# A fixture is still analysable this many minutes after kick-off (clock skew,
# a delayed start). Beyond that the agents have no live information at all.
KICKOFF_GRACE_MINUTES = 5.0
# Cap on analysis time per cycle. A slow model plus a reconcile round can spend
# minutes on one match, so sixteen would overrun the poll interval entirely.
DEFAULT_CYCLE_BUDGET_SEC = 900.0


@dataclass
class LoopStats:
    """What one continuous run achieved."""

    cycles: int = 0
    matches_checked: int = 0
    signals: int = 0
    recorded: int = 0
    settled: int = 0
    skipped: int = 0
    failures: int = 0
    handled: dict[str, float] = field(default_factory=dict)
    # Match slug -> when it was last assessed as "no trade". Re-analysing these
    # re-runs four completions to reach the same model opinion; only the price has
    # moved, so they wait much longer than a recorded match.
    no_trade: dict[str, float] = field(default_factory=dict)


def _due(
    handled: dict[str, float],
    no_trade: dict[str, float],
    slug: str,
    now: float,
) -> bool:
    """True when ``slug`` is worth analysing again.

    A recorded match is retried rarely (its signal is fixed); a match previously
    judged "no trade" waits :data:`RERUN_NO_TRADE_HOURS`, because the model view is
    what produced that verdict and it does not change in two hours.
    """
    assessed = no_trade.get(slug)
    if assessed is not None:
        return (now - assessed) >= RERUN_NO_TRADE_HOURS * 3600
    last = handled.get(slug)
    return last is None or (now - last) >= RERUN_AFTER_HOURS * 3600


DEDUPE_STATE_NAME = "dedupe_state.json"
# Entries older than this can never be due again (window is 24h), prune them.
DEDUPE_PRUNE_SEC = 48 * 3600


def _load_dedupe(out_dir: Path, stats: "LoopStats") -> None:
    """Merge persisted handled/no_trade timestamps into ``stats``.

    The VM is replaced every few hours and each restart used to re-analyse
    every due match (four model calls each) because dedupe lived only in
    memory. State is per out_dir, so soccer/shadow/NBA stay separate.
    """
    try:
        data = json.loads((out_dir / DEDUPE_STATE_NAME).read_text(encoding="utf-8"))
    except Exception:
        return
    for key, target in (("handled", stats.handled), ("no_trade", stats.no_trade)):
        for slug, ts in (data.get(key) or {}).items():
            try:
                ts = float(ts)
            except (TypeError, ValueError):
                continue
            if ts > target.get(slug, 0.0):
                target[slug] = ts


def _save_dedupe(out_dir: Path, stats: "LoopStats", now: float) -> None:
    """Persist dedupe timestamps atomically; never raises."""
    try:
        cutoff = now - DEDUPE_PRUNE_SEC
        data = {
            key: {slug: ts for slug, ts in getattr(stats, key).items() if ts >= cutoff}
            for key in ("handled", "no_trade")
        }
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp = out_dir / (DEDUPE_STATE_NAME + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(out_dir / DEDUPE_STATE_NAME)
    except Exception:
        pass


def _in_analysis_window(match: UpcomingMatch, analyse_within_hours: float | None) -> bool:
    """True when the fixture is close enough to kick-off to be worth analysing.

    Squads and injury news firm up a few hours before kick-off. A fixture analysed
    twenty hours early gives the injury agent stale information, so the opinion is
    formed on evidence that will change before the match. ``None`` disables the cap.
    """
    if analyse_within_hours is None:
        return True
    return match.hours_to_kickoff <= analyse_within_hours


def _is_pre_match(match: UpcomingMatch) -> bool:
    """True while the match has not kicked off yet.

    The agents are given pre-match evidence only - no live score, no in-play
    statistics. Analysing a fixture that started 40 minutes ago therefore compares
    a stale opinion against a market that already knows the score, which produces
    confident nonsense (a live draw quoted 0.08 "supporting" a 22% model read).
    """
    return match.hours_to_kickoff > -KICKOFF_GRACE_MINUTES / 60.0


def run_cycle(
    settings: Settings,
    out_dir: Path,
    stats: LoopStats,
    *,
    window_hours: float,
    simulate: bool,
    clock: Callable[[], float] = time.time,
    budget_sec: float = DEFAULT_CYCLE_BUDGET_SEC,
    analyse_within_hours: float | None = None,
) -> None:
    """Execute one full cycle: settle, discover, check books, analyse, record.

    ``budget_sec`` caps how long analysis may run. A slow model can spend minutes on
    one match (retries plus a reconcile round), and sixteen of those would push a
    cycle past two hours - far beyond the poll interval, so the next cycle would
    never start on time. Work left over is picked up by the following cycle.
    """
    log = logger.bind(step="loop")
    socket.setdefaulttimeout(HARD_SOCKET_TIMEOUT_SEC)
    cycle_started = clock()
    ledger = out_dir / PREDICTIONS_NAME
    home_of: dict[str, str] = {}
    away_of: dict[str, str] = {}

    tags = tuple(settings.runtime.discovery_tags or ()) or None
    upcoming = run_with_deadline(
        lambda: find_upcoming(
            window_hours=window_hours, include_started=True, tags=tags, sport=settings.sport
        ),
        DISCOVERY_DEADLINE_SEC,
        "discovery",
    )
    for match in upcoming:
        home_of[match.slug] = match.home_team
        away_of[match.slug] = match.away_team
    settled = run_with_deadline(
        lambda: settle(ledger, home_of=home_of, away_of=away_of, sport=settings.sport),
        SETTLE_DEADLINE_SEC,
        "settle",
    )
    if settled:
        stats.settled += settled
        log.info("settled {} prediction(s)", settled)
    _reconcile_live_orders(settings, out_dir, log)
    _convert_due_makers(settings, out_dir, log)

    now = clock()
    _load_dedupe(out_dir, stats)
    due = _ordered_due(upcoming, stats, now, analyse_within_hours)
    log.info(
        "cycle {}: {} match(es) in window, {} due for analysis "
        "(discovery+settle took {:.0f}s)",
        stats.cycles, len(upcoming), len(due), clock() - cycle_started,
    )
    client = PolymarketClient(_event_settings(settings), mode="live")
    deadline = now + budget_sec
    for index, match in enumerate(due):
        if clock() >= deadline:
            log.info(
                "cycle budget of {:.0f}s reached; {} match(es) deferred to the next cycle",
                budget_sec, len(due) - index,
            )
            break
        try:
            run_with_deadline(
                lambda m=match: _analyse(
                    settings, out_dir, stats, m, simulate=simulate, client=client
                ),
                ANALYSIS_DEADLINE_SEC,
                f"analyse {match.slug}",
            )
        except PhaseTimeout as exc:
            stats.failures += 1
            log.error("{} abandoned: {}", match.label, exc)
        stats.handled[match.slug] = clock()
        _save_dedupe(out_dir, stats, clock())
    _close_quietly(client)


def _ordered_due(
    upcoming: list[UpcomingMatch],
    stats: LoopStats,
    now: float,
    analyse_within_hours: float | None = None,
) -> list[UpcomingMatch]:
    """Matches still worth analysing, soonest kick-off first.

    Only pre-match fixtures inside the analysis window qualify. In-play fixtures are
    dropped because the agents hold pre-match evidence only, and far-future fixtures
    are dropped because their team news is not settled yet.
    """
    due = [
        match
        for match in upcoming
        if _due(stats.handled, stats.no_trade, match.slug, now)
        and _is_pre_match(match)
        and _in_analysis_window(match, analyse_within_hours)
    ]
    return sorted(due, key=lambda match: match.kickoff)


def _event_settings(settings: Settings) -> Settings:
    """Settings forced into event mode, which is how real fixtures resolve."""
    return settings.model_copy(
        update={"market": settings.market.model_copy(update={"mode": "event"})}
    )




class PhaseTimeout(Exception):
    """A network phase exceeded its hard deadline."""


def run_with_deadline(fn: Any, seconds: float, label: str) -> Any:
    """Run ``fn`` but give up after ``seconds``, raising :class:`PhaseTimeout`.

    Neither httpx timeouts nor ``socket.setdefaulttimeout`` bound DNS resolution:
    ``getaddrinfo`` is a blocking C call, so a stalled resolver freezes the process
    regardless of what the HTTP client asked for. That is exactly what happened
    twice - one run sat for 73 minutes, another for nearly two hours, with a single
    thread, no socket and no log line. Running the phase on a worker thread lets the
    loop abandon it and try again next cycle.
    """
    import threading

    outcome: dict[str, Any] = {}

    def target() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the main thread
            outcome["error"] = exc

    worker = threading.Thread(target=target, daemon=True, name=label)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise PhaseTimeout(f"{label} exceeded {seconds:.0f}s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


PID_FILE_NAME = "loop.pid"


def acquire_single_instance(settings: Settings) -> bool:
    """Claim the loop lock, or return ``False`` if another loop already holds it.

    A stale file from a killed run must not block a restart, so the recorded PID is
    checked for liveness first. This exists because a watchdog and a human restart
    can race: without it both processes survive and every match is analysed twice.
    """
    import os

    pid_file = Path(settings.runtime.signal_dir) / PID_FILE_NAME
    pid_file.parent.mkdir(parents=True, exist_ok=True)

    # Check-then-write is not atomic: two watchdogs firing together both saw "no
    # lock" and both started a loop, which happened on a fresh server install.
    # O_EXCL makes the create itself the claim, so exactly one process wins.
    for _ in range(2):
        try:
            handle = os.open(pid_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                other = int(pid_file.read_text(encoding="utf-8").strip())
            except (ValueError, OSError):
                other = 0
            if other and other != os.getpid() and _pid_alive(other):
                return False
            # Stale lock from a killed process: clear it and try to claim again.
            try:
                pid_file.unlink()
            except OSError:
                return False
            continue
        try:
            os.write(handle, str(os.getpid()).encode("ascii"))
        finally:
            os.close(handle)
        return True
    return False


def _pid_alive(pid: int) -> bool:
    """True when a process with ``pid`` exists (Windows-safe liveness probe)."""
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True

def _close_quietly(client: object) -> None:
    """Release the cycle's HTTP client, ignoring a client without ``close``.

    One client per cycle without closing leaks a connection pool every twenty
    minutes; over a multi-day run that is thousands of sockets.
    """
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # a failed close must never abort the cycle
            logger.bind(step="loop").debug("ignoring error while closing the client")

def _already_recorded(out_dir: Path, slug: str) -> bool:
    """True when this match already has a prediction in the ledger.

    Checked before any model call. ``record_prediction`` dedups at the end, but by
    then four completions have already been spent re-analysing a match whose signal
    is fixed - one cycle wasted 44 calls this way because every due match had
    already been recorded.
    """
    from .results import PREDICTIONS_NAME, load_predictions

    # A void row means the fixture never resolved; Polymarket reuses the slug when
    # the match is rescheduled, so a live fixture must not stay blocked by it.
    return any(
        row.slug == slug and not row.void
        for row in load_predictions(out_dir / PREDICTIONS_NAME)
    )


def _precheck(
    client: PolymarketClient, match: UpcomingMatch, settings: Settings
) -> str | None:
    """Fetch the books and return why the match is untradeable, or ``None``.

    This runs before any model call on purpose: a match whose books are all
    rejected would waste four completions and ~60 s to learn nothing.
    """
    from .decision import rejection_reason
    from .models import MatchRequest

    request = MatchRequest(
        home_team=match.home_team, away_team=match.away_team, polymarket_slug=match.slug
    )
    try:
        books = client.get_market_snapshots(request)
    except MarketUnavailable as exc:
        return f"no books: {exc}"
    allowed = settings.decision.allow_sides
    reasons = {
        side: (
            f"side not in allow_sides {allowed}"
            if allowed and side not in allowed
            else rejection_reason(side, snapshot, settings)
        )
        for side, snapshot in books.items()
    }
    if all(reason is not None for reason in reasons.values()):
        detail = "; ".join(f"{side}: {why}" for side, why in reasons.items())
        return f"no tradable side ({detail})"
    return None


def _analyse(
    settings: Settings,
    out_dir: Path,
    stats: LoopStats,
    match: UpcomingMatch,
    *,
    simulate: bool,
    client: PolymarketClient,
) -> None:
    """Check the ledger and the book, then run the pipeline and record the result."""
    log = logger.bind(match=match.label, slug=match.slug)
    stats.matches_checked += 1
    if _already_recorded(out_dir, match.slug):
        stats.skipped += 1
        log.info("{} skipped: already has a prediction (no model calls)", match.label)
        return
    blocked = _precheck(client, match, _event_settings(settings))
    if blocked is not None:
        stats.skipped += 1
        log.info("{} skipped: {} (no model calls)", match.label, blocked)
        return
    result = _run_match(settings, match, simulate=simulate, log=log)
    if result is None:
        stats.failures += 1
        return
    signal, diagnostics = result
    stats.signals += 1
    write_signal(signal, out_dir)
    write_diagnostics(diagnostics, out_dir)
    append_market_snapshot(
        diagnostics.match, diagnostics.markets, out_dir, mode=diagnostics.mode
    )
    prediction = record_prediction(diagnostics, out_dir, kickoff=match.kickoff)
    if prediction is not None:
        stats.recorded += 1
        log.info(
            "{} -> {} edge {:+.4f} (kicks off in {:.1f}h)",
            match.label, signal.side, signal.edge, match.hours_to_kickoff,
        )
        _record_live_intent(settings, out_dir, prediction, diagnostics, match, client, log)
    else:
        stats.no_trade[match.slug] = time.time()
        log.info("{} -> no trade", match.label)


def _record_live_intent(settings, out_dir, prediction, diagnostics, match, client, log) -> None:
    """Write the live-order intent for a recorded signal. Never raises.

    A trader failure must not lose the simulation record or kill the loop,
    so every error is caught and logged. In log-only mode this only appends
    one row to ``signals/live_orders.jsonl``; in live mode it places the order
    after the safety rails (or records why it was blocked).
    """
    if not settings.live.enabled:
        return
    try:
        from .live_trading import LiveTrader
        from .models import MatchRequest

        request = MatchRequest(
            home_team=match.home_team, away_team=match.away_team, polymarket_slug=match.slug
        )
        try:
            token_id, is_position = client.resolve_side_asset(request, prediction.side)
        except Exception as exc:  # token resolution is best-effort in log-only
            token_id = None
            is_position = False
            log.warning("live intent: token unresolved for {}: {}", prediction.slug, exc)
        snapshot = diagnostics.markets.get(prediction.side)
        intent = LiveTrader(settings.live, out_dir).on_signal(
            prediction, snapshot, token_id, is_position=is_position
        )
        if intent is not None:
            log.info(
                "live intent ({}): {} -> {} @ {:.3f} x {:.2f} shares (${:.2f})",
                intent.mode, prediction.match, prediction.side,
                intent.limit_price, intent.shares, intent.size_usdc,
            )
    except Exception as exc:
        log.warning("live intent failed for {}: {}", prediction.slug, exc)


def _reconcile_live_orders(settings, out_dir, log) -> None:
    """Refresh placed live orders after the cycle's settle step. Never raises.

    Only live mode has placed orders; in log-only the trader finds no row
    with an order id and builds no client, so this is a no-op. Runs every
    cycle (not only when something settled) so an order placed while the loop
    was dead still gets its realised P&L once its prediction settles.
    """
    try:
        from .live_trading import LiveTrader

        summary = LiveTrader(settings.live, out_dir).reconcile()
        if summary.get("updated"):
            log.info("live reconcile: refreshed {} order(s)", summary["updated"])
        for error in summary.get("errors", []):
            log.warning("live reconcile: {}", error)
    except Exception as exc:
        log.warning("live reconcile failed: {}", exc)


def _convert_due_makers(settings, out_dir, log) -> None:
    """Convert resting maker orders near kickoff to market buys. Never raises.

    Runs every cycle after reconcile (Ryan 2026-12-10): a resting order
    still unfilled 30 min before kickoff is cancelled and re-bought at the
    best ask, capped at entry + $0.02. Only live mode with maker_mode on
    does anything; log-only is a no-op.
    """
    try:
        from .live_trading import LiveTrader

        summary = LiveTrader(settings.live, out_dir).convert_due_makers()
        if summary.get("converted"):
            log.info("maker->market: converted {} order(s)", summary["converted"])
        for skipped in summary.get("skipped", []):
            log.info("maker->market: skipped: {}", skipped)
        for error in summary.get("errors", []):
            log.warning("maker->market: {}", error)
    except Exception as exc:
        log.warning("maker->market conversion failed: {}", exc)
def _run_match(
    settings: Settings, match: UpcomingMatch, *, simulate: bool, log: Any
) -> tuple[Any, Any] | None:
    """Run one match in event mode with live books; ``None`` when it fails."""
    from .models import MatchRequest

    event_settings = settings.model_copy(
        update={"market": settings.market.model_copy(update={"mode": "event"})}
    )
    request = MatchRequest(
        home_team=match.home_team, away_team=match.away_team, polymarket_slug=match.slug
    )
    try:
        return run_pipeline_full(request, event_settings, simulate=simulate, live_book=True)
    except PipelineError as exc:
        log.error("{} failed: {}", match.label, exc)
        return None


def run_loop(
    settings: Settings,
    out_dir: Path,
    *,
    window_hours: float,
    simulate: bool,
    cycles: int,
    interval_sec: float = DEFAULT_CYCLE_SEC,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    analyse_within_hours: float | None = None,
) -> LoopStats:
    """Run ``cycles`` analysis passes, pausing ``interval_sec`` between them.

    ``cycles=0`` runs until interrupted. A cycle that raises counts as a failure
    and the loop continues, so one bad match cannot end an unattended run.

    Returns:
        Aggregate statistics for the whole run.
    """
    log = logger.bind(step="loop")
    stats = LoopStats()
    total = cycles if cycles > 0 else -1
    log.info(
        "loop start: window {:.0f}h, every {:.0f}s, {} cycle(s)",
        window_hours, interval_sec, "unlimited" if total < 0 else total,
    )
    while total < 0 or stats.cycles < total:
        stats.cycles += 1
        _safe_cycle(settings, out_dir, stats, window_hours, simulate, clock, analyse_within_hours)
        if total < 0 or stats.cycles < total:
            log.info("sleeping {:.0f}s before the next cycle", interval_sec)
            sleeper(interval_sec)
    log.info(
        "loop done: {} cycle(s), {} checked, {} skipped, {} signals, {} recorded, "
        "{} settled, {} failure(s)",
        stats.cycles, stats.matches_checked, stats.skipped, stats.signals,
        stats.recorded, stats.settled, stats.failures,
    )
    return stats


def _safe_cycle(
    settings: Settings,
    out_dir: Path,
    stats: LoopStats,
    window_hours: float,
    simulate: bool,
    clock: Callable[[], float],
    analyse_within_hours: float | None = None,
) -> None:
    """Run one cycle, turning any crash into a counted failure."""
    try:
        run_cycle(
            settings, out_dir, stats,
            window_hours=window_hours, simulate=simulate, clock=clock,
            analyse_within_hours=analyse_within_hours,
        )
    except PhaseTimeout as exc:
        stats.failures += 1
        logger.bind(step="loop").error(
            "cycle {} abandoned a stalled network phase: {}", stats.cycles, exc
        )
    except Exception as exc:  # a single bad cycle must not kill the loop
        stats.failures += 1
        logger.bind(step="loop").exception("cycle {} crashed: {}", stats.cycles, exc)


__all__ = [
    "DEFAULT_CYCLE_SEC",
    "LoopStats",
    "acquire_single_instance",
    "run_cycle",
    "run_loop",
]










