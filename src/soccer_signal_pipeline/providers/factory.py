"""Build providers from :class:`Settings`, plus the dry-run fixture provider."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from .._compat import logger
from ..config import CLIENT_PROVIDERS, ProviderCfg, Settings, resolve_api_key
from ..errors import ConfigError
from .anthropic_provider import AnthropicProvider
from .base import LLMProvider
from .gemini_provider import GeminiProvider
from .openai_compat import DEFAULT_BASE_URLS, OpenAICompatProvider
from .openrouter_provider import OpenRouterProvider

OPENAI_COMPAT_NAMES = frozenset(DEFAULT_BASE_URLS)
DRY_RUN_KEY = "dry-run"
# The four analyst roles; --simulate assigns one model to each.
AGENT_ROLES: tuple[str, ...] = ("stats", "injury", "tactics", "verify")


def build_provider(name: str, settings: Settings) -> LLMProvider:
    """Instantiate one provider by logical name.

    Args:
        name: One of ``gemini``, ``grok``, ``claude``, ``deepseek``, ``chatgpt``.
        settings: Validated settings supplying the provider block and runtime knobs.

    Returns:
        A concrete :class:`LLMProvider`.

    Raises:
        ConfigError: The name is unknown or ``base_url`` is missing where required.
    """
    cfg: ProviderCfg = settings.provider(name)
    runtime = settings.runtime
    if name == "gemini":
        return GeminiProvider(name, cfg, timeout_sec=runtime.timeout_sec, retries=runtime.retries)
    if name == "claude":
        return AnthropicProvider(
            name, cfg, timeout_sec=runtime.timeout_sec, retries=runtime.retries
        )
    if name == "openrouter":
        return OpenRouterProvider(
            name,
            cfg,
            timeout_sec=runtime.timeout_sec,
            retries=runtime.retries,
            fallback_model=cfg.fallback_model,
        )
    if name in OPENAI_COMPAT_NAMES:
        return OpenAICompatProvider(
            name, cfg, timeout_sec=runtime.timeout_sec, retries=runtime.retries
        )
    raise ConfigError(
        f"no provider implementation for {name!r}; known: {sorted(CLIENT_PROVIDERS)}"
    )


def build_all(settings: Settings) -> dict[str, LLMProvider]:
    """Build every configured provider once; failures are reported, not raised."""
    providers: dict[str, LLMProvider] = {}
    for name in settings.providers:
        try:
            providers[name] = build_provider(name, settings)
        except ConfigError as exc:
            logger.warning("provider {} could not be built: {}", name, exc)
    return providers


class FixtureProvider(LLMProvider):
    """Deterministic provider used by ``--dry-run``: returns canned JSON, never touches the network."""

    def __init__(self, name: str, responses: list[str], *, timeout_sec: float = 1.0) -> None:
        """Store the canned responses in call order (the last one repeats)."""
        cfg = ProviderCfg(api_key_env="DRY_RUN", model=f"fixture:{name}", base_url=None)
        super().__init__(cfg, timeout_sec=timeout_sec, retries=1)
        self.name = name
        self.api_key = DRY_RUN_KEY  # fixtures never leave the machine
        self._responses = [r for r in responses if r]
        self.calls: int = 0

    def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
        """Return the next canned response (the last one repeats indefinitely)."""
        if not self._responses:
            raise ConfigError(f"fixture provider {self.name!r} has no responses")
        index = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return self._responses[index]


def load_fixture_text(path: Path) -> str:
    """Read a JSON fixture file and re-serialise it as compact JSON text."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    return json.dumps(payload, ensure_ascii=False)


def make_fixture_provider(
    name: str, paths: list[Path]
) -> FixtureProvider:
    """Build a :class:`FixtureProvider` from one or more fixture files."""
    return FixtureProvider(name, [load_fixture_text(p) for p in paths])


_Factory = Callable[[str, Settings], LLMProvider]


def provider_factory(dry_run: bool, fixtures: dict[str, list[Path]] | None = None) -> _Factory:
    """Return a factory that builds live providers, or fixtures when ``dry_run``."""

    def _build(name: str, settings: Settings) -> LLMProvider:
        if dry_run:
            paths = (fixtures or {}).get(name, [])
            return make_fixture_provider(name, paths)
        return build_provider(name, settings)

    return _build


def has_key(settings: Settings, name: str) -> bool:
    """True when the provider's API key is present in the environment."""
    return resolve_api_key(settings.provider(name)) is not None


def build_simulate_providers(
    settings: Settings, gateway: str | None = None
) -> dict[str, LLMProvider]:
    """Route every agent role through one gateway, one model per role.

    Each returned provider is a separate instance so ``--simulate`` can give the
    stats/injury/tactics/verify agents different models while sharing one API key.

    Raises:
        ConfigError: The gateway is not configured or has no API key.
    """
    name = gateway or settings.simulate.provider
    cfg = settings.require(name)
    if resolve_api_key(cfg) is None:
        raise ConfigError(
            f"--simulate needs {cfg.api_key_env} for provider {name!r}; "
            "add it to .env (see .env.example)"
        )
    runtime = settings.runtime
    built: dict[str, LLMProvider] = {
        agent: OpenRouterProvider(
            name,
            cfg.model_copy(
                update={
                    "model": settings.simulate.model_for(agent, cfg.model),
                    "reasoning": settings.simulate.reasoning_for(agent),
                    "max_tokens": settings.simulate.max_tokens_for(agent),
                }
            ),
            timeout_sec=runtime.timeout_sec,
            retries=runtime.retries,
            fallback_model=cfg.fallback_model,
        )
        for agent in AGENT_ROLES
    }
    built[name] = built[AGENT_ROLES[0]]
    return built


__all__ = [
    "FixtureProvider",
    "build_all",
    "build_provider",
    "build_simulate_providers",
    "has_key",
    "load_fixture_text",
    "make_fixture_provider",
    "provider_factory",
]
