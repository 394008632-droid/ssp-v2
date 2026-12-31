"""Injury / line-up agent (default provider: Grok)."""

from __future__ import annotations

from .._compat import logger
from ..models import BasketballStatsResult, InjuryResult, MatchRequest, Sport, StatsResult
from ..providers.base import LLMProvider
from ._common import call_json, clamp_prompt, match_context, render_prompt

AGENT = "injury"


def run(
    provider: LLMProvider,
    match: MatchRequest,
    upstream: StatsResult | BasketballStatsResult | None = None,
    *,
    competition: str = "unknown",
    sport: Sport = "soccer",
    meta_out: dict | None = None,
    use_real_injuries: bool = True,
) -> InjuryResult:
    """Report absences, expected starters and the overall availability trend.

    Args:
        provider: Model backend, normally Grok.
        match: The match being analysed.
        upstream: Optional statistics report used as extra context.
        competition: Competition name injected into the prompt.
        sport: ``"nba"`` selects the basketball prompt; the default keeps
            existing soccer call sites working unchanged.

    Returns:
        Validated :class:`InjuryResult`.

    Raises:
        AgentOutputError: The model answer could not be validated twice.
        ProviderError: The provider failed after its own retries.
    """
    context = match_context(match, competition)
    context["stats_block"] = _context_stats(upstream) if upstream else "No statistics report available."
    if not use_real_injuries:
        context["injuries_block"] = "No real injury feed for this run; model-only injury assessment."
        if meta_out is not None:
            meta_out.update({"source": "disabled_early_config", "matched": False, "entries": 0})
    elif sport == "soccer":
        from ..injuries_api import injuries_block_with_meta
        context["injuries_block"], meta = injuries_block_with_meta(
            match.home_team, match.away_team, match.polymarket_slug)
        if meta_out is not None:
            meta_out.update(meta)
    elif sport == "nba":
        from ..injuries_api import espn_nba_injuries_block_with_meta
        context["injuries_block"], meta = espn_nba_injuries_block_with_meta(
            match.home_team, match.away_team)
        if meta_out is not None:
            meta_out.update(meta)
    else:
        context["injuries_block"] = "No injury data for this sport."
    prompt = clamp_prompt(render_prompt("injury", context, sport=sport))
    logger.bind(agent=AGENT, match=match.label).debug("injury prompt {} chars", len(prompt))
    return call_json(provider, prompt, InjuryResult, agent=AGENT, sport=sport)


def _context_stats(stats: StatsResult | BasketballStatsResult) -> str:
    """Short form/trend line from the stats report for the injury prompt."""
    if isinstance(stats, BasketballStatsResult):
        form = stats.recent10
        return f"Recent form {form.wins}W-{form.losses}L; {stats.h2h}"
    return (
        f"Recent form {stats.recent10.wins}W-{stats.recent10.draws}D-"
        f"{stats.recent10.losses}L; {stats.h2h}"
    )


__all__ = ["run"]
