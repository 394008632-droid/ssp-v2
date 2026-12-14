"""Consensus layer: the four documented branches plus config-driven thresholds."""

from __future__ import annotations

import pytest

from soccer_signal_pipeline.config import Settings
from soccer_signal_pipeline.consensus import (
    build_consensus,
    cap_confidence,
    confidence_for,
    consensus_from_single,
    diff_by_side,
    mean_probs,
)
from soccer_signal_pipeline.models import ProbTriple

from .conftest import make_tactics, make_verify


def test_agreement_high_confidence(settings: Settings) -> None:
    """A tiny gap yields the mean and high confidence."""
    tactics = make_tactics(0.45, 0.28, 0.27)
    verify = make_verify(0.46, 0.27, 0.27)
    result = build_consensus(tactics, verify, settings)
    assert result.need_reconcile is False
    assert result.confidence == "high"
    assert result.model_probs.home == pytest.approx(0.455)
    assert result.model_probs.draw == pytest.approx(0.275)
    assert sum(result.model_probs.as_dict().values()) == pytest.approx(1.0)
    assert max(result.divergence.values()) == pytest.approx(0.01)


def test_agreement_medium_confidence(settings: Settings) -> None:
    """A gap in (high_th, medium_th] stays agreed but drops to medium."""
    tactics = make_tactics(0.50, 0.26, 0.24)
    verify = make_verify(0.46, 0.28, 0.26)
    result = build_consensus(tactics, verify, settings)
    assert result.confidence == "medium"
    assert result.need_reconcile is False
    assert result.divergence["home"] == pytest.approx(0.04)


def test_agreement_low_confidence(settings: Settings) -> None:
    """A gap that is agreed yet above the medium ceiling keeps low confidence."""
    result = confidence_for(0.052, settings)
    assert result == "low"
    assert confidence_for(settings.consensus.high_th, settings) == "high"
    assert confidence_for(settings.consensus.medium_th, settings) == "medium"


def test_disagreement_requests_reconcile(settings: Settings) -> None:
    """A gap above the side threshold flags reconcile and names the side."""
    tactics = make_tactics(0.55, 0.25, 0.20)
    verify = make_verify(0.42, 0.29, 0.29)
    result = build_consensus(tactics, verify, settings)
    assert result.need_reconcile is True
    assert result.reconcile_prompt is not None
    assert "home" in result.reconcile_prompt
    assert result.confidence != "high"
    assert result.model_probs.home == pytest.approx(0.485)


def test_draw_threshold_is_tighter_than_home(settings: Settings) -> None:
    """draw_th (0.04) trips before home_draw_th (0.05) for the same gap."""
    tactics = make_tactics(0.40, 0.30, 0.30)
    verify = make_verify(0.40, 0.245, 0.355)
    result = build_consensus(tactics, verify, settings)
    assert result.need_reconcile is True
    assert "draw" in (result.reconcile_prompt or "")
    assert "home" not in (result.reconcile_prompt or "")


def test_thresholds_come_from_config(settings: Settings) -> None:
    """Loosening the config tolerances turns a disagreement into an agreement."""
    tactics = make_tactics(0.55, 0.25, 0.20)
    verify = make_verify(0.42, 0.29, 0.29)
    assert build_consensus(tactics, verify, settings).need_reconcile is True
    loose = settings.model_copy(
        update={
            "consensus": settings.consensus.model_copy(
                update={"home_draw_th": 0.30, "draw_th": 0.30, "away_th": 0.30}
            )
        }
    )
    relaxed = build_consensus(tactics, verify, loose)
    assert relaxed.need_reconcile is False
    # medium ceiling is derived as max(tolerances) = 0.30, so a 0.13 gap is "medium".
    assert relaxed.confidence == "medium"


def test_diff_mean_and_cap_helpers() -> None:
    """Helper functions behave for the documented edge cases."""
    a = ProbTriple(home=0.5, draw=0.3, away=0.2)
    b = ProbTriple(home=0.4, draw=0.3, away=0.3)
    assert diff_by_side(a, b)["away"] == pytest.approx(0.1)
    mean = mean_probs(a, b)
    assert sum(mean.as_dict().values()) == pytest.approx(1.0)
    assert cap_confidence("high", "medium") == "medium"
    assert cap_confidence("low", "medium") == "low"
    assert cap_confidence("high", "high") == "high"


def test_single_source_consensus_is_low(settings: Settings) -> None:
    """A degraded single-analyst consensus is always capped at low confidence."""
    result = consensus_from_single(ProbTriple(home=0.5, draw=0.3, away=0.2), settings, source="tactics")
    assert result.confidence == "low"
    assert result.need_reconcile is False
    assert "tactics" in result.note
