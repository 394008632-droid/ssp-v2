"""Compatibility shims for tenacity and loguru.

Both are hard dependencies of a normal install. In a stripped-down environment
(no network to fetch wheels) the package must still import and its pure layers
must still be testable, so we provide minimal equivalents with the same call
surface this project uses.
"""

from __future__ import annotations

import functools
import logging
import sys
import time
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")


# --------------------------------------------------------------------------- tenacity
try:
    from tenacity import RetryError, Retrying  # type: ignore[import-not-found]
    from tenacity import retry_if_exception_type, stop_after_attempt, wait_exponential

    HAS_TENACITY = True
except ModuleNotFoundError:  # pragma: no cover - minimal environment
    HAS_TENACITY = False

    class RetryError(Exception):
        """Raised when every attempt failed; carries the last exception."""

        def __init__(self, last_attempt: BaseException) -> None:
            super().__init__(str(last_attempt))
            self.last_attempt = last_attempt

    class _Backoff:
        """Exponential-backoff loop used in place of tenacity.Retrying."""

        def __init__(
            self,
            *,
            attempts: int,
            initial_delay: float,
            max_delay: float,
            retry_on: tuple[type[BaseException], ...],
        ) -> None:
            self.attempts = attempts
            self.initial_delay = initial_delay
            self.max_delay = max_delay
            self.retry_on = retry_on

        def __call__(self, fn: Callable[[], T]) -> T:
            delay = self.initial_delay
            for attempt in range(1, self.attempts + 1):
                try:
                    return fn()
                except self.retry_on as exc:
                    if attempt == self.attempts:
                        raise  # mirrors tenacity's reraise=True
                    time.sleep(delay)
                    delay = min(delay * 2, self.max_delay)
            raise AssertionError("unreachable")  # pragma: no cover


def run_with_retry(
    fn: Callable[[], T],
    *,
    attempts: int,
    retry_on: tuple[type[BaseException], ...],
    initial_delay: float,
    max_delay: float,
) -> T:
    """Call ``fn`` with exponential backoff, re-raising the final error unwrapped.

    Args:
        fn: Zero-argument callable to execute.
        attempts: Maximum number of attempts, ``>= 1``.
        retry_on: Exception types that are worth retrying.
        initial_delay: First backoff delay in seconds.
        max_delay: Ceiling for the backoff delay in seconds.

    Returns:
        Whatever ``fn`` returns on the first successful attempt.

    Raises:
        BaseException: The last error raised by ``fn``, unwrapped from RetryError.
    """
    if HAS_TENACITY:
        retrying = Retrying(
            stop=stop_after_attempt(attempts),
            wait=wait_exponential(multiplier=initial_delay, max=max_delay),
            retry=retry_if_exception_type(retry_on),
            reraise=True,
        )
        return retrying(fn)
    return _Backoff(
        attempts=attempts,
        initial_delay=initial_delay,
        max_delay=max_delay,
        retry_on=retry_on,
    )(fn)


# --------------------------------------------------------------------------- loguru
try:
    from loguru import logger  # type: ignore[import-not-found]

    HAS_LOGURU = True
except ModuleNotFoundError:  # pragma: no cover - minimal environment
    HAS_LOGURU = False

    class _StdlibLogger:
        """loguru-compatible subset backed by the stdlib logger."""

        _FORMAT = "%(asctime)s | %(levelname)-7s | %(message)s"

        def __init__(self) -> None:
            self._log = logging.getLogger("soccer_signal_pipeline")
            self._log.propagate = False
            if not self._log.handlers:
                handler = logging.StreamHandler(sys.stderr)
                handler.setFormatter(logging.Formatter(self._FORMAT))
                self._log.addHandler(handler)
            self._log.setLevel(logging.INFO)

        def bind(self, **_context: Any) -> _StdlibLogger:
            """Return self; structured context is dropped in the fallback."""
            return self

        def _emit(self, level: int, message: str, *args: Any) -> None:
            text = message.format(*args) if args else message
            self._log.log(level, text)

        def debug(self, message: str, *args: Any, **_kw: Any) -> None:
            """Log a debug message."""
            self._emit(logging.DEBUG, message, *args)

        def info(self, message: str, *args: Any, **_kw: Any) -> None:
            """Log an info message."""
            self._emit(logging.INFO, message, *args)

        def warning(self, message: str, *args: Any, **_kw: Any) -> None:
            """Log a warning message."""
            self._emit(logging.WARNING, message, *args)

        def error(self, message: str, *args: Any, **_kw: Any) -> None:
            """Log an error message."""
            self._emit(logging.ERROR, message, *args)

        def exception(self, message: str, *args: Any, **_kw: Any) -> None:
            """Log an error message together with the active exception."""
            self._log.exception(message.format(*args) if args else message)

        def remove(self) -> None:
            """Drop the single handler (no-op when absent)."""
            self._log.handlers.clear()

        def add(self, _sink: Any = None, **kwargs: Any) -> int:
            """Install a stderr handler; returns a synthetic sink id."""
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(logging.Formatter(self._FORMAT))
            self._log.addHandler(handler)
            if "level" in kwargs:
                self._log.setLevel(str(kwargs["level"]).upper())
            return 0

    logger = _StdlibLogger()


LOG_FORMAT = (
    "<green>{time:HH:mm:ss}</green> | <level>{level: <7}</level> | "
    "<level>{message}</level>"
)


def configure_logging(level: str = "INFO") -> None:
    """Point the logger's stderr sink at ``level`` with a compact, readable format.

    The default loguru format repeats the full module path on every line, which
    buries the actual pipeline messages. Each record already carries its match and
    step through ``bind``, so the source path adds nothing.
    """
    logger.remove()
    if HAS_LOGURU:
        logger.add(sys.stderr, level=level.upper(), format=LOG_FORMAT, colorize=True)
        return
    logger.add(sys.stderr, level=level.upper())


def timed(fn: Callable[..., T]) -> Callable[..., T]:
    """Record wall-clock duration of each call on ``wrapper.last_elapsed_ms``."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> T:
        """Run ``fn`` and record its duration on the wrapper."""
        start = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            wrapper.last_elapsed_ms = (time.perf_counter() - start) * 1000.0

    wrapper.last_elapsed_ms = 0.0  # type: ignore[attr-defined]
    return wrapper


__all__ = [
    "HAS_LOGURU",
    "HAS_TENACITY",
    "configure_logging",
    "logger",
    "run_with_retry",
    "timed",
]
