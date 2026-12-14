"""Prediction ledger: recording, settling, win rate and continuous mode."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from soccer_signal_pipeline.loop import LoopStats, run_loop
from soccer_signal_pipeline.models import MatchRequest
from soccer_signal_pipeline.results import (
    PREDICTIONS_NAME,
    Prediction,
    build_track_record,
    format_track_record,
    load_predictions,
    record_prediction,
    save_predictions,
    settle,
)

from .conftest import make_market, make_signal
from soccer_signal_pipeline.models import (
    AgentTrace,
    ConsensusResult,
    MarketSnapshot,
    ProbTriple,
    SignalDiagnostics,
)


def _diagnostics(
    side: str = "home",
    price: float = 0.43,
    mode: str = "simulate",
    edge: float = 0.04,
    slug: str = "slug-1",
) -> SignalDiagnostics:
    """Build diagnostics around one signal."""
    signal = make_signal(side=side, polymarket_mid=price, edge=edge, confidence="high")
    consensus = ConsensusResult(
        model_probs=ProbTriple(home=0.47, draw=0.28, away=0.25),
        confidence="high",
        divergence={"home": 0.01, "draw": 0.01, "away": 0.0},
        note="agree",
    )
    return SignalDiagnostics(
        signal=signal,
        match=MatchRequest(home_team="USA", away_team="Mexico", polymarket_slug=slug),
        generated_at=datetime.now(tz=UTC),
        mode=mode,  # type: ignore[arg-type]
        agents=[
            AgentTrace(agent="tactics", provider="openrouter", model="m", elapsed_ms=1.0)
        ],
        key_reasons=["x"],
        consensus=consensus,
        divergence_per_side={"home": 0.01, "draw": 0.01, "away": 0.0},
        markets={
            "home": make_market(price),
            "draw": make_market(0.28),
            "away": make_market(0.25),
        },
    )


def test_no_trade_is_not_recorded(tmp_path: Path) -> None:
    """A 'none' signal is not a prediction and must not enter the ledger."""
    assert record_prediction(_diagnostics(side="none"), tmp_path) is None
    assert load_predictions(tmp_path / PREDICTIONS_NAME) == []


def test_prediction_is_recorded_at_the_ask(tmp_path: Path) -> None:
    """Entry price is what would actually be paid, not the mid."""
    diag = _diagnostics()
    prediction = record_prediction(diag, tmp_path)
    assert prediction is not None
    assert prediction.side == "home"
    assert prediction.entry_price == pytest.approx(diag.markets["home"].best_ask)
    assert prediction.slug == "slug-1"
    assert not prediction.resolved


def test_ledger_accumulates_across_matches(tmp_path: Path) -> None:
    """Different matches append; the ledger is not overwritten."""
    record_prediction(_diagnostics(), tmp_path)
    record_prediction(_diagnostics(slug="slug-2", side="draw", price=0.28), tmp_path)
    rows = load_predictions(tmp_path / PREDICTIONS_NAME)
    assert len(rows) == 2
    assert [r.slug for r in rows] == ["slug-1", "slug-2"]


def test_same_match_is_recorded_only_once(tmp_path: Path) -> None:
    """Re-analysing a fixture must not double-count it.

    The loop revisits matches after a couple of hours; prices move, so the chosen
    side can flip. Recording both would double the sample for one match and make
    the hit rate depend on how often the loop happened to revisit it.
    """
    first = record_prediction(_diagnostics(), tmp_path)
    again = record_prediction(_diagnostics(side="draw", price=0.28), tmp_path)
    assert first is not None
    assert again is None
    rows = load_predictions(tmp_path / PREDICTIONS_NAME)
    assert len(rows) == 1
    assert rows[0].side == "home"


def test_malformed_ledger_lines_are_skipped(tmp_path: Path) -> None:
    """A corrupt line cannot break the reader."""
    path = tmp_path / PREDICTIONS_NAME
    record_prediction(_diagnostics(), tmp_path)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("{not json\n\n")
    assert len(load_predictions(path)) == 1


def test_win_and_loss_profit_math() -> None:
    """Profit is computed from the price paid, so a win pays (1-p)/p."""
    won = Prediction("s", "m", "home", 0.5, 0.40, "high", "t", "simulate", outcome="home")
    lost = Prediction("s", "m", "home", 0.5, 0.40, "high", "t", "simulate", outcome="away")
    assert won.won is True
    assert won.profit_per_unit == pytest.approx((1 - 0.40) / 0.40)
    assert lost.won is False
    assert lost.profit_per_unit == pytest.approx(-1.0)
    pending = Prediction("s", "m", "home", 0.5, 0.40, "high", "t", "simulate")
    assert pending.won is None
    assert pending.profit_per_unit == 0.0


def test_track_record_hit_rate_and_roi() -> None:
    """Hit rate counts settled rows only; ROI uses the stake actually risked."""
    predictions = [
        Prediction("s1", "m", "home", 0.6, 0.50, "high", "t", "simulate", outcome="home"),
        Prediction("s2", "m", "home", 0.6, 0.50, "high", "t", "simulate", outcome="away"),
        Prediction("s3", "m", "draw", 0.3, 0.25, "medium", "t", "simulate"),  # pending
    ]
    record = build_track_record(predictions)
    assert record.total == 3
    assert record.settled == 2
    assert record.wins == 1
    assert record.win_rate == pytest.approx(0.5)
    assert record.staked == pytest.approx(2.0)
    assert record.profit == pytest.approx(1.0 + (-1.0))
    assert record.roi == pytest.approx(0.0)


def test_track_record_breaks_down_by_confidence() -> None:
    """Confidence buckets show whether 'high' really is better."""
    predictions = [
        Prediction("s1", "m", "home", 0.6, 0.5, "high", "t", "simulate", outcome="home"),
        Prediction("s2", "m", "home", 0.6, 0.5, "low", "t", "simulate", outcome="away"),
    ]
    record = build_track_record(predictions)
    assert record.by_confidence["high"] == [1]
    assert record.by_confidence["low"] == [0]
    text = format_track_record(record, predictions)
    assert "by confidence" in text
    assert "high" in text


def test_empty_track_record_is_explained() -> None:
    """No settled rows produces guidance, not a division by zero."""
    text = format_track_record(build_track_record([]), [])
    assert "No settled predictions yet" in text


def test_settle_marks_a_resolved_prediction(tmp_path: Path, monkeypatch) -> None:
    """A finished match is graded from the resolved outcome."""
    path = tmp_path / PREDICTIONS_NAME
    pred = Prediction(
        "slug-1", "USA vs Mexico", "home", 0.6, 0.5, "high",
        datetime.now(tz=UTC).isoformat(), "simulate",
        kickoff=(datetime.now(tz=UTC) - timedelta(hours=4)).isoformat(),
    )
    save_predictions(path, [pred])
    monkeypatch.setattr(
        "soccer_signal_pipeline.results.fetch_outcome", lambda slug, home, away, **_kw: "home"
    )
    assert settle(path, home_of={"slug-1": "USA"}, away_of={"slug-1": "Mexico"}) == 1
    rows = load_predictions(path)
    assert rows[0].outcome == "home"
    assert rows[0].won is True
    # settling twice does not change anything
    assert settle(path, home_of={}, away_of={}) == 0


def test_settle_leaves_open_matches_pending(tmp_path: Path, monkeypatch) -> None:
    """An unresolved market stays pending instead of being guessed."""
    path = tmp_path / PREDICTIONS_NAME
    save_predictions(path, [Prediction("s", "m", "home", 0.6, 0.5, "high", "t", "simulate")])
    monkeypatch.setattr(
        "soccer_signal_pipeline.results.fetch_outcome", lambda slug, home, away, **_kw: None
    )
    assert settle(path, home_of={}, away_of={}) == 0
    assert load_predictions(path)[0].outcome is None


def test_settle_uses_the_stored_match_label(tmp_path: Path, monkeypatch) -> None:
    """Team names come from the prediction itself, not the discovery window.

    A fixture that finished hours ago is outside ``find_upcoming``'s look-ahead
    window, so the maps passed in are empty. Without parsing the stored label the
    resolved Polymarket question could not be matched to a side and the row would
    stay pending forever - which is exactly what happened on the first live run.
    """
    path = tmp_path / PREDICTIONS_NAME
    save_predictions(path, [
        Prediction(
            "por-mor-ama-2026-10-31", "Moreirense FC vs CF Estrela da Amadora",
            "home", 0.5, 0.22, "medium", "t", "simulate", outcome=None,
        )
    ])
    seen: dict[str, str] = {}

    def capture(slug, home, away, **_kw):
        seen["home"] = home
        seen["away"] = away
        return "home"

    monkeypatch.setattr("soccer_signal_pipeline.results.fetch_outcome", capture)
    # Empty maps on purpose: the match is no longer in the discovery window.
    assert settle(path, home_of={}, away_of={}) == 1
    assert seen == {"home": "Moreirense FC", "away": "CF Estrela da Amadora"}
    assert load_predictions(path)[0].won is True


def test_settle_falls_back_to_the_provided_maps(tmp_path: Path, monkeypatch) -> None:
    """A label that cannot be split still settles using the caller's maps."""
    path = tmp_path / PREDICTIONS_NAME
    save_predictions(path, [
        Prediction("s1", "unlabelled", "draw", 0.3, 0.2, "low", "t", "simulate")
    ])
    monkeypatch.setattr(
        "soccer_signal_pipeline.results.fetch_outcome",
        lambda slug, home, away, **_kw: "draw" if home == "A" else None,
    )
    assert settle(path, home_of={"s1": "A"}, away_of={"s1": "B"}) == 1


def test_fetch_outcome_reads_resolved_prices(monkeypatch) -> None:
    """The side whose YES token resolved to 1 is the winner."""
    event = {
        "markets": [
            {"question": "Will USA win on 2026-11-01?", "outcomePrices": "[1, 0]"},
            {"question": "Will the match end in a draw?", "outcomePrices": "[0, 1]"},
        ]
    }
    monkeypatch.setattr(
        "soccer_signal_pipeline.results._get_json", lambda url, params: [event]
    )
    from soccer_signal_pipeline.results import fetch_outcome

    assert fetch_outcome("s", "USA", "Mexico") == "home"


def test_fetch_outcome_ignores_unresolved(monkeypatch) -> None:
    """A market still trading (price 0.5) has no outcome yet."""
    event = {"markets": [{"question": "Will USA win?", "outcomePrices": "[0.55, 0.45]"}]}
    monkeypatch.setattr(
        "soccer_signal_pipeline.results._get_json", lambda url, params: [event]
    )
    from soccer_signal_pipeline.results import fetch_outcome

    assert fetch_outcome("s", "USA", "Mexico") is None


def test_loop_runs_the_requested_number_of_cycles(tmp_path: Path, monkeypatch) -> None:
    """loop honours --cycles and sleeps only between cycles."""
    from soccer_signal_pipeline.config import load_settings

    from .conftest import PROJECT_ROOT

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    sleeps: list[float] = []
    cycles: list[int] = []

    def fake_cycle(settings, out_dir, stats, *, window_hours, simulate, clock,
                   analyse_within_hours=None):
        cycles.append(stats.cycles)

    monkeypatch.setattr("soccer_signal_pipeline.loop.run_cycle", fake_cycle)
    monkeypatch.setattr("soccer_signal_pipeline.loop.find_upcoming", lambda **_kw: [])
    stats = run_loop(
        settings, tmp_path, window_hours=24, simulate=False, cycles=3,
        interval_sec=7, sleeper=sleeps.append,
    )
    assert isinstance(stats, LoopStats)
    assert cycles == [1, 2, 3]
    assert sleeps == [7, 7]


def test_in_play_matches_are_not_analysed() -> None:
    """A fixture already in progress must be dropped before any model call.

    The agents receive pre-match evidence only, so analysing an in-play fixture
    compares a stale opinion against a market that already knows the score. A live
    draw quoted at 0.08 once "supported" a 22% pre-match read, producing a
    confident +0.14 edge that was pure fiction.
    """
    from soccer_signal_pipeline.discover import UpcomingMatch
    from soccer_signal_pipeline.loop import _is_pre_match, _ordered_due

    now = datetime.now(tz=UTC)
    upcoming = [
        UpcomingMatch("Soon", "FC", "soon", now + timedelta(hours=2), "epl"),
        UpcomingMatch("Live", "FC", "live", now - timedelta(minutes=40), "epl"),
    ]
    assert _is_pre_match(upcoming[0]) is True
    assert _is_pre_match(upcoming[1]) is False
    assert [m.slug for m in _ordered_due(upcoming, __import__("soccer_signal_pipeline.loop", fromlist=["LoopStats"]).LoopStats(), now.timestamp())] == ["soon"]


def test_a_just_started_match_keeps_a_small_grace() -> None:
    """Clock skew or a delayed kick-off must not drop a fixture instantly."""
    from soccer_signal_pipeline.discover import UpcomingMatch
    from soccer_signal_pipeline.loop import _is_pre_match

    now = datetime.now(tz=UTC)
    assert _is_pre_match(UpcomingMatch("A", "B", "s", now - timedelta(minutes=2), "epl")) is True


def test_loop_survives_a_crashing_cycle(tmp_path: Path, monkeypatch) -> None:
    """One bad cycle must not kill an unattended run."""
    from soccer_signal_pipeline.config import load_settings

    from .conftest import PROJECT_ROOT

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)

    def boom(*_a, **_kw):
        raise RuntimeError("network died")

    monkeypatch.setattr("soccer_signal_pipeline.loop.run_cycle", boom)
    stats = run_loop(
        settings, tmp_path, window_hours=24, simulate=False, cycles=2,
        interval_sec=0, sleeper=lambda _s: None,
    )
    assert stats.failures == 2
    assert stats.cycles == 2


def test_cycle_budget_defers_remaining_matches(tmp_path: Path, monkeypatch) -> None:
    """A slow cycle must stop starting new matches so the next one can run.

    A model taking minutes per match (retries plus reconcile) would otherwise push
    one cycle past two hours, and the poll interval would never be honoured.
    """
    import soccer_signal_pipeline.loop as loop_mod
    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.discover import UpcomingMatch

    from .conftest import PROJECT_ROOT

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    now = datetime.now(tz=UTC)
    matches = [
        UpcomingMatch(f"H{i}", f"A{i}", f"s{i}", now + timedelta(hours=i + 1), "epl")
        for i in range(5)
    ]
    analysed: list[str] = []
    ticks = {"t": 0.0}

    def fake_analyse(_settings, _out, _stats, match, **_kw):
        analysed.append(match.slug)
        ticks["t"] += 400.0  # each match eats 400 s

    monkeypatch.setattr(loop_mod, "find_upcoming", lambda **_kw: matches)
    monkeypatch.setattr(loop_mod, "settle", lambda *_a, **_kw: 0)
    monkeypatch.setattr(loop_mod, "PolymarketClient", lambda *_a, **_kw: None)
    monkeypatch.setattr(loop_mod, "_analyse", fake_analyse)

    loop_mod.run_cycle(
        settings, tmp_path, loop_mod.LoopStats(),
        window_hours=24, simulate=True,
        clock=lambda: ticks["t"], budget_sec=900.0,
    )
    # The budget is checked BEFORE each match: 0, 400 and 800 s are all under the
    # 900 s deadline, so three start; the fourth would begin past it and is deferred.
    assert analysed == ["s0", "s1", "s2"]

def test_already_recorded_match_skips_before_any_model_call(tmp_path, monkeypatch) -> None:
    """A match already in the ledger must not be re-analysed.

    Observed live: one cycle analysed 11 matches that all already had predictions,
    spending roughly 44 completions to record nothing. The ledger check now runs
    before the pipeline, so the cost is zero.
    """
    import soccer_signal_pipeline.loop as loop_mod
    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.discover import UpcomingMatch
    from soccer_signal_pipeline.results import PREDICTIONS_NAME, Prediction, save_predictions

    from .conftest import PROJECT_ROOT

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    save_predictions(
        tmp_path / PREDICTIONS_NAME,
        [Prediction("done", "Done FC vs Other FC", "home", 0.5, 0.4, "high", "t", "simulate")],
    )
    called: list[str] = []
    monkeypatch.setattr(loop_mod, "_precheck", lambda *a, **k: called.append("precheck") or None)
    monkeypatch.setattr(loop_mod, "_run_match", lambda *a, **k: called.append("pipeline") or None)

    match = UpcomingMatch("Done", "FC", "done", datetime.now(tz=UTC) + timedelta(hours=2), "epl")
    stats = loop_mod.LoopStats()
    loop_mod._analyse(
        settings, tmp_path, stats, match, simulate=True, client=None
    )
    assert called == [], "no book read and no model call for an already-recorded match"
    assert stats.skipped == 1


def test_no_trade_verdict_is_not_rerun_every_two_hours() -> None:
    """A 'no trade' verdict rests on the model view, not the price.

    Re-analysing it every two hours re-runs four completions to reach the same
    opinion. Observed live: SC Braga was re-analysed on every second cycle.
    """
    from soccer_signal_pipeline.loop import (
        RERUN_AFTER_HOURS,
        RERUN_NO_TRADE_HOURS,
        _due,
    )

    now = 100_000.0
    assert RERUN_NO_TRADE_HOURS > RERUN_AFTER_HOURS
    # never assessed -> due
    assert _due({}, {}, "s", now) is True
    # assessed as no-trade 3h ago -> still waiting
    assert _due({}, {"s": now - 3 * 3600}, "s", now) is False
    # ... but due again once the longer TTL elapses
    stale = now - (RERUN_NO_TRADE_HOURS + 1) * 3600
    assert _due({}, {"s": stale}, "s", now) is True
    # a recorded match keeps the normal cadence
    assert _due({"s": now - (RERUN_AFTER_HOURS + 1) * 3600}, {}, "s", now) is True

def test_analysis_window_skips_matches_that_are_too_early() -> None:
    """Fixtures far from kick-off are deferred until their team news settles.

    Measured live: the median prediction was made 15.5 h before kick-off and 16 of
    30 were made more than 12 h out, when squads and injury news are still unknown.
    """
    from soccer_signal_pipeline.discover import UpcomingMatch
    from soccer_signal_pipeline.loop import _in_analysis_window, _ordered_due

    now = datetime.now(tz=UTC)
    soon = UpcomingMatch("Soon", "FC", "soon", now + timedelta(hours=3), "epl")
    later = UpcomingMatch("Later", "FC", "later", now + timedelta(hours=20), "epl")
    assert _in_analysis_window(soon, 6.0) is True
    assert _in_analysis_window(later, 6.0) is False
    # None disables the cap entirely (the previous behaviour)
    assert _in_analysis_window(later, None) is True
    due = _ordered_due([soon, later], LoopStats(), now.timestamp(), 6.0)
    assert [m.slug for m in due] == ["soon"]


def test_window_none_keeps_every_pre_match_fixture() -> None:
    """With the cap disabled, every unstarted fixture is analysed as before."""
    from soccer_signal_pipeline.discover import UpcomingMatch
    from soccer_signal_pipeline.loop import _ordered_due

    now = datetime.now(tz=UTC)
    matches = [
        UpcomingMatch("A", "B", "a", now + timedelta(hours=2), "epl"),
        UpcomingMatch("C", "D", "c", now + timedelta(hours=22), "epl"),
    ]
    assert [m.slug for m in _ordered_due(matches, LoopStats(), now.timestamp(), None)] == ["a", "c"]


def test_socket_operations_are_bounded(monkeypatch, tmp_path) -> None:
    """A stalled DNS lookup must not freeze a cycle forever.

    Observed twice: the process sat with a single thread, no TCP socket and no log
    output for over an hour. httpx timeouts do not cover name resolution, so a
    process-wide socket timeout is the only bound.
    """
    import socket

    import soccer_signal_pipeline.loop as loop_mod
    from soccer_signal_pipeline.config import load_settings

    from .conftest import PROJECT_ROOT

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    seen: dict[str, float] = {}

    def capture(value):
        seen["timeout"] = value

    monkeypatch.setattr(socket, "setdefaulttimeout", capture)
    monkeypatch.setattr(loop_mod, "find_upcoming", lambda **_kw: [])
    monkeypatch.setattr(loop_mod, "settle", lambda *_a, **_kw: 0)
    monkeypatch.setattr(loop_mod, "PolymarketClient", lambda *_a, **_kw: type(
        "C", (), {"close": lambda self: None}
    )())

    loop_mod.run_cycle(
        settings, tmp_path, loop_mod.LoopStats(), window_hours=24, simulate=True,
    )
    assert seen["timeout"] == loop_mod.HARD_SOCKET_TIMEOUT_SEC


def test_a_stalled_phase_is_abandoned_not_awaited_forever() -> None:
    """A hung DNS lookup must not freeze the loop.

    httpx timeouts and socket.setdefaulttimeout both miss getaddrinfo: it is a
    blocking C call. A worker thread with a hard join deadline is the only bound.
    """
    import time as _time

    import pytest

    from soccer_signal_pipeline.loop import PhaseTimeout, run_with_deadline

    def hangs() -> str:
        _time.sleep(30)
        return "never"

    started = _time.time()
    with pytest.raises(PhaseTimeout):
        run_with_deadline(hangs, 0.2, "probe")
    assert _time.time() - started < 5, "the deadline must not wait for the thread"

    # A fast call still returns its value, and exceptions still propagate.
    assert run_with_deadline(lambda: "ok", 5, "fast") == "ok"

    def boom() -> None:
        raise ValueError("inner")

    with pytest.raises(ValueError, match="inner"):
        run_with_deadline(boom, 5, "boom")


def test_only_one_loop_may_run(tmp_path, monkeypatch) -> None:
    """A watchdog restart racing a human restart must not double-run the loop.

    Two live loops would analyse every match twice, doubling the model spend and
    writing duplicate predictions.
    """
    import os

    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.loop import PID_FILE_NAME, acquire_single_instance

    from .conftest import PROJECT_ROOT

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    settings = settings.model_copy(
        update={"runtime": settings.runtime.model_copy(update={"signal_dir": str(tmp_path)})}
    )

    assert acquire_single_instance(settings) is True
    pid_file = tmp_path / PID_FILE_NAME
    assert pid_file.read_text(encoding="utf-8").strip() == str(os.getpid())
    # The same process may re-acquire (idempotent for restarts in-process).
    assert acquire_single_instance(settings) is True

    # A live foreign PID blocks the second instance.
    monkeypatch.setattr("soccer_signal_pipeline.loop._pid_alive", lambda pid: True)
    pid_file.write_text("999999", encoding="utf-8")
    assert acquire_single_instance(settings) is False

    # A stale PID from a killed run does not block a restart.
    monkeypatch.setattr("soccer_signal_pipeline.loop._pid_alive", lambda pid: False)
    assert acquire_single_instance(settings) is True


def test_one_hung_match_cannot_block_the_cycle(tmp_path, monkeypatch) -> None:
    """A match that never returns must be skipped, not block the whole cycle.

    Live: two runs sat for 50+ minutes with no log line because a single analysis
    hung, and only the watchdog could recover by killing the process.
    """
    import time as _time

    import soccer_signal_pipeline.loop as loop_mod
    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.discover import UpcomingMatch

    from .conftest import PROJECT_ROOT

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    now = datetime.now(tz=UTC)
    matches = [
        UpcomingMatch("Hang", "FC", "hang", now + timedelta(hours=2), "epl"),
        UpcomingMatch("Fine", "FC", "fine", now + timedelta(hours=3), "epl"),
    ]
    seen: list[str] = []

    def fake_analyse(_s, _o, _st, match, **_kw):
        if match.slug == "hang":
            _time.sleep(30)
        seen.append(match.slug)

    monkeypatch.setattr(loop_mod, "find_upcoming", lambda **_kw: matches)
    monkeypatch.setattr(loop_mod, "settle", lambda *_a, **_kw: 0)
    monkeypatch.setattr(loop_mod, "PolymarketClient", lambda *_a, **_kw: type(
        "C", (), {"close": lambda self: None}
    )())
    monkeypatch.setattr(loop_mod, "_analyse", fake_analyse)
    monkeypatch.setattr(loop_mod, "ANALYSIS_DEADLINE_SEC", 0.3)

    stats = loop_mod.LoopStats()
    started = _time.time()
    loop_mod.run_cycle(settings, tmp_path, stats, window_hours=24, simulate=True)
    assert _time.time() - started < 10, "the cycle must not wait for the hung match"
    assert seen == ["fine"], "the next match still runs after the timeout"
    assert stats.failures == 1


def test_overdue_unresolved_match_is_written_off(tmp_path, monkeypatch) -> None:
    """A row that never resolves must not stay pending forever.

    Live: a Copa del Rey row carried slug ``cdr-por-iru-2026-10-28`` while its
    kickoff said 2026-11-04, so Polymarket never settled it and every cycle spent a
    request retrying it.
    """
    from soccer_signal_pipeline.results import VOID_OUTCOME, VOID_AFTER_HOURS

    old_kickoff = (datetime.now(tz=UTC) - timedelta(hours=VOID_AFTER_HOURS + 5)).isoformat()
    fresh_kickoff = (datetime.now(tz=UTC) - timedelta(hours=1)).isoformat()
    path = tmp_path / PREDICTIONS_NAME
    save_predictions(path, [
        Prediction("stale", "A vs. B", "home", 0.5, 0.4, "high", "t", "simulate",
                   kickoff=old_kickoff),
        Prediction("fresh", "C vs. D", "home", 0.5, 0.4, "high", "t", "simulate",
                   kickoff=fresh_kickoff),
    ])
    monkeypatch.setattr("soccer_signal_pipeline.results.fetch_outcome",
                        lambda slug, home, away, **_kw: None)

    changed = settle(path, home_of={}, away_of={})
    rows = {row.slug: row for row in load_predictions(path)}
    assert changed == 1
    assert rows["stale"].outcome == VOID_OUTCOME
    assert rows["fresh"].outcome is None, "a match still in progress is not voided"
    # A void row must not count as a loss.
    record = build_track_record(list(rows.values()))
    assert record.settled == 0
    assert record.total == 2


def test_void_row_does_not_block_the_rescheduled_fixture(tmp_path, monkeypatch) -> None:
    """Polymarket reuses the slug when a fixture is rescheduled.

    Live: ``cdr-por-iru-2026-10-28`` was voided on 2026-11-04, then the same slug
    reappeared with an 2026-11-18 kick-off and was skipped as "already recorded" -
    silently dropping a real opportunity.
    """
    from soccer_signal_pipeline.results import VOID_OUTCOME

    path = tmp_path / PREDICTIONS_NAME
    save_predictions(path, [
        Prediction("cdr-por-iru-2026-10-28", "Portugalete vs. Union", "home",
                   0.5, 0.4, "high", "t", "simulate", outcome=VOID_OUTCOME),
    ])
    monkeypatch.setattr(
        "soccer_signal_pipeline.results.fetch_outcome", lambda *a, **k: None
    )
    recorded = record_prediction(
        _diagnostics(slug="cdr-por-iru-2026-10-28"), tmp_path
    )
    assert recorded is not None, "a void row must not block a live fixture"
    assert len(load_predictions(path)) == 2


def test_concurrent_instances_do_not_both_win(tmp_path, monkeypatch) -> None:
    """The lock must be atomic, not check-then-write.

    On a fresh server install two watchdog runs fired together, both saw "no lock"
    and both started a loop - two processes analysing every match.
    """
    import os

    from soccer_signal_pipeline.config import load_settings
    from soccer_signal_pipeline.loop import PID_FILE_NAME, acquire_single_instance

    from .conftest import PROJECT_ROOT

    settings = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    settings = settings.model_copy(
        update={"runtime": settings.runtime.model_copy(update={"signal_dir": str(tmp_path)})}
    )

    # Simulate another live process having already claimed the lock.
    monkeypatch.setattr("soccer_signal_pipeline.loop._pid_alive", lambda pid: True)
    (tmp_path / PID_FILE_NAME).write_text("424242", encoding="utf-8")
    assert acquire_single_instance(settings) is False
    assert (tmp_path / PID_FILE_NAME).read_text(encoding="utf-8").strip() == "424242"

    # A stale lock is cleared and reclaimed.
    monkeypatch.setattr("soccer_signal_pipeline.loop._pid_alive", lambda pid: False)
    assert acquire_single_instance(settings) is True
    assert (tmp_path / PID_FILE_NAME).read_text(encoding="utf-8").strip() == str(os.getpid())
