"""Shared agent plumbing: prompt loading, rendering and schema-checked JSON calls."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from .._compat import logger
from ..errors import AgentOutputError
from ..models import (
    BasketballStatsResult,
    InjuryResult,
    MatchRequest,
    ProbTriple,
    Sport,
    StatsResult,
)
from ..providers.base import LLMProvider

PROMPT_DIR = Path(__file__).resolve().parent.parent / "prompts"
MAX_PROMPT_CHARS = 20_000
# Two attempts lost a match whenever the model mangled its JSON twice - seen live as
# "Expecting ':' delimiter". A third try costs one completion in a rare failure case
# and saves the four that producing the match otherwise wastes.
MAX_JSON_ATTEMPTS = 3
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
# A comma immediately before a closing brace/bracket: legal nowhere in JSON.
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")
T = TypeVar("T", bound=BaseModel)

SYSTEM_PROMPT = (
    "You are one specialist in a football betting research pipeline. "
    "Answer only with the requested JSON object. Never add commentary, units or nulls "
    "where a number is requested."
)

NBA_SYSTEM_PROMPT = (
    "You are one specialist in a basketball betting research pipeline. "
    "Answer only with the requested JSON object. Never add commentary, units or nulls "
    "where a number is requested. NBA games cannot end in a draw: overtime decides "
    "tied games, so the draw probability is always exactly 0.0."
)


def _prompt_base(sport: Sport) -> Path:
    """Directory holding the prompt templates for ``sport``.

    Soccer keeps the flat ``prompts/<name>.md`` layout; NBA lives under
    ``prompts/nba/<name>.md`` so the soccer files are never shadowed.
    """
    return PROMPT_DIR / "nba" if sport == "nba" else PROMPT_DIR


def load_prompt(name: str, *, sport: Sport = "soccer") -> str:
    """Read the prompt template for ``name`` and ``sport`` from disk.

    Soccer reads ``prompts/<name>.md``; NBA reads ``prompts/nba/<name>.md``.

    Raises:
        AgentOutputError: The prompt file is missing or empty.
    """
    path = _prompt_base(sport) / f"{name}.md"
    if not path.is_file():
        raise AgentOutputError(f"prompt template not found: {path}")
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise AgentOutputError(f"prompt template is empty: {path}")
    return text


def render_prompt(name: str, context: dict[str, str], *, sport: Sport = "soccer") -> str:
    """Fill a prompt template with ``context`` using ``str.format``.

    ``sport`` selects the template directory (see :func:`load_prompt`); the
    default keeps every existing soccer call site working unchanged.

    Raises:
        AgentOutputError: A placeholder used by the template has no value.
    """
    template = load_prompt(name, sport=sport)
    try:
        return template.format(**context)
    except KeyError as exc:
        raise AgentOutputError(f"prompt {name}.md placeholder {exc} has no value") from exc
    except IndexError as exc:  # stray positional braces in the template
        raise AgentOutputError(f"prompt {name}.md has malformed braces: {exc}") from exc


def strip_fences(text: str) -> str:
    """Remove a surrounding ```json fence if the model added one."""
    return _FENCE_RE.sub("", text.strip())


def parse_json(text: str) -> dict[str, object]:
    """Parse the model answer into a JSON object, repairing common slips.

    Two fixes happen before failing: a surrounding markdown fence is removed, and a
    trailing comma before ``}``/``]`` is dropped. The second one cost a whole match
    live: the model wrote a trailing comma twice, both attempts were rejected, and
    four completions went to waste over a one-character problem.
    """
    cleaned = strip_fences(text)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        payload = _parse_repaired(cleaned, exc)
    if not isinstance(payload, dict):
        raise AgentOutputError(f"expected a JSON object, got {type(payload).__name__}")
    return payload


def _parse_repaired(cleaned: str, original: json.JSONDecodeError) -> object:
    """Retry parsing after removing trailing commas; re-raise the original if that fails."""
    repaired = _TRAILING_COMMA.sub(r"\1", cleaned)
    if repaired != cleaned:
        try:
            return json.loads(repaired)
        except json.JSONDecodeError:
            pass
    raise AgentOutputError(
        f"answer is not valid JSON: {original.msg} at char {original.pos}"
    ) from original


def call_json(
    provider: LLMProvider,
    user_prompt: str,
    model_cls: type[T],
    *,
    agent: str,
    sport: Sport = "soccer",
) -> T:
    """Ask the provider for a JSON object and validate it, retrying once with the error.

    Args:
        provider: Any provider implementing :meth:`LLMProvider.chat`.
        user_prompt: Fully rendered prompt.
        model_cls: Pydantic model the answer must validate against.
        agent: Agent name used in logs and error messages.
        sport: Selects the system prompt (NBA variant states the no-draw rule).

    Returns:
        The validated model instance.

    Raises:
        AgentOutputError: Both the first and the corrected attempt failed.
    """
    log = logger.bind(agent=agent, provider=provider.name)
    system = NBA_SYSTEM_PROMPT if sport == "nba" else SYSTEM_PROMPT
    prompt = user_prompt
    last_error: Exception | None = None
    for attempt in range(1, MAX_JSON_ATTEMPTS + 1):
        raw = provider.chat(system, prompt, json_mode=True)
        try:
            return model_cls.model_validate(parse_json(raw))
        except (AgentOutputError, ValidationError) as exc:
            last_error = exc
            log.warning("{} attempt {} produced invalid output: {}", agent, attempt, _short(exc))
            prompt = _correction_prompt(user_prompt, exc)
    raise AgentOutputError(
        f"{agent}: invalid output after {MAX_JSON_ATTEMPTS} attempts: {_short(last_error)}"
    )


def _short(exc: Exception | None) -> str:
    """One-line, length-limited rendering of a validation error."""
    if exc is None:
        return "unknown error"
    text = str(exc).replace("\n", " ")
    return text[:500]


def _correction_prompt(original: str, exc: Exception) -> str:
    """Append the validation error to the prompt for the single retry."""
    return (
        f"{original}\n\n"
        "=== CORRECTION NEEDED ===\n"
        f"Your previous answer was rejected: {_short(exc)}\n"
        "Return the complete JSON object again, fixing the problem and keeping every field."
    )


def today_iso() -> str:
    """Current date in ISO form, used to anchor recency in prompts."""
    return datetime.now(tz=UTC).date().isoformat()


def match_context(match: MatchRequest, competition: str = "unknown") -> dict[str, str]:
    """Base template context shared by every prompt."""
    return {
        "home_team": match.home_team,
        "away_team": match.away_team,
        "competition": competition,
        "today": today_iso(),
    }


def stats_block(stats: StatsResult | BasketballStatsResult | None) -> str:
    """Render an upstream stats result as a plain-text block for a prompt.

    Dispatches on the stats type: the basketball schema renders ratings, pace
    and a W-L form line, while the soccer schema keeps its xG/goals rendering.
    """
    if stats is None:
        return "No statistics report available."
    if isinstance(stats, BasketballStatsResult):
        form = stats.recent10
        return (
            f"Last {form.matches}: {form.wins}W-{form.losses}L, points "
            f"{form.points_for:.1f} for / {form.points_against:.1f} against\n"
            f"Off rating {stats.off_rating:.1f}, def rating {stats.def_rating:.1f}, "
            f"net rating {stats.net_rating:+.1f}, pace {stats.pace:.1f} possessions/game\n"
            f"Home/away win%: home team {stats.home_away.home_win_pct:.2f}, "
            f"away team {stats.home_away.away_win_pct:.2f}\n"
            f"Head-to-head: {stats.h2h}\n"
            "Key points:\n" + "\n".join(f"- {p}" for p in stats.key_points)
        )
    return (
        f"Last {stats.recent10.matches}: {stats.recent10.wins}W-{stats.recent10.draws}D-"
        f"{stats.recent10.losses}L, goals {stats.recent10.goals_for:.2f} for / "
        f"{stats.recent10.goals_against:.2f} against, over 2.5 rate "
        f"{stats.recent10.over25_rate:.2f}\n"
        f"xG for {stats.xg_for:.2f}, xG against {stats.xg_against:.2f}, "
        f"attack efficiency {stats.att_eff:.2f}, defence efficiency {stats.def_eff:.2f}\n"
        f"Home/away PPG: home team {stats.home_away.home:.2f}, "
        f"away team {stats.home_away.away:.2f}\n"
        f"Head-to-head: {stats.h2h}\n"
        "Key points:\n" + "\n".join(f"- {p}" for p in stats.key_points)
    )


def injury_block(injury: InjuryResult | None) -> str:
    """Render an upstream injury result as a plain-text block for a prompt."""
    if injury is None:
        return "No squad report available."
    lines = ["Absences (player | position | importance):"]
    lines += [f"- {e.player} | {e.position} | {e.importance} | {e.note}" for e in injury.out]
    lines.append(f"Overall trend: {injury.overall_trend}")
    if injury.predicted_xi:
        lines.append("Expected starters: " + ", ".join(injury.predicted_xi))
    if injury.summary:
        lines.append(f"Reporter summary: {injury.summary}")
    return "\n".join(lines)


def counterpart_block(probs: ProbTriple | None, label: str) -> str:
    """Render the other analyst's probabilities for a reconcile round."""
    if probs is None:
        return ""
    return (
        f"\n=== Counterpart estimate ({label}) ===\n"
        f"home {probs.home:.3f}, draw {probs.draw:.3f}, away {probs.away:.3f}\n"
        "Re-derive your own numbers. Move toward this estimate only if you find an error in "
        "your own reasoning; otherwise keep your estimate and the disagreement is reported.\n"
    )


def clamp_prompt(prompt: str) -> str:
    """Guard against accidental prompt explosion from oversized upstream text."""
    if len(prompt) <= MAX_PROMPT_CHARS:
        return prompt
    return prompt[:MAX_PROMPT_CHARS] + "\n[truncated]"


__all__ = [
    "NBA_SYSTEM_PROMPT",
    "PROMPT_DIR",
    "SYSTEM_PROMPT",
    "call_json",
    "clamp_prompt",
    "counterpart_block",
    "injury_block",
    "load_prompt",
    "match_context",
    "parse_json",
    "render_prompt",
    "stats_block",
    "strip_fences",
    "today_iso",
]

