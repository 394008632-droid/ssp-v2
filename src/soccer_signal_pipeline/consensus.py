"""Consensus layer: compare the two probability estimates and merge them.

Rules (all thresholds come from ``cfg.consensus``):

* per side, ``|tactics - verify| <= threshold[side]`` for home / draw / away
  -> agreed: take the mean, confidence by the largest gap:
     ``<= high_th`` -> high, ``<= max(thresholds)`` -> medium, else low.
* any side above its threshold -> disagreement: the result still carries the mean
  (so a caller can degrade gracefully) but flags ``need_reconcile`` and supplies a
  ``reconcile_prompt`` describing exactly which sides are apart.
"""

from __future__ import annotations

from .models import SIDES, ConsensusResult, ProbTriple, TacticsResult, VerifyResult
from .config import Settings

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"
_CONFIDENCE_ORDER = (CONFIDENCE_LOW, CONFIDENCE_MEDIUM, CONFIDENCE_HIGH)


def diff_by_side(a: ProbTriple, b: ProbTriple) -> dict[str, float]:
    """Return the absolute probability gap for each side."""
    return {side: abs(a.get(side) - b.get(side)) for side in SIDES}


def confidence_for(max_diff: float, settings: Settings) -> str:
    """Bucket a maximum divergence into ``high`` / ``medium`` / ``low`` using config thresholds."""
    consensus = settings.consensus
    if max_diff <= consensus.high_th:
        return CONFIDENCE_HIGH
    if max_diff <= consensus.medium_th:
        return CONFIDENCE_MEDIUM
    return CONFIDENCE_LOW


def cap_confidence(confidence: str, ceiling: str) -> str:
    """Lower ``confidence`` so it never exceeds ``ceiling``."""
    merged = min(
        _CONFIDENCE_ORDER.index(confidence), _CONFIDENCE_ORDER.index(ceiling)
    )
    return _CONFIDENCE_ORDER[merged]


def mean_probs(a: ProbTriple, b: ProbTriple) -> ProbTriple:
    """Average two probability vectors and re-normalise the float remainder."""
    home = (a.home + b.home) / 2.0
    draw = (a.draw + b.draw) / 2.0
    away = 1.0 - home - draw
    return ProbTriple(home=home, draw=draw, away=away)


def exceeded_sides(divergence: dict[str, float], settings: Settings) -> list[str]:
    """Return the sides whose gap exceeds their configured tolerance."""
    return [s for s in SIDES if divergence[s] > settings.consensus.threshold_for(s)]


def _reconcile_prompt(divergence: dict[str, float], exceeded: list[str], settings: Settings) -> str:
    """Build the instruction fed back to both analysts for a second round."""
    lines = ["Your probability estimates disagree on these sides:"]
    for side in exceeded:
        gap = divergence[side]
        limit = settings.consensus.threshold_for(side)
        lines.append(f"- {side}: gap {gap:.3f} exceeds the allowed {limit:.3f}")
    lines.append(
        "Re-derive your numbers from the evidence. Either explain the other side's error "
        "in your method/assumption field, or move your estimate."
    )
    return " ".join(lines)


def build_consensus(tactics: TacticsResult, verify: VerifyResult, settings: Settings) -> ConsensusResult:
    """Merge the two probability estimates into a :class:`ConsensusResult`.

    Args:
        tactics: Claude's estimate.
        verify: DeepSeek's independent estimate.
        settings: Supplies every threshold used here.

    Returns:
        Consensus with the mean probabilities, a confidence bucket, per-side
        divergence, and (on disagreement) ``need_reconcile=True`` plus a prompt.
    """
    divergence = diff_by_side(tactics.initial_probs, verify.probs)
    merged = mean_probs(tactics.initial_probs, verify.probs)
    exceeded = exceeded_sides(divergence, settings)
    max_diff = max(divergence.values())
    if exceeded:
        return _disagreed(merged, divergence, exceeded, max_diff, settings)
    return _agreed(merged, divergence, max_diff, settings)


def _agreed(
    merged: ProbTriple, divergence: dict[str, float], max_diff: float, settings: Settings
) -> ConsensusResult:
    """Build the within-tolerance result: mean, bucketed confidence, no reconcile."""
    return ConsensusResult(
        model_probs=merged,
        confidence=confidence_for(max_diff, settings),  # type: ignore[arg-type]
        divergence=divergence,  # type: ignore[arg-type]
        note=(
            "tactics and verify agree within tolerance "
            f"(max gap {max_diff:.3f} <= {settings.consensus.medium_th:.3f})"
        ),
        need_reconcile=False,
        reconcile_prompt=None,
    )


def _disagreed(
    merged: ProbTriple,
    divergence: dict[str, float],
    exceeded: list[str],
    max_diff: float,
    settings: Settings,
) -> ConsensusResult:
    """Build the beyond-tolerance result: mean kept, reconcile requested, capped confidence."""
    return ConsensusResult(
        model_probs=merged,
        confidence=cap_confidence(confidence_for(max_diff, settings), CONFIDENCE_MEDIUM),  # type: ignore[arg-type]
        divergence=divergence,  # type: ignore[arg-type]
        note=f"analysts disagree on {', '.join(exceeded)} (max gap {max_diff:.3f}); mean used",
        need_reconcile=True,
        reconcile_prompt=_reconcile_prompt(divergence, exceeded, settings),
    )


def consensus_from_single(probs: ProbTriple, settings: Settings, *, source: str) -> ConsensusResult:
    """Degraded consensus when only one analyst produced usable probabilities.

    The gap to a missing second opinion is undefined, so confidence is capped at ``low``.
    """
    return ConsensusResult(
        model_probs=probs,
        confidence=CONFIDENCE_LOW,
        divergence={side: 0.0 for side in SIDES},  # type: ignore[arg-type]
        note=f"only the {source} estimate is available; confidence capped at low",
        need_reconcile=False,
        reconcile_prompt=None,
    )


__all__ = [
    "CONFIDENCE_HIGH",
    "CONFIDENCE_LOW",
    "CONFIDENCE_MEDIUM",
    "build_consensus",
    "cap_confidence",
    "confidence_for",
    "consensus_from_single",
    "diff_by_side",
    "exceeded_sides",
    "mean_probs",
]
