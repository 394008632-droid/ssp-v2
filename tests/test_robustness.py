"""Robustness against real-model output: over-long text and dead connections."""

from __future__ import annotations

import pytest

from soccer_signal_pipeline.config import ProviderCfg, Settings
from soccer_signal_pipeline.errors import ProviderTransient, ProviderUnreachable
from soccer_signal_pipeline.models import SUMMARY_MAX_CHARS, ProbTriple, TacticsResult
from soccer_signal_pipeline.providers.base import LLMProvider
from soccer_signal_pipeline.providers.openrouter_provider import OpenRouterProvider


def _tactics(summary: str) -> TacticsResult:
    """Build a tactics result with the given narrative."""
    return TacticsResult(
        tactics_summary=summary,
        win_prob_adjustment=0.0,
        initial_probs=ProbTriple(home=0.45, draw=0.28, away=0.27),
    )


def test_short_summary_is_untouched() -> None:
    """A narrative inside the budget passes through verbatim."""
    text = "USA press high and force Mexico long; the left channel is exposed."
    assert _tactics(text).tactics_summary == text


def test_over_long_summary_is_truncated_not_rejected() -> None:
    """Real models overshoot the brief; that must not discard a valid estimate.

    Previously a 320-character narrative failed validation twice and aborted the
    whole run, throwing away the probability estimate that was perfectly fine.
    """
    text = "USA will press high. " * 40
    result = _tactics(text)
    assert len(result.tactics_summary) <= SUMMARY_MAX_CHARS + 3
    assert result.tactics_summary.endswith("...")
    assert not result.tactics_summary.endswith(" ...")
    assert result.initial_probs.home == pytest.approx(0.45)


def test_truncation_breaks_on_a_word_boundary() -> None:
    """The cap cuts at a space so the text stays readable."""
    result = _tactics("word " * 200)
    body = result.tactics_summary.removesuffix("...")
    assert not body.endswith(" ")
    assert all(part == "word" for part in body.split())


def test_exactly_at_the_limit_is_kept() -> None:
    """A narrative of exactly the budget is not modified."""
    text = "a" * SUMMARY_MAX_CHARS
    assert _tactics(text).tactics_summary == text


class _DeadModel(OpenRouterProvider):
    """Primary model refuses connections, fallback answers."""

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self.seen: list[str] = []

    def _attempt(self, system: str, user: str, json_mode: bool) -> str:
        """Record the model; the primary is unreachable."""
        self.seen.append(self.model)
        if self.model != self.fallback_model:
            raise ProviderUnreachable("connection error", provider=self.name)
        return '{"ok": true}'


def test_dead_connection_fails_over_immediately(settings: Settings) -> None:
    """An unreachable model switches to the fallback without burning retries."""
    cfg = settings.providers["openrouter"].model_copy(
        update={"model": "dead/model", "fallback_model": "live/model"}
    )
    provider = _DeadModel("openrouter", cfg, timeout_sec=5, retries=3, fallback_model="live/model")
    provider.api_key = "sk-or-v1-test"
    assert provider.chat("s", "u") == '{"ok": true}'
    # Exactly one attempt on each model: no retry loop against a dead route.
    assert provider.seen == ["dead/model", "live/model"]


def test_both_models_unreachable_becomes_transient(settings: Settings) -> None:
    """If the fallback is also unreachable, the error is retryable rather than fatal.

    A momentary network blip would otherwise abort the run even though the next
    attempt seconds later would have worked.
    """

    class _AllDead(OpenRouterProvider):
        def _attempt(self, system: str, user: str, json_mode: bool) -> str:
            """Every model refuses the connection."""
            raise ProviderUnreachable("connection error", provider=self.name)

    cfg = settings.providers["openrouter"].model_copy(update={"fallback_model": "backup/model"})
    provider = _AllDead("openrouter", cfg, timeout_sec=5, retries=3, fallback_model="backup/model")
    provider.api_key = "sk-or-v1-test"
    with pytest.raises(ProviderTransient, match="unreachable"):
        provider._raw_chat("s", "u", False)


def test_unreachable_is_not_retried_by_base_chat() -> None:
    """The base retry policy only retries transient errors, so connection death is fast."""
    attempts = {"n": 0}

    class _Never(LLMProvider):
        name = "never"

        def __init__(self) -> None:
            super().__init__(ProviderCfg(api_key_env="X", model="m"), timeout_sec=5, retries=3)
            self.api_key = "x"

        def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
            attempts["n"] += 1
            raise ProviderUnreachable("refused", provider=self.name)

    with pytest.raises(ProviderUnreachable):
        _Never().chat("s", "u")
    assert attempts["n"] == 1


def test_transient_is_still_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Genuine transient errors keep their exponential-backoff retries."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    attempts = {"n": 0}

    class _Flaky(LLMProvider):
        name = "flaky"

        def __init__(self) -> None:
            super().__init__(ProviderCfg(api_key_env="X", model="m"), timeout_sec=5, retries=3)
            self.api_key = "x"

        def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise ProviderTransient("slow down", provider=self.name, status=429)
            return "ok"

    assert _Flaky().chat("s", "u") == "ok"
    assert attempts["n"] == 3

def test_trailing_comma_is_repaired() -> None:
    """A trailing comma must not cost a whole match.

    Observed live: the model emitted ``{"a":1,}`` twice, both attempts were
    rejected, and four completions were wasted on one character.
    """
    from soccer_signal_pipeline.agents._common import parse_json

    assert parse_json('{"a":1,}') == {"a": 1}
    assert parse_json('{"a":[1,2,],"b":{"c":3,}}') == {"a": [1, 2], "b": {"c": 3}}


def test_genuinely_broken_json_still_fails() -> None:
    """Repair must not hide real corruption."""
    import pytest

    from soccer_signal_pipeline.agents._common import parse_json
    from soccer_signal_pipeline.errors import AgentOutputError

    with pytest.raises(AgentOutputError):
        parse_json("{oops}")
    with pytest.raises(AgentOutputError):
        parse_json("[1, 2, 3]")

def test_empty_answer_retries_without_reasoning() -> None:
    """Reasoning that eats the whole budget must not lose the match.

    Observed live: deepseek-v4.1-flash returned an empty completion with reasoning
    on. Reasoning tokens are billed against the output budget, so a chatty model can
    spend all of it before emitting a visible character. Dropping the switch for one
    call recovers the answer instead of aborting the match.
    """
    from soccer_signal_pipeline.config import ProviderCfg, ReasoningCfg
    from soccer_signal_pipeline.providers.base import LLMProvider

    class _NeedsNoReasoning(LLMProvider):
        name = "probe"

        def __init__(self) -> None:
            cfg = ProviderCfg(
                api_key_env="X", model="m",
                reasoning=ReasoningCfg(enabled=True, effort="low"),
            )
            super().__init__(cfg, timeout_sec=5, retries=1)
            self.api_key = "x"
            self.seen: list[bool] = []

        def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
            enabled = self.cfg.reasoning.enabled
            self.seen.append(enabled)
            return "" if enabled else '{"ok": true}'

    provider = _NeedsNoReasoning()
    assert provider.chat("s", "u") == '{"ok": true}'
    assert provider.seen == [True, False]
    # the configured switch is restored afterwards
    assert provider.cfg.reasoning.enabled is True


def test_empty_answer_without_reasoning_still_errors() -> None:
    """With reasoning off, an empty answer is a real failure."""
    import pytest

    from soccer_signal_pipeline.config import ProviderCfg
    from soccer_signal_pipeline.errors import ProviderError
    from soccer_signal_pipeline.providers.base import LLMProvider

    class _Silent(LLMProvider):
        name = "silent"

        def __init__(self) -> None:
            super().__init__(
                ProviderCfg(api_key_env="X", model="m"), timeout_sec=5, retries=1
            )
            self.api_key = "x"

        def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
            return "   "

    with pytest.raises(ProviderError, match="empty response"):
        _Silent().chat("s", "u")


def test_empty_answer_falls_back_to_the_backup_model(monkeypatch) -> None:
    """An empty body is not an exception, so the provider fallback never sees it.

    Observed live: a match aborted because the stats model returned an empty
    completion while a usable fallback_model was configured the whole time.
    """
    from soccer_signal_pipeline.config import ProviderCfg
    from soccer_signal_pipeline.providers.base import LLMProvider

    monkeypatch.setattr(
        "soccer_signal_pipeline.providers.base.resolve_api_key",
        lambda cfg: "test-key",
    )

    class _Flaky(LLMProvider):
        name = "flaky"

        def __init__(self) -> None:
            super().__init__(
                ProviderCfg(
                    api_key_env="FLAKY_KEY", model="primary", fallback_model="backup"
                ),
                timeout_sec=5,
                retries=1,
            )
            self.used: list[str] = []

        def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
            self.used.append(self.model)
            return "" if self.model == "primary" else '{"ok": true}'

    provider = _Flaky()
    assert provider.chat("s", "u") == '{"ok": true}'
    assert provider.used == ["primary", "backup"]
    assert provider.model == "primary", "the configured model must be restored"


def test_json_gets_a_third_attempt() -> None:
    """A model that mangles its JSON twice still gets one more chance.

    Live: "answer is not valid JSON: Expecting ':' delimiter" twice in a row aborted
    the match, wasting the four completions that had already produced the match.
    """
    from soccer_signal_pipeline.agents._common import MAX_JSON_ATTEMPTS, call_json
    from soccer_signal_pipeline.models import RecentForm
    from soccer_signal_pipeline.providers.base import LLMProvider

    attempts: list[int] = []

    class _Mangles(LLMProvider):
        name = "mangler"
        api_key = "k"

        def __init__(self) -> None:
            from soccer_signal_pipeline.config import ProviderCfg

            super().__init__(ProviderCfg(api_key_env="X", model="m"), timeout_sec=5, retries=1)
            self.api_key = "k"

        def _raw_chat(self, system: str, user: str, json_mode: bool) -> str:
            attempts.append(1)
            # correct only on the final attempt
            if len(attempts) < MAX_JSON_ATTEMPTS:
                return '{broken json'
            return '{"matches":10,"wins":5,"draws":3,"losses":2,"goals_for":1.4,"goals_against":1.1,"over25_rate":0.5}'

    result = call_json(_Mangles(), "give me form", RecentForm, agent="stats")
    assert result.wins == 5
    assert len(attempts) == MAX_JSON_ATTEMPTS
