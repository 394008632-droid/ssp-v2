"""Statistics agent (default provider: Gemini)."""

from __future__ import annotations

from .._compat import logger
from ..models import BasketballStatsResult, MatchRequest, Sport, StatsResult
from ..providers.base import LLMProvider
from ._common import call_json, clamp_prompt, match_context, render_prompt

AGENT = "stats"


def run(
    provider: LLMProvider,
    match: MatchRequest,
    upstream: None = None,
    *,
    competition: str = "unknown",
    sport: Sport = "soccer",
    real_stats_block: str = "No real statistics feed matched this match; estimates only.",
) -> StatsResult | BasketballStatsResult:
    """Produce the hard-numbers report for both teams.

    Args:
        provider: Model backend, normally Gemini.
        match: The match being analysed.
        upstream: Unused; kept so every agent shares one call signature.
        competition: Competition name injected into the prompt.
        sport: ``"nba"`` selects the basketball prompt and schema; the default
            keeps existing soccer call sites working unchanged.

    Returns:
        Validated :class:`StatsResult` for soccer, or
        :class:`BasketballStatsResult` for NBA.

    Raises:
        AgentOutputError: The model answer could not be validated twice.
        ProviderError: The provider failed after its own retries.
    """
    context = match_context(match, competition)
    context["real_stats_block"] = real_stats_block
    prompt = clamp_prompt(render_prompt("stats", context, sport=sport))
    logger.bind(agent=AGENT, match=match.label).debug("stats prompt {} chars", len(prompt))
    model_cls = BasketballStatsResult if sport == "nba" else StatsResult
    return call_json(provider, prompt, model_cls, agent=AGENT, sport=sport)


__all__ = ["run"]
