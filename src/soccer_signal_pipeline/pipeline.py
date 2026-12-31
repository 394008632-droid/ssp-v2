"""Orchestration: four agents -> consensus -> market -> decision -> SignalJSON.

Step order and degradation policy are deliberate:

1. stats   (Gemini, fallback ChatGPT)  - data layer, degradable to ``None``
2. injury  (Grok, fallback Gemini)     - data layer, degradable to ``None``
3. tactics (Claude, fallback ChatGPT)  - analysis layer, at least one must succeed
4. verify  (DeepSeek, fallback Gemini) - analysis layer, at least one must succeed
5. consensus (+ one reconcile round when the analysts disagree beyond tolerance)
6. market  (Polymarket CLOB, read-only)
7. decision (edge + half-Kelly)
8. signal  assembly

``runtime.fail_fast=true`` aborts on the first failed step. With ``false`` the
data layer degrades to ``None``, a single surviving analyst caps confidence at
``low``, and the run aborts only if BOTH analysts fail.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

from ._compat import logger
from .agents import run_injury, run_stats, run_tactics, run_verify
from .config import Settings
from .consensus import build_consensus, cap_confidence, consensus_from_single
from .decision import compute_edge
from .errors import PipelineAborted, PipelineError
from .models import (
    AgentTrace,
    BasketballStatsResult,
    ConsensusResult,
    EdgeResult,
    InjuryResult,
    MarketSnapshot,
    MatchRequest,
    ProbTriple,
    SignalDiagnostics,
    SignalJSON,
    StatsResult,
    TacticsResult,
    VerifyResult,
)
from .polymarket import LiveMode, PolymarketClient
from .providers.base import LLMProvider

T = TypeVar("T")
CONFIDENCE_MEDIUM = "medium"
# Agent roles that --simulate routes to per-role models.
AGENT_ROLES: tuple[str, ...] = ("stats", "injury", "tactics", "verify")
PRIMARY_PROVIDERS: dict[str, str] = {
    "stats": "gemini",
    "injury": "grok",
    "tactics": "claude",
    "verify": "deepseek",
}


class StepTimer:
    """Context manager recording the wall-clock duration of one pipeline step."""

    def __init__(self, step: str, match: str) -> None:
        """Prepare the timer; no work happens until ``__enter__``."""
        self.step = step
        self.match = match
        self.elapsed_ms: float = 0.0
        self._start: float = 0.0

    def __enter__(self) -> StepTimer:
        """Start the clock."""
        self._start = time.perf_counter()
        return self

    def __exit__(self, *_exc: object) -> None:
        """Stop the clock and log the duration with match context."""
        self.elapsed_ms = (time.perf_counter() - self._start) * 1000.0
        logger.bind(match=self.match, step=self.step).debug(
            "step {} finished in {:.0f} ms", self.step, self.elapsed_ms
        )


@dataclass(frozen=True)
class AgentPair:
    """Primary and fallback provider for one agent."""

    agent: str
    primary: LLMProvider
    backup: LLMProvider

    @property
    def distinct(self) -> bool:
        """True when a fallback is actually a different provider."""
        return self.backup.name != self.primary.name


@dataclass
class AnalysisState:
    """Everything one run accumulates before the market layer."""

    stats: StatsResult | BasketballStatsResult | None = None
    stats_meta: dict = field(default_factory=dict)
    injuries_meta: dict = field(default_factory=dict)
    injury: InjuryResult | None = None
    tactics: TacticsResult | None = None
    verify: VerifyResult | None = None
    # agent -> (provider name, model id, elapsed ms, succeeded)
    traces: dict[str, tuple[str, str, float, bool]] = field(default_factory=dict)

    def record(
        self, agent: str, provider: LLMProvider, elapsed_ms: float, ok: bool
    ) -> None:
        """Remember which model served ``agent`` and how long it took."""
        self.traces[agent] = (provider.name, provider.model, elapsed_ms, ok)

    def probs_for(self, agent: str) -> ProbTriple | None:
        """Probability estimate that ``agent`` produced, if any."""
        if agent == "tactics" and self.tactics is not None:
            return self.tactics.initial_probs
        if agent == "verify" and self.verify is not None:
            return self.verify.probs
        return None


def _pairs(
    settings: Settings, providers: dict[str, LLMProvider], match: str
) -> dict[str, AgentPair]:
    """Resolve primary/fallback provider objects for each agent.

    ``providers`` may be keyed by provider name (live / dry-run) or by agent role
    (``--simulate``, where every role shares one gateway under its own model).
    """

    def lookup(name: str) -> LLMProvider:
        """Return a built provider or abort when the name is unavailable."""
        provider = providers.get(name)
        if provider is None:
            raise PipelineAborted(f"provider {name!r} unavailable for {match}")
        return provider

    simulate = {role: providers[role] for role in AGENT_ROLES if role in providers}
    pairs: dict[str, AgentPair] = {}
    for agent, primary_name in PRIMARY_PROVIDERS.items():
        if agent in simulate:
            pairs[agent] = AgentPair(agent=agent, primary=simulate[agent], backup=simulate[agent])
            continue
        settings.provider(primary_name)  # validates the name exists in config
        pairs[agent] = AgentPair(
            agent=agent,
            primary=lookup(primary_name),
            backup=lookup(settings.fallbacks.for_agent(agent)),
        )
    return pairs


def _step(
    label: str,
    req: MatchRequest,
    fail_fast: bool,
    fn: Callable[[], T],
    *,
    state: AnalysisState | None = None,
    provider_holder: dict[str, LLMProvider] | None = None,
) -> T | None:
    """Run one step; abort on failure when ``fail_fast``, else return ``None``.

    When ``state`` is given, the provider recorded in ``provider_holder`` (the one
    that actually answered) plus the duration are stored for the diagnostics file.
    """
    log = logger.bind(match=req.label, step=label)
    ok = True
    with StepTimer(label, req.label) as timer:
        try:
            result = fn()
        except PipelineError as exc:
            ok = False
            if fail_fast:
                log.error("{} failed, aborting: {}", label, exc)
                raise PipelineAborted(f"{label} failed for {req.label}: {exc}") from exc
            log.warning("{} failed ({}), degrading", label, exc)
            result = None
    provider = (provider_holder or {}).get("provider")
    if state is not None and provider is not None:
        state.record(label, provider, timer.elapsed_ms, ok and result is not None)
    if ok:
        log.info("{} ok in {:.0f} ms", label, timer.elapsed_ms)
    return result


def _call(pair: AgentPair, fn: Callable[[LLMProvider], T], match: str) -> tuple[T, LLMProvider]:
    """Invoke ``fn`` on the primary provider, retrying once on the fallback.

    Returns the result together with the provider that actually answered, so the
    diagnostics can name the model instead of the configured primary.
    """
    log = logger.bind(match=match, agent=pair.agent)
    try:
        return fn(pair.primary), pair.primary
    except PipelineError as exc:
        if not pair.distinct:
            raise
        log.warning("{} failed on {} ({}), falling back to {}", pair.agent, pair.primary.name, exc, pair.backup.name)
        return fn(pair.backup), pair.backup


def _run_data_layer(
    req: MatchRequest, settings: Settings, pairs: dict[str, AgentPair],
    *, fetch_real_stats: bool = False,
) -> AnalysisState:
    """Run the two data-layer agents (stats, then injury).

    In live mode the stats agent is fed real form/standings (BSD soccer,
    ESPN NBA) instead of relying on LLM recall; offline modes keep the
    no-data line so fixtures stay deterministic.
    """
    fail_fast = settings.runtime.fail_fast
    state = AnalysisState()
    block = "No real statistics feed matched this match; estimates only."
    if fetch_real_stats:
        from .stats_api import real_stats_block
        block, state.stats_meta = real_stats_block(
            settings.sport, req.home_team, req.away_team, req.polymarket_slug)
        logger.bind(match=req.label).info(
            "real stats: source={} matched={}",
            state.stats_meta.get("source"), state.stats_meta.get("matched"))
    state.stats = _run_one(  # type: ignore[assignment]
        state, "stats", req, fail_fast, pairs,
        lambda p: run_stats(p, req, sport=settings.sport, real_stats_block=block),
    )
    state.injury = _run_one(  # type: ignore[assignment]
        state, "injury", req, fail_fast, pairs,
        lambda p: run_injury(p, req, state.stats, sport=settings.sport,
                             meta_out=state.injuries_meta,
                             use_real_injuries=settings.runtime.use_real_injuries),
    )
    return state


def _run_one(
    state: AnalysisState,
    agent: str,
    req: MatchRequest,
    fail_fast: bool,
    pairs: dict[str, AgentPair],
    call: Callable[[LLMProvider], object],
) -> object | None:
    """Run one agent step and store its trace in ``state``."""
    holder: dict[str, LLMProvider] = {}

    def tracked() -> object:
        """Call the agent and remember which provider answered."""
        result, provider = _call(pairs[agent], call, req.label)
        holder["provider"] = provider
        return result

    result = _step(agent, req, fail_fast, tracked, state=state, provider_holder=holder)
    return result


def _run_analysis_layer(
    req: MatchRequest, settings: Settings, pairs: dict[str, AgentPair], state: AnalysisState
) -> None:
    """Run tactics and verify; require at least one of them to succeed."""
    upstream = (state.stats, state.injury)
    state.tactics = _run_one(
        state, "tactics", req, settings.runtime.fail_fast, pairs,
        lambda p: run_tactics(p, req, upstream, sport=settings.sport),
    )  # type: ignore[assignment]
    state.verify = _run_one(
        state, "verify", req, settings.runtime.fail_fast, pairs,
        lambda p: run_verify(p, req, upstream, sport=settings.sport),
    )  # type: ignore[assignment]
    if state.tactics is None and state.verify is None:
        raise PipelineAborted(f"tactics and verify both failed for {req.label}")


def _reconcile(
    req: MatchRequest,
    settings: Settings,
    pairs: dict[str, AgentPair],
    state: AnalysisState,
) -> ConsensusResult:
    """Re-run both analysts once with each other's numbers, then merge again."""
    assert state.tactics is not None and state.verify is not None
    log = logger.bind(match=req.label, step="reconcile")
    upstream = (state.stats, state.injury)
    first = build_consensus(state.tactics, state.verify, settings)
    log.info("analysts disagree, running one reconcile round: {}", first.note)
    with StepTimer("reconcile", req.label) as timer:
        try:
            new_tactics = run_tactics(
                pairs["tactics"].primary, req, upstream,
                counterpart_probs=state.verify.probs, sport=settings.sport,
            )
            new_verify = run_verify(
                pairs["verify"].primary, req, upstream,
                counterpart_probs=state.tactics.initial_probs, sport=settings.sport,
            )
        except PipelineError as exc:
            log.warning("reconcile round failed ({}); keeping first-round mean", exc)
            return first.model_copy(update={"confidence": "low", "need_reconcile": False})
    state.tactics, state.verify = new_tactics, new_verify
    merged = build_consensus(new_tactics, new_verify, settings)
    confidence = cap_confidence(merged.confidence, CONFIDENCE_MEDIUM)
    log.info(
        "reconciled in {:.0f} ms: confidence {} (capped at medium), max gap {:.3f}",
        timer.elapsed_ms, confidence, merged.max_divergence,
    )
    return merged.model_copy(
        update={"confidence": confidence, "need_reconcile": False, "reconcile_prompt": None}
    )


def _build_consensus(
    req: MatchRequest, settings: Settings, pairs: dict[str, AgentPair], state: AnalysisState
) -> ConsensusResult:
    """Consensus from both analysts, or a degraded single-source consensus."""
    log = logger.bind(match=req.label, step="consensus")
    if state.tactics is not None and state.verify is not None:
        preview = build_consensus(state.tactics, state.verify, settings)
        if preview.need_reconcile:
            return _reconcile(req, settings, pairs, state)
        log.info("consensus {} (max gap {:.3f})", preview.confidence, preview.max_divergence)
        return preview
    if state.tactics is not None:
        return consensus_from_single(state.tactics.initial_probs, settings, source="tactics")
    assert state.verify is not None
    return consensus_from_single(state.verify.probs, settings, source="verify")


def _fetch_markets(req: MatchRequest, client: PolymarketClient) -> dict[str, MarketSnapshot]:
    """Fetch every tradable side; raise when none is available."""
    with StepTimer("market", req.label):
        markets = client.get_market_snapshots(req)
    log = logger.bind(match=req.label, step="market")
    for side, snap in markets.items():
        log.info(
            "book {}: bid {:.4f} x{:.0f} | ask {:.4f} x{:.0f} | mid {:.4f} | spread {:.4f}",
            side, snap.best_bid, snap.bid_size, snap.best_ask, snap.ask_size,
            snap.mid_price, snap.spread,
        )
    return markets


def _fmt_probs(home: float, draw: float, away: float) -> str:
    """Format a probability triple as ``h/d/a`` with two decimals."""
    return f"{home:.2f}/{draw:.2f}/{away:.2f}"


def _layer_parts(state: AnalysisState, sport: str = "soccer") -> list[str]:
    """One fragment per analyst layer that actually produced output.

    ``sport`` selects the stats rendering: basketball reports ratings, pace and
    a W-L form line; soccer keeps its xG/goals rendering byte-identical.
    """
    parts: list[str] = []
    if state.stats is not None:
        if isinstance(state.stats, BasketballStatsResult):
            form = state.stats.recent10
            parts.append(
                f"stats off {state.stats.off_rating:.1f} def {state.stats.def_rating:.1f} "
                f"net {state.stats.net_rating:+.1f} pace {state.stats.pace:.1f} "
                f"form {form.wins}W{form.losses}L"
            )
        else:
            form = state.stats.recent10
            parts.append(
                f"stats xG {state.stats.xg_for:.2f}-{state.stats.xg_against:.2f} "
                f"form {form.wins}W{form.draws}D{form.losses}L"
            )
    if state.injury is not None:
        absent = state.injury.key_absences
        parts.append(
            f"injury {state.injury.overall_trend}"
            + (f" (out: {', '.join(absent[:3])})" if absent else "")
        )
    if state.tactics is not None:
        p = state.tactics.initial_probs
        parts.append(
            f"tactics {_fmt_probs(p.home, p.draw, p.away)} adj {state.tactics.win_prob_adjustment:+.2f}"
        )
    if state.verify is not None:
        p = state.verify.probs
        parts.append(f"verify {_fmt_probs(p.home, p.draw, p.away)} ({state.verify.method})")
    return parts


def _edge_part(edge: EdgeResult) -> str:
    """Fragments describing the decision layer's verdict."""
    if edge.side == "none":
        text = f"no trade: model {edge.model_prob:.3f} vs mid {edge.polymarket_mid:.3f}"
    else:
        text = (
            f"{edge.side} model {edge.model_prob:.3f} vs mid {edge.polymarket_mid:.3f} "
            f"edge {edge.edge:+.3f} kelly {edge.kelly_fraction:.3f}"
        )
    if edge.missing_sides:
        return [text, f"no market for {','.join(edge.missing_sides)}"]
    return [text]


def _build_reason(
    edge: EdgeResult, consensus: ConsensusResult, state: AnalysisState, sport: str = "soccer"
) -> str:
    """Compose a one-line explanation from every layer that contributed."""
    m = consensus.model_probs
    consensus_part = (
        f"consensus {_fmt_probs(m.home, m.draw, m.away)} "
        f"conf {consensus.confidence} gap {consensus.max_divergence:.3f}"
    )
    return "; ".join([*_layer_parts(state, sport), consensus_part, *_edge_part(edge)])


def _assemble(
    req: MatchRequest,
    consensus: ConsensusResult,
    edge: EdgeResult,
    state: AnalysisState,
    decimals: int,
    sport: str = "soccer",
) -> SignalJSON:
    """Flatten consensus + edge into the exact 9-field signal contract."""
    return SignalJSON(
        match=req.label,
        market=req.market,
        side=edge.side,
        model_prob=round(edge.model_prob, decimals),
        polymarket_mid=round(edge.polymarket_mid, decimals),
        edge=round(edge.edge, decimals),
        kelly_fraction=round(edge.kelly_fraction, decimals),
        confidence=consensus.confidence,
        reason=_build_reason(edge, consensus, state, sport),
    )


def _runtime_inputs(
    settings: Settings,
    mode: LiveMode,
    providers: dict[str, LLMProvider] | None,
    client: PolymarketClient | None,
    live_book: bool = False,
) -> tuple[dict[str, LLMProvider], PolymarketClient]:
    """Use the injected providers/client when given, otherwise build them."""
    live_providers = providers or build_mode_providers(settings, mode)
    # ``simulate`` normally mocks the book so no real order is implied. With
    # ``live_book`` the models run for real but prices come from the live CLOB,
    # which is what --auto needs: a chosen real fixture has no fixture entry.
    offline_book = (mode != "live") and not live_book
    live_client = client or PolymarketClient(
        settings,
        mode="live" if live_book else mode,
        fixture_path=fixed_fixture_path("polymarket_binary_book.json", offline_book),
    )
    return live_providers, live_client


def run_pipeline_full(
    req: MatchRequest,
    settings: Settings,
    *,
    dry_run: bool = False,
    simulate: bool = False,
    live_book: bool = False,
    providers: dict[str, LLMProvider] | None = None,
    client: PolymarketClient | None = None,
) -> tuple[SignalJSON, SignalDiagnostics]:
    """Run the pipeline and return the signal together with its diagnostics.

    Use this when you want the model names, per-agent timings and
    ``key_reasons``; use :func:`run_pipeline` when only the 9-field signal matters.

    ``live_book`` keeps the models on their configured mode but reads prices from
    the live CLOB - needed by ``--auto``, whose real fixture has no fixture entry.

    Raises:
        PipelineAborted: A fatal step failed, so no signal may be emitted.
        ConfigError: ``simulate`` was requested without a usable gateway/key.
    """
    mode: LiveMode = "dry_run" if dry_run else ("simulate" if simulate else "live")
    log = logger.bind(match=req.label)
    providers, client = _runtime_inputs(settings, mode, providers, client, live_book)
    pairs = _pairs(settings, providers, req.label)
    log.info("pipeline start (fail_fast={}, mode={}, sport={})", settings.runtime.fail_fast, mode, settings.sport)
    # live_book runs analyse real fixtures at live prices (the loops use
    # simulate+live_book), so they need the real stats feed too; gating on
    # mode == "live" alone left every loop prediction stats-less.
    state = _run_data_layer(
        req, settings, pairs, fetch_real_stats=((mode == "live" or live_book) and settings.runtime.use_real_stats))
    _run_analysis_layer(req, settings, pairs, state)
    consensus = _build_consensus(req, settings, pairs, state)
    markets = _fetch_markets(req, client)
    edge = compute_edge(consensus, markets, settings)
    _log_decision(req, edge, settings)
    signal = _assemble(req, consensus, edge, state, settings.market.round_decimals, settings.sport)
    log.info(
        "signal side={} edge={:+.4f} kelly={:.4f} confidence={}",
        signal.side, signal.edge, signal.kelly_fraction, signal.confidence,
    )
    return signal, _diagnostics(req, mode, state, consensus, markets, signal, settings.sport)


def _log_decision(req: MatchRequest, edge: EdgeResult, settings: Settings) -> None:
    """Log why a side was chosen, or why every side was rejected."""
    log = logger.bind(match=req.label, step="decision")
    if edge.side == "none":
        log.info("no trade: {}", edge.rejection or "no candidate")
        return
    log.info(
        "chose {}: model {:.3f} vs entry costs, edge {:+.4f} (fee {:.3f} + slip {:.3f}), "
        "kelly {:.4f} (cap {:.3f})",
        edge.side, edge.model_prob, edge.edge, edge.fee, edge.slippage,
        edge.kelly_fraction, settings.decision.max_kelly,
    )


def run_pipeline(
    req: MatchRequest,
    settings: Settings,
    *,
    dry_run: bool = False,
    simulate: bool = False,
    live_book: bool = False,
    providers: dict[str, LLMProvider] | None = None,
    client: PolymarketClient | None = None,
) -> SignalJSON:
    """Execute data -> analysis -> consensus -> decision for one match.

    ``dry_run`` and ``simulate`` both serve fixture order books; the difference is
    that ``simulate`` makes real model calls through ``simulate.provider``.
    ``live_book`` keeps the chosen model mode but takes prices from the live CLOB.

    Returns:
        The validated 9-field :class:`SignalJSON`.

    Raises:
        PipelineAborted: A fatal step failed, so no signal may be emitted.
        ConfigError: ``simulate`` was requested without a usable gateway/key.
    """
    signal, _diagnostics_side_car = run_pipeline_full(
        req,
        settings,
        dry_run=dry_run,
        simulate=simulate,
        live_book=live_book,
        providers=providers,
        client=client,
    )
    return signal


def _diagnostics(
    req: MatchRequest,
    mode: LiveMode,
    state: AnalysisState,
    consensus: ConsensusResult,
    markets: dict[str, MarketSnapshot],
    signal: SignalJSON,
    sport: str = "soccer",
) -> SignalDiagnostics:
    """Assemble the side-car from the accumulated trace and consensus."""
    agents = [
        AgentTrace(
            agent=agent,
            provider=trace[0],
            model=trace[1],
            elapsed_ms=round(trace[2], 1),
            ok=trace[3],
            probs=state.probs_for(agent),
        )
        for agent, trace in state.traces.items()
    ]
    return SignalDiagnostics(
        signal=signal,
        match=req,
        generated_at=datetime.now(tz=UTC),
        mode=mode,
        agents=agents,
        key_reasons=_key_reasons(edge_reason=signal.reason, state=state, consensus=consensus, sport=sport),
        consensus=consensus,
        divergence_per_side=dict(consensus.divergence),
        markets=markets,
        stats_meta=dict(state.stats_meta),
        injuries_meta=dict(state.injuries_meta),
    )


def _key_reasons(
    edge_reason: str, state: AnalysisState, consensus: ConsensusResult, sport: str = "soccer"
) -> list[str]:
    """Human-readable bullets explaining the signal, beyond the one-line ``reason``."""
    bullets: list[str] = []
    if state.stats is not None:
        if isinstance(state.stats, BasketballStatsResult):
            bullets.append(
                f"net rating {state.stats.net_rating:+.1f} "
                f"(off {state.stats.off_rating:.1f} / def {state.stats.def_rating:.1f}); "
                f"pace {state.stats.pace:.1f}; "
                f"form {state.stats.recent10.wins}W-{state.stats.recent10.losses}L"
            )
        else:
            bullets.append(
                f"xG {state.stats.xg_for:.2f} vs {state.stats.xg_against:.2f}; "
                f"form {state.stats.recent10.wins}W-{state.stats.recent10.draws}D-"
                f"{state.stats.recent10.losses}L"
            )
    if state.injury is not None:
        absent = state.injury.key_absences
        bullets.append(
            f"squad trend {state.injury.overall_trend}"
            + (f"; key absences: {', '.join(absent)}" if absent else "; no key absences")
        )
    if state.tactics is not None:
        bullets.append(f"tactical read: {state.tactics.tactics_summary}")
    if state.verify is not None:
        bullets.append(f"independent model ({state.verify.method}): {state.verify.assumption}")
    bullets.append(
        f"consensus {consensus.confidence}, max analyst gap {consensus.max_divergence:.3f}"
    )
    bullets.append(edge_reason.split("; ")[-1])
    return bullets


def build_mode_providers(settings: Settings, mode: LiveMode) -> dict[str, LLMProvider]:
    """Providers for one run mode: fixtures, one-gateway simulate, or live."""
    if mode == "dry_run":
        return build_runtime_providers(settings, dry_run=True)
    if mode == "simulate":
        return build_simulate_providers(settings)
    return build_runtime_providers(settings, dry_run=False)


def fixed_fixture_path(name: str, offline: bool) -> Path | None:
    """Resolve a fixture file for offline modes (CWD first, then the source checkout)."""
    if not offline:
        return None
    candidates = (Path.cwd() / "fixtures" / name, Path(__file__).resolve().parents[2] / "fixtures" / name)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def build_runtime_providers(settings: Settings, *, dry_run: bool) -> dict[str, LLMProvider]:
    """Fixture providers for dry-run, otherwise one live provider per configured name."""
    if not dry_run:
        from .providers.factory import build_all

        return build_all(settings)
    from .providers.factory import make_fixture_provider

    dry_run_fixtures = {
        "gemini": ["gemini_stats.json"],
        "grok": ["grok_injury.json"],
        "claude": ["claude_tactics.json", "claude_tactics_reconciled.json"],
        "deepseek": ["deepseek_verify.json", "deepseek_verify_reconciled.json"],
        "chatgpt": ["gemini_stats.json", "grok_injury.json"],
    }
    return {
        name: make_fixture_provider(name, [fixed_fixture_path(f, True) for f in files])  # type: ignore[list-item]
        for name, files in dry_run_fixtures.items()
    }


def build_simulate_providers(settings: Settings) -> dict[str, LLMProvider]:
    """Route all four agent roles through the configured simulate gateway.

    Raises:
        ConfigError: The gateway provider or its API key is missing.
    """
    from .providers.factory import build_simulate_providers as _build

    return _build(settings)


__all__ = [
    "AgentPair",
    "AnalysisState",
    "StepTimer",
    "build_mode_providers",
    "build_runtime_providers",
    "build_simulate_providers",
    "fixed_fixture_path",
    "run_pipeline",
]
