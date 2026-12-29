"""Record every signal and later settle it, so win rate can actually be measured.

A signal alone says nothing about accuracy: ``edge +0.04`` is a claim, not a
result. This module keeps a ledger so the claim can be checked:

1. every run that selected a side appends a **pending** prediction to
   ``signals/predictions.jsonl`` (match, side, model probability, the price paid,
   the kick-off time);
2. after the match finishes, ``settle`` asks Polymarket which outcome resolved and
   marks the prediction won or lost;
3. ``report`` summarises hit rate, calibration and hypothetical profit.

"Won" means the chosen outcome actually happened; profit is computed against the
ask price actually available, not the mid, so the number stays honest.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from ._compat import logger
from .models import SIDES, SignalDiagnostics

PREDICTIONS_NAME = "predictions.jsonl"
# Written off rather than never resolved: a row whose match should long since have
# ended but which Polymarket never settles must stop being retried forever.
VOID_OUTCOME = "void"
# How long after kick-off a still-unresolved match is written off.
VOID_AFTER_HOURS = 72.0
GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
# Resolution is not instant; wait this long after kick-off before checking again.
SETTLE_DELAY_HOURS = 3.0
# Below this many settled results, hit rate and ROI are noise, not evidence.
MIN_SETTLED_FOR_CONFIDENCE = 30
HTTP_ATTEMPTS = 3
HTTP_BACKOFF_SEC = 1.0


@dataclass
class Prediction:
    """One recorded signal, pending until the match resolves."""

    slug: str
    match: str
    side: str
    model_prob: float
    entry_price: float
    confidence: str
    made_at: str
    mode: str
    kelly_fraction: float = 0.0
    edge: float = 0.0
    kickoff: str | None = None
    outcome: str | None = None
    settled_at: str | None = None
    # Calibration trail: what the models said, what the market said, and the number
    # actually used to size the bet. Keeping all three lets a reliability curve be
    # drawn later (stated probability vs realised hit rate) without replaying runs.
    market_prob: float | None = None
    final_prob: float | None = None
    # Which tactics model produced the view. The model set changes over time, and
    # results from different sets must not be pooled without this tag.
    model_tag: str = ""
    # Real-stats provenance (2026-12-21): which feed backed the stats
    # agent and whether both teams matched. None = pre-feed era.
    stats_source: str = ""
    stats_matched: bool | None = None
    # Injury-feed provenance (2026-12-29 M2); None = pre-meta era.
    injuries_source: str = ""
    injuries_matched: bool | None = None

    @property
    def resolved(self) -> bool:
        """True once the outcome is known."""
        return self.outcome is not None

    @property
    def void(self) -> bool:
        """True when the match never resolved and was written off.

        Seen live: a Copa del Rey row carried slug ``cdr-por-iru-2026-10-28`` while
        its kickoff was 2026-11-04, so Polymarket never resolved it and the row
        stayed pending forever, forcing a pointless fetch every cycle.
        """
        return self.outcome == VOID_OUTCOME

    @property
    def won(self) -> bool | None:
        """True when the chosen side was the actual result; ``None`` when void."""
        if self.outcome is None or self.void:
            return None
        return self.outcome == self.side

    @property
    def profit_per_unit(self) -> float:
        """Profit per 1 unit staked, at the price actually paid."""
        if not self.resolved or self.void or self.entry_price <= 0:
            return 0.0
        return (1.0 - self.entry_price) / self.entry_price if self.won else -1.0

    def to_row(self) -> dict[str, Any]:
        """Serialise for JSONL."""
        return asdict(self)

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Prediction:
        """Rebuild from a stored row, tolerating missing optional fields."""
        known = {name: row[name] for name in cls.__dataclass_fields__ if name in row}
        return cls(**known)



def _tactics_model(diagnostics: SignalDiagnostics) -> str:
    """The model id that produced the decisive (tactics) view, or ``""``."""
    for trace in getattr(diagnostics, "agents", []) or []:
        if trace.agent == "tactics":
            return trace.model
    return ""

def _now() -> str:
    """Current UTC timestamp in ISO form."""
    return datetime.now(tz=UTC).isoformat()


def load_predictions(path: Path) -> list[Prediction]:
    """Read the ledger, skipping blank or malformed lines."""
    if not path.is_file():
        return []
    rows: list[Prediction] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            rows.append(Prediction.from_row(json.loads(stripped)))
        except (json.JSONDecodeError, TypeError):
            continue
    return rows


def save_predictions(path: Path, predictions: list[Prediction]) -> None:
    """Rewrite the ledger atomically (tmp file + replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        for prediction in predictions:
            handle.write(json.dumps(prediction.to_row(), ensure_ascii=False) + "\n")
    import os

    os.replace(tmp, path)


def record_prediction(
    diagnostics: SignalDiagnostics,
    out_dir: Path,
    *,
    kickoff: datetime | None = None,
) -> Prediction | None:
    """Append the signal to the ledger when a side was actually chosen.

    Entry price is the ask - the price that would really have been paid - so the
    later profit calculation cannot flatter itself with an unfillable mid.

    Returns:
        The recorded prediction, or ``None`` when the signal was ``none`` or this
        match already has a prediction.

    One row per match matters for the track record: re-running a fixture hours
    later often flips the chosen side (prices move), and counting both would
    double-count one match - inflating the sample and making the hit rate depend
    on how often the loop happened to revisit it.
    """
    signal = diagnostics.signal
    if signal.side == "none":
        return None
    slug = diagnostics.match.polymarket_slug or diagnostics.match.condition_id or ""
    path = out_dir / PREDICTIONS_NAME
    existing = load_predictions(path)
    if any(row.slug == slug and not row.void for row in existing):
        logger.bind(slug=slug).debug("{} already has a prediction; not recording again", slug)
        return None
    market = diagnostics.markets.get(signal.side)
    entry = market.best_ask if market is not None else signal.polymarket_mid
    prediction = Prediction(
        slug=slug,
        match=signal.match,
        side=signal.side,
        model_prob=signal.model_prob,
        entry_price=entry,
        confidence=signal.confidence,
        made_at=_now(),
        mode=diagnostics.mode,
        kelly_fraction=signal.kelly_fraction,
        edge=signal.edge,
        kickoff=kickoff.isoformat() if kickoff else None,
        market_prob=market.mid_price if market is not None else None,
        final_prob=signal.model_prob,
        model_tag=_tactics_model(diagnostics),
        stats_source=str((getattr(diagnostics, "stats_meta", None) or {}).get("source", "")),
        stats_matched=(getattr(diagnostics, "stats_meta", None) or {}).get("matched"),
        injuries_source=str((getattr(diagnostics, "injuries_meta", None) or {}).get("source", "")),
        injuries_matched=(getattr(diagnostics, "injuries_meta", None) or {}).get("matched"),
    )
    save_predictions(path, [*existing, prediction])
    logger.bind(slug=slug).info(
        "recorded prediction: {} -> {} @ {:.3f} (edge {:+.4f}, conf {})",
        signal.match, signal.side, entry, signal.edge, signal.confidence,
    )
    return prediction


def _get_json(url: str, params: dict[str, Any]) -> Any:
    """GET with retries; returns ``None`` when every attempt failed."""
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        try:
            response = httpx.get(url, params=params, timeout=60)
            if response.status_code == 200:
                return response.json()
        except Exception:
            pass
        if attempt < HTTP_ATTEMPTS:
            import time

            time.sleep(HTTP_BACKOFF_SEC * attempt)
    return None


def _parse_price_list(value: Any) -> list[float] | None:
    """Parse an ``outcomePrices`` field (list, or a JSON string as Gamma returns)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, list):
        return None
    try:
        return [float(v) for v in value]
    except (TypeError, ValueError):
        return None


def _parse_outcome_names(value: Any) -> list[str] | None:
    """Parse an ``outcomes`` field (list, or a JSON string as Gamma returns)."""
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list):
            return [str(v) for v in parsed]
    return None


def _team_name_matches(team: str, name: str) -> bool:
    """True when ``name`` is the team, allowing for a longer official name.

    Outcomes use short names (``Lakers``, ``Trail Blazers``) while a caller may
    pass the full name (``Los Angeles Lakers``); either direction may carry the
    extra words, so both suffix directions count as a match.
    """
    team_n = " ".join(team.strip().lower().split())
    name_n = " ".join(name.strip().lower().split())
    if not team_n or not name_n:
        return False
    return (
        team_n == name_n
        or team_n.endswith(" " + name_n)
        or name_n.endswith(" " + team_n)
    )


def _fetch_outcome_nba(event: dict, slug: str, home: str, away: str) -> str | None:
    """Resolve an NBA game from its moneyline market ONLY.

    Live shape (verified 2026-12-07 on 47 resolved games): the moneyline is
    the one market whose slug is the event slug, with outcomes ``[away, home]``
    as team names; an away win resolves to prices ``[1, 0]``, a home win to
    ``[0, 1]`` (winner is matched by team name below, not position). Spread markets (outcomes also team names, e.g. ``[favorite,
    underdog]``) and totals (``["Over", "Under"]``) resolve to 1.0 on their own
    first outcome just as often, so looking at ANY resolved market - as the
    soccer path does - would settle an away win as a home win whenever an
    Over/total market happened to resolve first. Only the moneyline is read,
    and only when exactly one of its two prices is ~1 and the other ~0.
    """
    for market in event.get("markets") or []:
        mslug = str(market.get("slug") or "")
        question = str(market.get("question") or "").strip()
        if mslug != slug and question.lower() not in (f"{away} vs. {home}".lower(), f"{home} vs. {away}".lower()):
            continue
        names = _parse_outcome_names(market.get("outcomes"))
        if names is not None:
            if len(names) != 2:
                continue
            if not (
                any(_team_name_matches(home, n) for n in names)
                and any(_team_name_matches(away, n) for n in names)
            ):
                continue
        prices = _parse_price_list(market.get("outcomePrices"))
        if prices is None or len(prices) != 2:
            continue
        home_idx = 1
        away_idx = 0
        if names is not None:
            for idx, name in enumerate(names):
                if _team_name_matches(home, name):
                    home_idx = idx
                if _team_name_matches(away, name):
                    away_idx = idx
        if prices[home_idx] >= 0.99 and prices[away_idx] <= 0.01:
            return "home"
        if prices[away_idx] >= 0.99 and prices[home_idx] <= 0.01:
            return "away"
        return None
    return None


def fetch_outcome(slug: str, home: str, away: str, *, sport: str = "soccer") -> str | None:
    """Ask Polymarket which side resolved, or ``None`` if still open.

    A match event publishes one binary market per outcome; the one whose YES token
    resolved to 1 identifies the winner. Draw is detected by the ``draw`` market.

    For ``sport="nba"`` only the moneyline market is consulted (see
    :func:`_fetch_outcome_nba`); spread and totals markets resolve independently
    and must never decide the game.

    Returns:
        ``"home"``, ``"draw"``, ``"away"``, or ``None`` when not yet resolved.
    """
    data = _get_json(f"{GAMMA_BASE_URL}/events", {"slug": slug})
    if not data:
        return None
    event = data[0] if isinstance(data, list) else data
    if sport == "nba":
        return _fetch_outcome_nba(event, slug, home, away)
    for market in event.get("markets") or []:
        question = str(market.get("question") or "").lower()
        prices = market.get("outcomePrices")
        if isinstance(prices, str):
            try:
                prices = json.loads(prices)
            except json.JSONDecodeError:
                continue
        if not isinstance(prices, list) or not prices:
            continue
        try:
            yes = float(prices[0])
        except (TypeError, ValueError):
            continue
        if yes < 0.99:  # only a fully resolved YES market tells us the winner
            continue
        if "draw" in question:
            return "draw"
        home_name = home.lower()
        away_name = away.lower()
        if home_name and home_name in question:
            return "home"
        if away_name and away_name in question:
            return "away"
    return None


def settle(
    path: Path,
    *,
    home_of: dict[str, str],
    away_of: dict[str, str],
    sport: str = "soccer",
) -> int:
    """Resolve every pending prediction that is old enough to have finished.

    Args:
        path: Ledger path.
        home_of: ``slug -> home team`` used to read the resolved question.
        away_of: ``slug -> away team``.
        sport: ``"soccer"`` (default) or ``"nba"``; selects the settlement
            shape (NBA reads the moneyline market only).

    Returns:
        How many predictions were settled.
    """
    predictions = load_predictions(path)
    now = datetime.now(tz=UTC)
    changed = 0
    for prediction in predictions:
        if prediction.resolved:
            continue
        if prediction.kickoff:
            try:
                kickoff = datetime.fromisoformat(prediction.kickoff)
            except ValueError:
                continue
            if now < kickoff:
                changed += _settle_one(prediction, home_of, away_of, sport=sport)
                continue
        changed += _settle_one(prediction, home_of, away_of, sport=sport)
    if changed:
        save_predictions(path, predictions)
    return changed


def _settle_one(
    prediction: Prediction,
    home_of: dict[str, str],
    away_of: dict[str, str],
    *,
    sport: str = "soccer",
) -> int:
    """Try to resolve one prediction in place; returns 1 when it changed.

    Team names come from the prediction's own ``match`` string first. The discovery
    map only covers matches still inside its look-ahead window, so a fixture that
    finished hours ago is absent from it - and without team names the resolved
    Polymarket question cannot be matched to a side, leaving the row pending
    forever.
    """
    if prediction.resolved:
        return 0
    home, away = _teams_of(prediction)
    if not home or not away:
        home = home_of.get(prediction.slug, home)
        away = away_of.get(prediction.slug, away)
    outcome = fetch_outcome(prediction.slug, home, away, sport=sport)
    if outcome is None:
        return _write_off_if_stale(prediction)
    prediction.outcome = outcome
    prediction.settled_at = _now()
    logger.bind(slug=prediction.slug).info(
        "settled {}: picked {}, actual {} -> {}",
        prediction.match, prediction.side, outcome, "WIN" if prediction.won else "LOSS",
    )
    return 1



def _write_off_if_stale(prediction: Prediction) -> int:
    """Mark a long-overdue match as void so it stops being retried forever."""
    if not prediction.kickoff:
        return 0
    try:
        kickoff = datetime.fromisoformat(prediction.kickoff)
    except ValueError:
        return 0
    if kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=UTC)
    age_hours = (datetime.now(tz=UTC) - kickoff).total_seconds() / 3600
    if age_hours < VOID_AFTER_HOURS:
        return 0
    prediction.outcome = VOID_OUTCOME
    prediction.settled_at = _now()
    logger.bind(slug=prediction.slug).warning(
        "wrote off {} after {:.0f}h with no resolution",
        prediction.match,
        age_hours,
    )
    return 1

def _teams_of(prediction: Prediction) -> tuple[str, str]:
    """Split ``"Home vs Away"`` from the stored match label."""
    label = prediction.match or ""
    if " vs. " in label:
        home, away = label.split(" vs. ", 1)
        return home.strip(), away.strip()
    if " vs " in label:
        home, away = label.split(" vs ", 1)
        return home.strip(), away.strip()
    return "", ""


@dataclass
class TrackRecord:
    """Aggregated accuracy of recorded predictions."""

    total: int = 0
    settled: int = 0
    wins: int = 0
    staked: float = 0.0
    profit: float = 0.0
    by_confidence: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    # Model set -> (wins, settled, profit). The model ids change over time, so
    # pooling results across sets would silently answer the wrong question.
    by_model: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))

    @property
    def win_rate(self) -> float | None:
        """Share of settled predictions that won."""
        return None if not self.settled else self.wins / self.settled

    @property
    def roi(self) -> float | None:
        """Return on total stake across settled predictions."""
        return None if not self.staked else self.profit / self.staked


def build_track_record(predictions: list[Prediction]) -> TrackRecord:
    """Aggregate a ledger into hit rate, ROI and per-confidence breakdown."""
    record = TrackRecord(total=len(predictions))
    for prediction in predictions:
        if not prediction.resolved:
            continue
        if prediction.void:
            continue
        record.settled += 1
        won = bool(prediction.won)
        record.wins += int(won)
        record.staked += 1.0
        record.profit += prediction.profit_per_unit
        record.by_confidence[prediction.confidence].append(int(won))
        bucket = record.by_model[prediction.model_tag or "(untagged)"]
        bucket.append(float(won))
        bucket.append(prediction.profit_per_unit)
    return record


def format_track_record(record: TrackRecord, predictions: list[Prediction]) -> str:
    """Render the track record as readable text."""
    voided = sum(1 for prediction in predictions if prediction.void)
    pending = record.total - record.settled - voided
    header = (
        f"predictions recorded : {record.total}  (settled {record.settled}, "
        f"pending {pending}"
    )
    if voided:
        # Void rows are neither settled nor pending: their match never resolved, so
        # counting them as pending overstates how much is still in flight.
        header += f", void {voided}"
    lines = ["=" * 64, header + ")"]
    if record.settled:
        rate = record.win_rate or 0.0
        roi = record.roi or 0.0
        lines.append(f"hit rate             : {rate * 100:.1f}%  ({record.wins}/{record.settled})")
        lines.append(f"hypothetical ROI     : {roi * 100:+.1f}%  on {record.staked:.0f} unit(s)")
        if record.settled < MIN_SETTLED_FOR_CONFIDENCE:
            lines.append("")
            lines.append(
                f"  CAUTION: only {record.settled} settled result(s). A single win at a low"
            )
            lines.append(
                "  price produces a huge ROI by arithmetic alone; treat nothing here as"
            )
            lines.append(
                f"  evidence until {MIN_SETTLED_FOR_CONFIDENCE}+ matches have settled."
            )
        lines.append("")
        lines.append("by confidence")
        for level in ("high", "medium", "low"):
            results = record.by_confidence.get(level, [])
            if results:
                lines.append(
                    f"  {level:<8} {sum(results)}/{len(results)} "
                    f"({sum(results) / len(results) * 100:.0f}%)"
                )
        lines.append("")
        lines.append("by model set")
        for tag in sorted(record.by_model):
            bucket = record.by_model[tag]
            wins_n = int(sum(bucket[0::2]))
            n = len(bucket) // 2
            profit = sum(bucket[1::2])
            lines.append(
                f"  {tag[:38]:40s} {wins_n}/{n} ({wins_n / n * 100:.0f}%)"
                f"  ROI {profit / n * 100:+.1f}%"
            )
        lines.append("")
        lines.append("calibration (model probability vs actual hit rate)")
        buckets: dict[str, list[int]] = defaultdict(list)
        for prediction in predictions:
            if prediction.resolved:
                buckets[f"{int(prediction.model_prob * 10) * 10}-{int(prediction.model_prob * 10) * 10 + 10}%"].append(
                    int(bool(prediction.won))
                )
        for label in sorted(buckets):
            results = buckets[label]
            lines.append(f"  model {label:<7} actual {sum(results) / len(results) * 100:5.0f}%  (n={len(results)})")
    else:
        lines.append("")
        lines.append("No settled predictions yet. Run `record` after matches finish")
        lines.append("(or let `loop` settle them automatically) to build the track record.")
    return "\n".join(lines)


__all__ = [
    "PREDICTIONS_NAME",
    "Prediction",
    "TrackRecord",
    "build_track_record",
    "fetch_outcome",
    "format_track_record",
    "load_predictions",
    "record_prediction",
    "save_predictions",
    "settle",
]

