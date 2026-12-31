"""Pydantic settings: load ``config/default.yaml``, ``.env`` and environment overrides."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ._compat import logger
from .errors import ConfigError

EnvVar = str
CLIENT_PROVIDERS: tuple[str, ...] = (
    "gemini",
    "grok",
    "claude",
    "deepseek",
    "chatgpt",
    "openrouter",
)
AGENT_NAMES: tuple[str, ...] = ("stats", "injury", "tactics", "verify")
# Agents whose answers feed the consensus; the only ones --simulate must route.
ANALYST_AGENTS: tuple[str, ...] = ("stats", "injury", "tactics", "verify")
# OpenRouter is an optional convenience route, so a config without it stays valid.
REQUIRED_PROVIDER_EXCEPTION = "openrouter"


class ReasoningCfg(BaseModel):
    """Per-request reasoning switch passed through to gateways that support it."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    effort: Literal["low", "medium", "high"] | None = None

    def as_request_field(self) -> dict[str, Any]:
        """Build the ``reasoning`` object for a chat request body."""
        payload: dict[str, Any] = {"enabled": self.enabled}
        if self.enabled and self.effort:
            payload["effort"] = self.effort
        return payload


class ProviderCfg(BaseModel):
    """How to reach one LLM provider."""

    model_config = ConfigDict(extra="forbid")

    api_key_env: EnvVar = Field(min_length=1)
    model: str = Field(min_length=1)
    base_url: str | None = None
    timeout_sec: float | None = Field(default=None, gt=0)
    # Static headers some gateways want (e.g. OpenRouter's HTTP-Referer / X-Title).
    extra_headers: dict[str, str] = Field(default_factory=dict)
    # OpenRouter only: tried once when the primary model id is unavailable.
    fallback_model: str | None = None
    # OpenRouter only: request thinking/reasoning tokens for this call.
    reasoning: ReasoningCfg = Field(default_factory=ReasoningCfg)
    # Cap on completion tokens for one call. When unset the gateway applies
    # its own default (OpenRouter: up to 32768), which it also reserves
    # against the account balance up front - an uncapped call 402s once
    # credits run low, even though the answer itself costs a fraction.
    max_tokens: int | None = Field(default=None, gt=0)


class FallbacksCfg(BaseModel):
    """Backup provider name for each agent."""

    model_config = ConfigDict(extra="forbid")

    stats: str
    injury: str
    tactics: str
    verify: str

    def for_agent(self, agent: str) -> str:
        """Return the configured fallback provider for ``agent``."""
        return str(getattr(self, agent))


class ConsensusCfg(BaseModel):
    """Per-side divergence tolerances and the high-confidence ceiling."""

    model_config = ConfigDict(extra="forbid")

    home_draw_th: float = Field(gt=0, lt=1)
    draw_th: float = Field(gt=0, lt=1)
    away_th: float = Field(gt=0, lt=1)
    high_th: float = Field(gt=0, lt=1)

    @model_validator(mode="after")
    def _high_below_tolerances(self) -> ConsensusCfg:
        if self.high_th > self.medium_th:
            raise ValueError("consensus.high_th must not exceed the per-side tolerances")
        return self

    @property
    def medium_th(self) -> float:
        """Ceiling of the medium bucket: the loosest per-side tolerance."""
        return max(self.home_draw_th, self.draw_th, self.away_th)

    def threshold_for(self, side: str) -> float:
        """Return the tolerance that applies to one side's divergence."""
        mapping = {"home": self.home_draw_th, "draw": self.draw_th, "away": self.away_th}
        try:
            return float(mapping[side])
        except KeyError as exc:  # pragma: no cover - guarded by callers
            raise ConfigError(f"unknown consensus side {side!r}") from exc


class MarketCfg(BaseModel):
    """Polymarket resolution and market-shape settings."""

    model_config = ConfigDict(extra="forbid")

    # binary : per-side slugs built from the base slug + slug_suffix
    # event  : the base slug is a Polymarket event; its per-side market slugs
    #          (``...-gal`` / ``...-draw``) are read from the API
    # negrisk: one negative-risk event holding home/draw/away tokens
    mode: Literal["binary", "event", "negrisk"] = "binary"
    outcome_home: str = "Yes"
    slug_suffix: dict[str, str] = Field(
        default_factory=lambda: {"home": "yes", "draw": "-draw", "away": "-away"}
    )
    outcome_id_fields: list[str] = Field(default_factory=lambda: ["clob_token_ids"])
    outcome_names_field: str = "outcomes"
    request_timeout_sec: float = Field(default=10.0, gt=0)
    round_decimals: int = Field(default=4, ge=0, le=10)

    @field_validator("slug_suffix")
    @classmethod
    def _known_sides(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = set(value) - {"home", "draw", "away"}
        if unknown:
            raise ValueError(f"slug_suffix has unknown sides: {sorted(unknown)}")
        return value


class SpreadCfg(BaseModel):
    """Per-side spread ceilings.

    The draw side of a football match is structurally the widest book on the
    platform: nothing much trades until close, so quotes sit far apart. Real
    observed football books run 0.33-0.99 wide, so these ceilings are deliberately
    loose - they are a sanity gate, not an edge filter. Calibrate them against
    ``market_log.jsonl`` once you have real samples.
    """

    model_config = ConfigDict(extra="forbid")

    home: float = Field(default=0.15, gt=0, lt=1)
    # A football draw book is routinely wider than home/away; 0.10 rejected nearly
    # every real draw market before any data was collected.
    draw: float = Field(default=0.20, gt=0, lt=1)
    away: float = Field(default=0.15, gt=0, lt=1)

    def for_side(self, side: str) -> float:
        """Spread ceiling that applies to ``side``."""
        return float(getattr(self, side))


class AskDepthCfg(BaseModel):
    """Per-side minimum size available at the best ask.

    You can only buy what is offered, so this caps an order regardless of how
    healthy the mid looks. Draw books are thinner than the win markets, so they
    get a lower floor by default. Set these from your own typical order size:
    a floor far above your size rejects tradeable books for no reason.
    """

    model_config = ConfigDict(extra="forbid")

    home: float = Field(default=100.0, ge=0)
    draw: float = Field(default=50.0, ge=0)
    away: float = Field(default=100.0, ge=0)

    def for_side(self, side: str) -> float:
        """Ask-depth floor that applies to ``side``."""
        return float(getattr(self, side))


class DecisionCfg(BaseModel):
    """Costs, liquidity gates and position-sizing limits."""

    model_config = ConfigDict(extra="forbid")

    fee: float = Field(ge=0, lt=1)
    slippage: float = Field(ge=0, lt=1)
    slippage_high_spread: float = Field(ge=0, lt=1)
    high_spread_threshold: float = Field(ge=0, lt=1)
    min_liquidity: float = Field(ge=0)
    max_kelly: float = Field(gt=0, le=1)
    # Hard reject: a book wider than the side's ceiling has a meaningless mid, and
    # crossing it costs more than any realistic edge. A bare number applies to all
    # sides; a mapping sets them per side (draw is stricter by default).
    max_spread: SpreadCfg | None = None
    # Simple scalar fallback, applied to every side when ``max_spread`` is absent.
    max_spread_flat: float = Field(default=0.15, gt=0, lt=1)
    # Hard reject: below this top-of-book size the book cannot absorb a real order.
    min_spread_liquidity: float = Field(default=50.0, ge=0)
    # Hard reject: you can only buy what is offered at the ask. Per side, because
    # a draw book is thinner than the win markets.
    min_ask_size: AskDepthCfg | None = None
    # Scalar fallback applied to every side when ``min_ask_size`` is absent.
    min_ask_size_flat: float = Field(default=100.0, ge=0)
    # Entry price band. Below the floor the market has effectively settled the
    # outcome, so a model disagreeing with it produces a fake edge and no exit;
    # above the ceiling there is not enough upside left to cover fee + slippage.
    min_entry_price: float = Field(default=0.03, gt=0, lt=1)
    max_entry_price: float = Field(default=0.97, gt=0, lt=1)
    # Sides the model is allowed to trade at all. Measured live: away went 0 wins in
    # 9, so it can be switched off without losing anything, while home went 5/11.
    allow_sides: list[Literal["home", "draw", "away"]] = Field(
        default_factory=lambda: ["home", "draw", "away"]
    )
    # Per-side confidence floor, e.g. {"draw": "high"} keeps only strong draw reads.
    min_confidence_by_side: dict[str, Literal["high", "medium", "low"]] = Field(
        default_factory=dict
    )
    # Tie-break order when two sides offer the same net edge.
    prefer_sides: list[Literal["home", "draw", "away"]] = Field(default_factory=list)
    # Minimum net edge, after fee and slippage, before a side is worth trading.
    # Measured on 42 settled signals: edge < 0.02 returned ROI -2.5% while every
    # band above it was positive (+26.8%, +62.3%, +48.6%). A hair above zero is not
    # a real edge - it is inside the noise of an unmodelled cost.
    min_edge: float = Field(default=0.0, ge=0, lt=1)
    # Market-anchored shrinkage (2026-12-21 calibration audit): settled
    # predictions showed raw LLM probs systematically overconfident
    # (118 settled: model mean 0.472 vs realised 0.373, entry mean 0.356;
    # Brier optimal shrinkage k~0.1-0.2). Calibrated prob =
    # mid + k*(raw-mid); edge/Kelly use the calibrated number.
    model_shrinkage: float = Field(default=1.0, gt=0, le=1)

    @field_validator("max_spread", mode="before")
    @classmethod
    def _scalar_spread(cls, value: Any) -> Any:
        """Accept ``max_spread: 0.15`` as shorthand for "the same ceiling everywhere"."""
        if isinstance(value, (int, float)):
            return {side: float(value) for side in ("home", "draw", "away")}
        return value

    @field_validator("min_ask_size", mode="before")
    @classmethod
    def _scalar_ask_depth(cls, value: Any) -> Any:
        """Accept ``min_ask_size: 100`` as shorthand for "the same floor everywhere"."""
        if isinstance(value, (int, float)):
            return {side: float(value) for side in ("home", "draw", "away")}
        return value

    @model_validator(mode="after")
    def _thresholds_ordered(self) -> DecisionCfg:
        if self.slippage_high_spread < self.slippage:
            raise ValueError("slippage_high_spread must be >= slippage")
        tightest = min(
            self.max_spread.for_side(side) for side in ("home", "draw", "away")
        ) if self.max_spread else self.max_spread_flat
        if tightest <= self.high_spread_threshold:
            raise ValueError(
                "max_spread must be greater than high_spread_threshold, otherwise the "
                "slippage switch could never fire before the hard reject"
            )
        return self

    def spread_ceiling(self, side: str) -> float:
        """Spread ceiling for one side, honouring the per-side config when present."""
        return self.max_spread.for_side(side) if self.max_spread else self.max_spread_flat

    def ask_floor(self, side: str) -> float:
        """Minimum ask-side depth for one side."""
        return (
            self.min_ask_size.for_side(side)
            if self.min_ask_size
            else self.min_ask_size_flat
        )


class RuntimeCfg(BaseModel):
    """Execution knobs shared by the whole run."""

    model_config = ConfigDict(extra="forbid")

    fail_fast: bool = True
    timeout_sec: float = Field(gt=0)
    retries: int = Field(ge=1)
    signal_dir: str = Field(min_length=1)
    log_level: str = "INFO"
    # Only analyse matches kicking off within this many hours. ``None`` means no
    # limit. Team news lands a few hours before kick-off, so analysing a fixture a
    # day early gives the injury agent stale information - but it also changes what
    # the model sees, so results before and after are not comparable.
    analyse_within_hours: float | None = Field(default=None, gt=0)
    # League tags swept during discovery. ``None`` keeps the built-in list. Adding
    # a tag is how coverage grows; an unknown tag simply returns no fixtures.
    discovery_tags: list[str] | None = None
    use_real_stats: bool = True
    use_real_injuries: bool = True


class LiveCfg(BaseModel):
    """Real-money trading for recorded signals.

    Log-only until the CLOB trader is built and reviewed: with
    ``mode="log_only"`` the loop records the exact order it WOULD place and
    places nothing. ``mode="live"`` places real GTC limit BUY orders via
    py-clob-client-v2 (migrated 2026-12-07; v1 archived, CLOB V2); it
    needs ``SSP_SIGNING_KEY`` plus
    ``CLOB_API_KEY`` / ``CLOB_API_SECRET`` / ``CLOB_API_PASSPHRASE`` in ``.env``
    and refuses loudly without them. ``funder`` is REQUIRED in live mode:
    the signing wallet holds no cash, the funder wallet funds the orders.
    ``starting_cash_usdc`` is the funder wallet's cash at the last verified
    check - the local cash ledger starts from it, so update it whenever the
    wallet is topped up; the code never guesses a top-up.
    ``shares_per_order`` is the fixed order size in shares: 10.0 shares per bet
    (Ryan decided 2026-12-06; it was a fixed $5 stake = 5/entry shares). The
    amount per bet is 10 x the entry price (about $3.50-$6.50 across the 0.35-0.65
    entry band, $3.90 at 0.39); 10 shares clears the >= 5-share minimum across
    the whole band. Ryan confirmed 2026-12-04 that 1U = 1 USDC.
    The caps are safety rails for live mode.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    mode: Literal["log_only", "live"] = "log_only"
    # When a line is deliberately paused in log_only mode, record this
    # machine-readable reason on every intent (user 2026-12-29 soccer pause).
    log_only_reason: str | None = None
    shares_per_order: float = Field(default=10.0, ge=5.0)
    # Tiered sizing (Ryan 2026-12-13): per-bet shares by edge band x
    # confidence, 5-40 shares, live trial. When on, shares_per_order is
    # ignored for soccer signals. NBA/esports overrides turn it off.
    tiered_sizing: bool = False
    # Per-order premium cap (user 2026-12-19, soccer): tiered sizing may
    # not exceed this USDC amount per order, conversion headroom included.
    # None = no per-order cap (NBA/esports overrides).
    max_order_usdc: float | None = Field(default=None, gt=0)
    # Large-edge guardrail (user 2026-12-21): an edge above this cap is a
    # defect signal (missing injury data / model overreaction to news the
    # market already priced), not free money - settled edge>=0.20 went 3W/8.
    # Live placement is skipped; the prediction still records as simulation.
    # None = no cap (shadow/sim configs keep recording every signal).
    max_edge_live: float | None = Field(default=None, gt=0, lt=1)
    # Low-price live floor (user 2026-12-24): below this order price the
    # model systematically overclaims (12-22..24 live <0.25 went 0W/7,
    # -$7.40 across NBA main + reverse-away). Live placement is skipped;
    # the signal still records as simulation. None = no floor.
    min_entry_price_live: float | None = Field(default=None, gt=0, lt=1)
    # Maker mode (Ryan decided 2026-12-10, "maker"): place the limit 1
    # tick below the best ask so the order rests on the book (maker, 0 fee)
    # instead of crossing the ask (taker, 0.05 fee, ~$0.12/order, ~3.2% of
    # stake). The limit is min(entry, best_ask - 0.01), never above the
    # signal entry. A resting order may not fill (Nets precedent) - that is
    # the trade-off for the fee saving. Maker-to-market conversion (Ryan
    # decided 2026-12-10, maker first, convert to market 30 min before
    # kickoff if unfilled): a resting order still unfilled this many
    # minutes before kickoff is cancelled and re-bought at the best ask
    # (taker), so the trade gets on instead of lapsing unfilled; see
    # convert_to_market_* below.
    maker_mode: bool = False
    # Maker-to-market conversion window (minutes before kickoff): a resting
    # order enters the conversion window this close to kickoff. A conversion
    # buys the unfilled remainder at the current best ask (limit order at
    # the ask, so it fills immediately as a taker and never pays more than
    # the ask) and is capped at signal ask + convert_price_cap_usdc: if
    # the ask ran past the cap the order stays resting (no chasing). Each row
    # converts at most once (converted_from_order_id); after kickoff nothing
    # converts (no in-play buying on a pre-match signal).
    convert_to_market_minutes_before_kickoff: float = Field(default=30.0, gt=0)
    convert_price_cap_usdc: float = Field(default=0.01, ge=0)
    # Hard conversion cap basis (user 2026-12-29): model lines may convert
    # only at ask <= signal ask + cap and only while model_prob - ask > 0.
    # The reverse-away trial explicitly overrides both to preserve its
    # previously approved entry+0.02 / hard-coded-edge specification.
    convert_cap_basis: Literal["signal_ask", "entry"] = "signal_ask"
    convert_require_positive_remaining_edge: bool = True
    max_daily_loss_usdc: float = Field(default=20.0, gt=0)
    max_open_exposure_usdc: float = Field(default=50.0, gt=0)
    # REQUIRED in live mode: the funding wallet address (the wallet whose
    # cash funds the orders). None means the signer address - which holds no
    # cash - so a live config without a funder is refused at load time.
    funder: str | None = None
    # Funder wallet cash (USDC) at the last verified check: $24.47 on
    # 2026-12-07 (verified via the sig_type=3 balance read + Ryan's
    # screenshot). The cash ledger starts here; update it on every top-up.
    # Default 0.0 fails closed (all live orders blocked).
    starting_cash_usdc: float = Field(default=0.0, ge=0)
    # SOCKS5 proxy for the trader's CLOB traffic, e.g.
    # "socks5://127.0.0.1:1080". The sandbox egress is US-blocked by
    # Polymarket (403 on orders), so live orders go through the SOCKS
    # tunnel to Ryan's PC (Tailscale). None = default egress (live
    # orders 403-fail from the sandbox). Only the trader's
    # py-clob-client-v2 calls use it; the loop's own market-data client
    # is untouched.
    socks_proxy: str | None = None
    # Signature type for the funder wallet's BALANCE read
    # (py-clob-client-v2): 3 = deposit wallet (ERC-1271, Polymarket
    # account wallet). Verified 2026-12-07: get_balance_allowance
    # returns $0 for sig 1/2 and the real balance ($24.47, matching
    # Ryan's screenshot) for sig 3. The client used to default to EOA
    # (0), which reads the SIGNER's balance (0). In v2 the balance
    # call reads the CLIENT's signature_type (order_signature_type
    # below), so both are 3. Keep 3 unless the wallet changes.
    signature_type: int = Field(default=3, ge=0, le=3)
    # Signature type for ORDER SIGNING (py-clob-client-v2
    # SignatureTypeV2): 0 = EOA, 1 = POLY_PROXY, 2 = POLY_GNOSIS_SAFE,
    # 3 = POLY_1271 (deposit wallet, ERC-1271). V2 MIGRATION 2026-12-07
    # (Ryan approved): v1's py-order-utils enum had NO 3 for signing,
    # so sig 3 was rejected client-side ("Invalid order inputs", #106)
    # and the fix used 1 — but the v1 client itself was then rejected
    # server-side ("invalid order version", CLOB V2, #107). v2's
    # POLY_1271 signs via ERC-7739 nested TypedDataSign (verified
    # offline in the v2 client source), so 3 is now correct for BOTH
    # the balance read and order signing.
    order_signature_type: int = Field(default=3, ge=0, le=3)

    @model_validator(mode="after")
    def _live_needs_funder(self) -> LiveCfg:
        """Live mode cannot trade without the funding wallet."""
        if self.mode == "live" and not (self.funder or "").strip():
            raise ValueError(
                "live mode requires live.funder: the signing wallet holds no "
                "cash, the funder wallet funds the orders"
            )
        return self


class SimulateCfg(BaseModel):
    """``--simulate``: real model calls through one gateway, mocked order book.

    ``models`` maps ``agent -> model id`` on the ``provider`` gateway. Leaving a
    value empty falls back to that provider's configured ``model``.
    ``reasoning`` maps ``agent -> reasoning settings`` and is applied per role,
    because thinking helps some models and empties the answer on others.
    """

    model_config = ConfigDict(extra="forbid")

    provider: str = "openrouter"
    models: dict[str, str] = Field(default_factory=dict)
    reasoning: dict[str, ReasoningCfg] = Field(default_factory=dict)
    max_tokens: dict[str, Annotated[int, Field(gt=0)]] = Field(default_factory=dict)

    @field_validator("models", "reasoning", "max_tokens")
    @classmethod
    def _known_agents(cls, value: dict[str, Any]) -> dict[str, Any]:
        unknown = set(value) - set(ANALYST_AGENTS)
        if unknown:
            raise ValueError(f"simulate config has unknown agents: {sorted(unknown)}")
        return value

    def model_for(self, agent: str, default: str) -> str:
        """Model id to use for ``agent``, falling back to the provider default."""
        chosen = self.models.get(agent, "").strip()
        return chosen or default

    def reasoning_for(self, agent: str) -> ReasoningCfg:
        """Reasoning settings for ``agent`` (disabled when not configured)."""
        return self.reasoning.get(agent, ReasoningCfg())

    def max_tokens_for(self, agent: str) -> int | None:
        """Completion-token cap for ``agent`` (None means gateway default)."""
        return self.max_tokens.get(agent)


class Settings(BaseModel):
    """Root configuration object handed to every layer."""

    model_config = ConfigDict(extra="forbid")

    # Sport this config drives. "soccer" is the original pipeline; "nba" selects
    # the basketball prompts, the 2-outcome moneyline matcher and the NBA ledger.
    # Defaults to soccer so existing configs (incl. default.yaml) are unaffected.
    sport: Literal["soccer", "nba"] = "soccer"

    providers: dict[str, ProviderCfg]
    fallbacks: FallbacksCfg
    consensus: ConsensusCfg
    market: MarketCfg = Field(default_factory=MarketCfg)
    decision: DecisionCfg
    runtime: RuntimeCfg
    simulate: SimulateCfg = Field(default_factory=SimulateCfg)
    live: LiveCfg = Field(default_factory=LiveCfg)

    @model_validator(mode="after")
    def _known_providers(self) -> Settings:
        missing = [
            name
            for name in CLIENT_PROVIDERS
            if name != REQUIRED_PROVIDER_EXCEPTION and name not in self.providers
        ]
        if missing:
            raise ValueError(f"providers config is missing: {missing}")
        for agent in AGENT_NAMES:
            fb = self.fallbacks.for_agent(agent)
            if fb not in self.providers:
                raise ValueError(f"fallbacks.{agent} points at unknown provider {fb!r}")
        return self

    def provider(self, name: str) -> ProviderCfg:
        """Return the config block for a provider, or raise :class:`ConfigError`."""
        try:
            return self.providers[name]
        except KeyError as exc:
            raise ConfigError(f"unknown provider {name!r}") from exc

    def require(self, name: str) -> ProviderCfg:
        """Return a provider block that the caller cannot work without."""
        if name not in self.providers:
            raise ConfigError(
                f"provider {name!r} is not configured; add it under providers: in the YAML"
            )
        return self.providers[name]


def _project_root() -> Path:
    """Repository root when running from a source checkout."""
    return Path(__file__).resolve().parents[2]


def default_config_path() -> Path:
    """Locate ``config/default.yaml`` via ``$SSP_CONFIG``, CWD, or the checkout."""
    override = os.environ.get("SSP_CONFIG")
    if override:
        return Path(override).expanduser()
    candidates = (Path.cwd() / "config" / "default.yaml", _project_root() / "config" / "default.yaml")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[-1]


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"config file {path} must contain a mapping at the top level")
    return raw


def _apply_env_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    """Let ``SSP_RUNTIME_LOG_LEVEL`` / ``SSP_RUNTIME_FAIL_FAST`` beat the YAML file."""
    runtime = dict(raw.get("runtime") or {})
    for key in ("log_level", "fail_fast", "signal_dir"):
        value = os.environ.get(f"SSP_RUNTIME_{key.upper()}")
        if value is None:
            continue
        runtime[key] = value.lower() in {"1", "true", "yes"} if key == "fail_fast" else value
    raw["runtime"] = runtime
    return raw


def _env_file_candidates(start: Path) -> list[Path]:
    """Return existing ``.env`` files: the project tree first, then the user home.

    Walking up from the project covers ``project/.env`` and any parent folder.
    The user's home directory is checked last so a key stored once in
    ``C:\\Users\\<name>\\.env`` keeps working after the project moves to another
    drive, where walking up would never reach it.
    """
    found: list[Path] = []
    for directory in (start, *start.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            found.append(candidate)
    home_env = Path.home() / ".env"
    if home_env.is_file() and home_env not in found:
        found.append(home_env)
    return found


def _read_env_text(path: Path) -> str:
    """Decode a dotenv file, tolerating UTF-16 BOMs written by Windows shells.

    ``powershell > file`` and ``Out-File`` default to UTF-16LE, which
    ``python-dotenv`` rejects with a UnicodeDecodeError. Reading the BOM ourselves
    keeps a hand-written ``.env`` usable instead of crashing the whole run.
    """
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def load_env_files(start: Path | None = None) -> list[Path]:
    """Load every ``.env`` found from ``start`` upward, without overriding existing vars.

    Files nearer the working directory win, matching ``python-dotenv``'s lookup
    order, but each file is decoded defensively so a UTF-16 file cannot abort the
    pipeline. Values already present in the real environment always win.

    Returns:
        The paths that were read, nearest first.
    """
    from dotenv import dotenv_values

    loaded: list[Path] = []
    for path in _env_file_candidates(start or Path.cwd()):
        try:
            values = _parse_env(path)
        except (OSError, ValueError) as exc:
            logger.warning("skipping unreadable .env at {}: {}", path, exc)
            continue
        for key, value in values.items():
            if value is not None and not os.environ.get(key):
                os.environ[key] = value
        loaded.append(path)
    return loaded


def _parse_env(path: Path) -> dict[str, str]:
    """Parse one dotenv file after decoding it as UTF-16-aware text."""
    import io

    from dotenv import dotenv_values

    text = _read_env_text(path)
    parsed = dotenv_values(stream=io.StringIO(text))
    return {key: value for key, value in parsed.items() if value is not None}

def load_settings(config_path: Path | str | None = None, *, load_env_file: bool = True) -> Settings:
    """Load ``.env`` then YAML into a validated :class:`Settings`."""
    if load_env_file:
        load_env_files()
    path = Path(config_path).expanduser() if config_path else default_config_path()
    raw = _apply_env_overrides(_read_yaml(path))
    try:
        return Settings.model_validate(raw)
    except Exception as exc:  # pydantic ValidationError carries a long report
        raise ConfigError(f"invalid config in {path}: {exc}") from exc


def resolve_api_key(cfg: ProviderCfg) -> str | None:
    """Return the API key for a provider from its configured environment variable."""
    value = os.environ.get(cfg.api_key_env, "").strip()
    return value or None


def missing_keys(settings: Settings) -> list[str]:
    """Return ``provider: ENV_VAR`` entries whose key is absent or empty."""
    return [
        f"{name}: {cfg.api_key_env}"
        for name, cfg in settings.providers.items()
        if resolve_api_key(cfg) is None
    ]


__all__ = [
    "AGENT_NAMES",
    "ANALYST_AGENTS",
    "CLIENT_PROVIDERS",
    "ConsensusCfg",
    "DecisionCfg",
    "FallbacksCfg",
    "MarketCfg",
    "ProviderCfg",
    "RuntimeCfg",
    "Settings",
    "SimulateCfg",
    "default_config_path",
    "load_settings",
    "missing_keys",
    "resolve_api_key",
]
