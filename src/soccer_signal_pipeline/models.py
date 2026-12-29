"""All pydantic v2 data models used across the pipeline.

Public surface:
    MatchRequest        - what the caller asks for
    StatsResult         - Gemini's data/statistics report
    BasketballStatsResult - the same report, basketball-shaped (NBA)
    InjuryResult        - Grok's squad/availability report
    TacticsResult       - Claude's tactical read + initial probabilities
    VerifyResult        - DeepSeek's independent probabilities
    ConsensusResult     - merged model probabilities + confidence
    MarketSnapshot      - one Polymarket outcome book
    EdgeResult          - chosen side, edge and half-Kelly size
    SignalJSON          - the 9-field contract consumed by the order engine
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Probability vectors must sum to one; tolerance keeps float round-trips stable.
PROB_SUM_TOLERANCE = 1e-3
# Tactical narrative budget (characters); over-long text is truncated, not rejected.
SUMMARY_MAX_CHARS = 300
SIDE = Literal["home", "draw", "away"]
SIDES: tuple[SIDE, ...] = ("home", "draw", "away")
# Sport selector threaded from Settings through the agents. "soccer" is the
# original pipeline; "nba" selects the basketball prompts and stats schema.
Sport = Literal["soccer", "nba"]
Confidence = Literal["high", "medium", "low"]
OutcomeSide = Literal["home", "draw", "away", "none"]
Probability = Annotated[float, Field(ge=0.0, le=1.0)]


class _Strict(BaseModel):
    """Reject unknown fields everywhere so a drifting LLM answer fails loudly.

    A leading colon on a key is stripped before validation. Models occasionally
    emit ``{":recent10": {...}}`` (a colon glued to the key), which would otherwise
    fail the whole answer for a punctuation slip - observed live twice in one night.
    """

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _strip_key_colons(cls, data: Any) -> Any:
        """Remove a leading ``:`` from any mapping keys, recursively."""
        return _clean_keys(data)


# Punctuation a model glues to the front of a field name. Seen live: ":recent10"
# and then ">recent10" / ">=matches". Every real key is a plain identifier, so any
# leading run of these characters is noise, not meaning.
_KEY_NOISE = ":>=*#-\u2013\u2014>~` \t\"'"


def _clean_keys(value: Any) -> Any:
    """Recursively strip leading punctuation from dict keys and clean list items."""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if isinstance(key, str):
                stripped = key.lstrip(_KEY_NOISE)
                key = stripped or key
            cleaned[key] = _clean_keys(item)
        return cleaned
    if isinstance(value, list):
        return [_clean_keys(item) for item in value]
    return value


class MatchRequest(_Strict):
    """A single match to analyse plus the Polymarket identifiers for its market."""

    home_team: str = Field(min_length=1)
    away_team: str = Field(min_length=1)
    polymarket_slug: str | None = None
    condition_id: str | None = None
    market: Literal["moneyline"] = "moneyline"

    @model_validator(mode="after")
    def _needs_market_identifier(self) -> MatchRequest:
        if not self.polymarket_slug and not self.condition_id:
            raise ValueError("either polymarket_slug or condition_id is required")
        return self

    @property
    def label(self) -> str:
        """Human-readable match label used in logs and signals."""
        return f"{self.home_team} vs {self.away_team}"

    @property
    def slug_key(self) -> str:
        """Filesystem-safe identifier used for archive names."""
        return f"{self.home_team}_vs_{self.away_team}".replace(" ", "-").lower()


class ProbTriple(_Strict):
    """A 3-way outcome probability vector that must sum to 1."""

    home: Probability
    draw: Probability
    away: Probability

    @model_validator(mode="after")
    def _sums_to_one(self) -> ProbTriple:
        total = self.home + self.draw + self.away
        if abs(total - 1.0) > PROB_SUM_TOLERANCE:
            raise ValueError(f"probabilities must sum to 1.0 (got {total:.6f})")
        return self

    def as_dict(self) -> dict[str, float]:
        """Return ``{"home": p, "draw": p, "away": p}``."""
        return {"home": self.home, "draw": self.draw, "away": self.away}

    def get(self, side: str) -> float:
        """Return the probability for one side."""
        return float(getattr(self, side))


class RecentForm(_Strict):
    """Rolling form over the last N matches.

    Models reliably write ``draw`` for a single draw and ``loss`` for a single
    loss; rejecting those on a strict schema throws away a whole analysis over a
    plural. Common aliases are therefore accepted and normalised.
    """

    matches: int = Field(default=10, ge=0)
    wins: int = Field(ge=0)
    draws: int = Field(ge=0)
    losses: int = Field(ge=0)
    goals_for: float = Field(ge=0)
    goals_against: float = Field(ge=0)
    over25_rate: Probability = Field(default=0.5)

    @model_validator(mode="before")
    @classmethod
    def _singular_aliases(cls, data: Any) -> Any:
        """Map ``draw``/``win``/``loss`` onto the plural field names."""
        if not isinstance(data, dict):
            return data
        fixed = dict(data)
        for singular, plural in (
            ("draw", "draws"), ("win", "wins"), ("loss", "losses"),
            ("draws_total", "draws"), ("losses_total", "losses"),
            ("goals_for_avg", "goals_for"), ("goals_against_avg", "goals_against"),
            ("over2_5_rate", "over25_rate"), ("over_2_5_rate", "over25_rate"),
        ):
            if singular in fixed and plural not in fixed:
                fixed[plural] = fixed.pop(singular)
        return fixed


class HomeAwaySplit(_Strict):
    """Points-per-game split for home team at home and away team away."""

    home: float = Field(ge=0)
    away: float = Field(ge=0)


class StatsResult(_Strict):
    """Statistics agent output."""

    recent10: RecentForm
    xg_for: float = Field(ge=0)
    xg_against: float = Field(ge=0)
    att_eff: float = Field(ge=0)
    def_eff: float = Field(ge=0)
    home_away: HomeAwaySplit
    h2h: str
    sources: list[str] = Field(min_length=1)
    collected_at: datetime
    key_points: Annotated[list[str], Field(min_length=3, max_length=3)]


class BasketballRecentForm(_Strict):
    """Rolling form over the last N games (basketball: no draws)."""

    matches: int = Field(default=10, ge=0)
    wins: int = Field(ge=0)
    losses: int = Field(ge=0)
    points_for: float = Field(ge=0)
    points_against: float = Field(ge=0)


class BasketballHomeAwaySplit(_Strict):
    """Win-rate split: the home team's record at home, the away team's on the road."""

    home_win_pct: Probability
    away_win_pct: Probability


class BasketballStatsResult(_Strict):
    """Statistics agent output for basketball (NBA).

    The basketball-native counterpart of :class:`StatsResult`: ratings are points
    per 100 possessions, pace is possessions per game, recent form is W-L only
    (basketball has no draws), and there is no xG / goals field anywhere. The
    ratings, pace and split describe the HOME team side of the fixture, mirroring
    how the soccer schema reports xG for the home side.
    """

    recent10: BasketballRecentForm
    off_rating: float = Field(ge=0)
    def_rating: float = Field(ge=0)
    net_rating: float
    pace: float = Field(ge=0)
    home_away: BasketballHomeAwaySplit
    h2h: str
    sources: list[str] = Field(min_length=1)
    collected_at: datetime
    key_points: Annotated[list[str], Field(min_length=3, max_length=3)]


class InjuryEntry(_Strict):
    """One unavailable or doubtful player."""

    player: str = Field(min_length=1)
    position: str = Field(min_length=1)
    importance: Literal["high", "medium", "low"] = "medium"
    note: str = ""

    @field_validator("importance", mode="before")
    @classmethod
    def _normalise_importance(cls, value: Any) -> Any:
        """Accept the many ways a model labels severity.

        Seen live: the literal field name ``"importance"`` came back as the value.
        Retrying costs a whole completion, so unknown words collapse to ``medium``
        and obvious synonyms are mapped instead.
        """
        if not isinstance(value, str):
            return value
        word = value.strip().lower()
        if word in {"high", "medium", "low"}:
            return word
        if word in {"critical", "key", "major", "important", "essential", "很高", "高"}:
            return "high"
        if word in {"minor", "slight", "doubtful", "low", "低", "輕微"}:
            return "low"
        return "medium"


class InjuryResult(_Strict):
    """Injury agent output."""

    out: list[InjuryEntry] = Field(default_factory=list)
    predicted_xi: list[str] = Field(default_factory=list)
    overall_trend: Literal["worse", "neutral", "better"] = "neutral"
    summary: str = ""

    @field_validator("overall_trend", mode="before")
    @classmethod
    def _normalise_trend(cls, value: Any) -> Any:
        """Map synonyms onto the three accepted trend words."""
        if not isinstance(value, str):
            return value
        word = value.strip().lower()
        if word in {"worse", "neutral", "better"}:
            return word
        if word in {"bad", "declining", "negative", "down", "變差", "差"}:
            return "worse"
        if word in {"good", "improving", "positive", "up", "變好", "好"}:
            return "better"
        return "neutral"

    @property
    def key_absences(self) -> list[str]:
        """Names of unavailable players flagged as highly important."""
        return [e.player for e in self.out if e.importance == "high"]


class TacticsResult(_Strict):
    """Tactics agent output: narrative plus its own probability estimate.

    ``tactics_summary`` is narrative only - it feeds the reason line, never a
    calculation - so a model that omits it must not lose its probability estimate.
    """

    tactics_summary: str = ""
    # Schema bound on the model's self-reported nudge, not a decision threshold:
    # it keeps a hallucinated +/-0.9 adjustment from passing validation.
    win_prob_adjustment: float = Field(ge=-0.2, le=0.2)
    initial_probs: ProbTriple

    @field_validator("tactics_summary")
    @classmethod
    def _cap_summary(cls, value: str) -> str:
        """Truncate an over-long narrative instead of failing the whole analysis.

        Real models routinely exceed the 300-character brief by a few dozen
        characters. Rejecting that would discard a valid probability estimate and
        abort the run, so the text is trimmed at a word boundary - it is context
        for the reason line, never an input to any calculation.
        """
        text = value.strip()
        if len(text) <= SUMMARY_MAX_CHARS:
            return text
        return text[:SUMMARY_MAX_CHARS].rsplit(" ", 1)[0].rstrip(",.;: ") + "..."


class VerifyResult(_Strict):
    """Verify agent output: an independent probability estimate.

    ``method`` and ``assumption`` document the reasoning; a missing one is worth a
    weaker note, not the loss of the probability estimate itself.
    """

    probs: ProbTriple
    method: str = "unspecified"
    assumption: str = "unspecified"


class ConsensusResult(_Strict):
    """Merged probabilities, confidence and reconcile bookkeeping."""

    model_probs: ProbTriple
    confidence: Confidence
    divergence: dict[SIDE, float]
    note: str
    need_reconcile: bool = False
    reconcile_prompt: str | None = None

    @property
    def max_divergence(self) -> float:
        """Largest per-side probability gap between the two analysts."""
        return max(self.divergence.values(), default=0.0)


class MarketSnapshot(_Strict):
    """Top-of-book view of one Polymarket outcome."""

    mid_price: Probability
    best_bid: Probability
    best_ask: Probability
    spread: float = Field(ge=0)
    # Total size across both sides of the top of book (legacy aggregate).
    liquidity: float = Field(ge=0)
    # Sizes actually available at the best bid and best ask. ``ask_size`` is what
    # caps an order: you cannot buy more than is offered at your price.
    bid_size: float = Field(default=0.0, ge=0)
    ask_size: float = Field(default=0.0, ge=0)
    fetched_at: datetime


class EdgeResult(_Strict):
    """Decision-layer output before it is flattened into a signal."""

    side: OutcomeSide
    model_prob: Probability
    polymarket_mid: Probability
    fee: float
    slippage: float
    edge: float
    kelly_fraction: float = Field(ge=0)
    confidence: Confidence
    missing_sides: list[SIDE] = Field(default_factory=list)
    # Why no trade was taken (empty when a side was chosen). Kept off the signal
    # contract and surfaced in logs plus the diagnostics side-car.
    rejection: str = ""


SIGNAL_FIELDS: tuple[str, ...] = (
    "match",
    "market",
    "side",
    "model_prob",
    "polymarket_mid",
    "edge",
    "kelly_fraction",
    "confidence",
    "reason",
)


class SignalJSON(_Strict):
    """The 9-field contract written to ``signals/latest.json``.

    Exactly these nine keys, in this order, nothing else. Consumers poll the
    file and must be able to parse it as a single-line JSON object.
    """

    match: str
    market: str
    side: Literal["home", "draw", "away", "none"]
    model_prob: float
    polymarket_mid: float
    edge: float
    kelly_fraction: float
    confidence: Confidence
    reason: str

    def dumps(self) -> str:
        """Serialise to a single line of UTF-8 JSON with fields in order."""
        payload = self.model_dump()
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def loads(cls, raw: str) -> SignalJSON:
        """Parse a serialised signal back into a model instance."""
        return cls.model_validate(json.loads(raw))


class AgentTrace(_Strict):
    """Which model produced one agent's answer, and what it concluded."""

    agent: str
    provider: str
    model: str
    elapsed_ms: float = Field(ge=0)
    ok: bool = True
    probs: ProbTriple | None = None


class SignalDiagnostics(_Strict):
    """Rich side-car written next to ``latest.json`` for humans and debugging.

    The order engine only ever reads ``latest.json``; this file carries the things
    a 9-field trading contract deliberately leaves out - which model served each
    role, how long it took, and the per-analyst numbers behind the consensus.
    """

    signal: SignalJSON
    match: MatchRequest
    generated_at: datetime
    mode: Literal["live", "simulate", "dry_run"]
    agents: list[AgentTrace]
    key_reasons: list[str]
    consensus: ConsensusResult
    divergence_per_side: dict[str, float]
    markets: dict[str, MarketSnapshot]
    # Provenance of the real-stats feed behind the stats agent
    # (source/matched/ids), so clean and contaminated samples can be
    # split later. Empty for runs before 2026-12-21.
    stats_meta: dict = Field(default_factory=dict)
    # Provenance of the injury feed (source/matched/entries/reason),
    # Codex audit 2026-12-29 M2. Empty for older runs.
    injuries_meta: dict = Field(default_factory=dict)

    model_config = ConfigDict(extra="forbid")

    def dumps(self) -> str:
        """Serialise to a single line of UTF-8 JSON (nested signal keeps its order)."""
        return json.dumps(self.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))


__all__ = [
    "SIDES",
    "SIGNAL_FIELDS",
    "AgentTrace",
    "BasketballHomeAwaySplit",
    "BasketballRecentForm",
    "BasketballStatsResult",
    "ConsensusResult",
    "EdgeResult",
    "HomeAwaySplit",
    "InjuryEntry",
    "InjuryResult",
    "MarketSnapshot",
    "MatchRequest",
    "ProbTriple",
    "RecentForm",
    "SignalDiagnostics",
    "SignalJSON",
    "Sport",
    "StatsResult",
    "TacticsResult",
    "VerifyResult",
]
