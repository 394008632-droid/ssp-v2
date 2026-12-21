"""Shared fixtures: settings, probability helpers and a dry-run fixture root."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from soccer_signal_pipeline.config import Settings, load_settings
from soccer_signal_pipeline.models import (
    MarketSnapshot,
    ProbTriple,
    SignalJSON,
    TacticsResult,
    VerifyResult,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_TEST_TMP_ROOT = PROJECT_ROOT / ".pytest-tmp"
ENV_VARS = (
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "XAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
)
# Proxy env vars: py-clob-client-v2 builds a module-level httpx.Client at
# import time, and httpx chokes on the sandbox NO_PROXY's bracketed IPv6
# entries ("[::1]" parses as an invalid port ":1]"). Tests are offline by
# design, so no test needs a proxy; clear them for hermeticity.
PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep real API keys out of tests.

    ``load_settings`` reads ``.env`` from the project tree and the user's home
    directory, so a developer's real key would otherwise leak into assertions
    like "validate-config reports a missing key". Every test starts from a clean
    environment and with ``.env`` loading disabled.
    """
    for var in ENV_VARS + PROXY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        "soccer_signal_pipeline.config.load_env_files", lambda *_a, **_kw: []
    )


@pytest.fixture()
def tmp_path(request: pytest.FixtureRequest) -> Path:
    """Workspace-local temporary directory (sandboxes often block the system temp dir)."""
    import uuid

    path = _TEST_TMP_ROOT / f"{request.node.name[:40]}-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture()
def settings() -> Settings:
    """Settings loaded from the repository's ``config/default.yaml``."""
    base = load_settings(PROJECT_ROOT / "config" / "default.yaml", load_env_file=False)
    # Pin decision economics for mechanics tests: production fee/slippage/
    # shrinkage retunes must not break edge-arithmetic assertions.
    return base.model_copy(update={"decision": base.decision.model_copy(update={
        "fee": 0.02, "slippage": 0.01, "model_shrinkage": 1.0})})


@pytest.fixture()
def fixtures_dir() -> Path:
    """Directory holding the dry-run JSON fixtures."""
    return PROJECT_ROOT / "fixtures"


def make_tactics(home: float, draw: float, away: float) -> TacticsResult:
    """Build a :class:`TacticsResult` from three probabilities."""
    return TacticsResult(
        tactics_summary="press high",
        win_prob_adjustment=0.0,
        initial_probs=ProbTriple(home=home, draw=draw, away=away),
    )


def make_verify(home: float, draw: float, away: float) -> VerifyResult:
    """Build a :class:`VerifyResult` from three probabilities."""
    return VerifyResult(
        probs=ProbTriple(home=home, draw=draw, away=away),
        method="poisson",
        assumption="xG 1.6 / 0.95",
    )


def make_market(
    mid: float,
    *,
    spread: float = 0.01,
    liquidity: float = 5000.0,
    ask_size: float | None = None,
) -> MarketSnapshot:
    """Build a :class:`MarketSnapshot` around a mid price.

    Depth defaults to half of ``liquidity`` per side, which clears the project's
    ``min_ask_size`` gate unless a test deliberately sets a thinner book.
    """
    half = spread / 2.0
    per_side = liquidity / 2.0 if ask_size is None else ask_size
    return MarketSnapshot(
        mid_price=mid,
        best_bid=round(mid - half, 6),
        best_ask=round(mid + half, 6),
        spread=spread,
        liquidity=liquidity,
        bid_size=liquidity - per_side,
        ask_size=per_side,
        fetched_at=datetime(2026, 10, 30, tzinfo=UTC),
    )


def make_signal(**overrides: object) -> SignalJSON:
    """Build a valid :class:`SignalJSON` with overrideable fields."""
    payload: dict[str, object] = {
        "match": "USA vs Mexico",
        "market": "moneyline",
        "side": "home",
        "model_prob": 0.47,
        "polymarket_mid": 0.43,
        "edge": 0.01,
        "kelly_fraction": 0.03,
        "confidence": "high",
        "reason": "consensus 0.47/0.28/0.26 涓婚槦浼樺娍",
    }
    payload.update(overrides)
    return SignalJSON(**payload)  # type: ignore[arg-type]


def write_json(path: Path, payload: object) -> Path:
    """Write ``payload`` as UTF-8 JSON and return the path."""
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path

@pytest.fixture()
def open_settings(settings: Settings) -> Settings:
    """Settings with every side tradable and a wide price band.

    Mechanics tests (edge arithmetic, price gates) must not break whenever the
    tactical filter in ``config/default.yaml`` is retuned, so they run against a
    permissive copy and the policy itself is tested separately.
    """
    return settings.model_copy(
        update={
            "decision": settings.decision.model_copy(
                update={
                    "allow_sides": ["home", "draw", "away"],
                    "min_confidence_by_side": {},
                    "prefer_sides": [],
                    "min_entry_price": 0.03,
                    "max_entry_price": 0.97,
                    "min_edge": 0.0,
                }
            )
        }
    )
