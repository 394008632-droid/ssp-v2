"""Verify agent (default provider: DeepSeek): an independent probability estimate."""

from __future__ import annotations

from .._compat import logger
from ..models import (
    BasketballStatsResult,
    InjuryResult,
    MatchRequest,
    ProbTriple,
    Sport,
    StatsResult,
    VerifyResult,
)
from ..providers.base import LLMProvider
from ._common import (
    call_json,
    clamp_prompt,
    counterpart_block,
    injury_block,
    match_context,
    render_prompt,
    stats_block,
)

AGENT = "verify"


def run(
    provider: LLMProvider,
    match: MatchRequest,
    upstream: tuple[StatsResult | BasketballStatsResult | None, InjuryResult | None] | None = None,
    *,
    counterpart_probs: ProbTriple | None = None,
    competition: str = "unknown",
    sport: Sport = "soccer",
) -> VerifyResult:
    """Produce the quant analyst's independent 3-way probabilities.

    Args:
        provider: Model backend, normally DeepSeek.
        match: The match being analysed.
        upstream: ``(stats, injury)`` pair from the data layer; either may be ``None``.
        counterpart_probs: The tactics agent's estimate, supplied only on a reconcile round.
        competition: Competition name injected into the prompt.
        sport: ``"nba"`` selects the basketball prompt; the default keeps
            existing soccer call sites working unchanged.

    Returns:
        Validated :class:`VerifyResult`.

    Raises:
        AgentOutputError: The model answer could not be validated twice.
        ProviderError: The provider failed after its own retries.
    """
    stats, injury = upstream if upstream else (None, None)
    context = match_context(match, competition)
    context["stats_block"] = stats_block(stats)
    context["injury_block"] = injury_block(injury)
    context["counterpart_block"] = counterpart_block(counterpart_probs, "tactics agent")
    prompt = clamp_prompt(render_prompt("verify", context, sport=sport))
    logger.bind(agent=AGENT, match=match.label).debug(
        "verify prompt {} chars, reconcile={}", len(prompt), counterpart_probs is not None
    )
    return call_json(provider, prompt, VerifyResult, agent=AGENT, sport=sport)


__all__ = ["run"]
