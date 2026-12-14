"""Atomic writer for ``signals/latest.json`` plus a timestamped archive copy.

The consumer polls ``latest.json`` and must never see a half-written file, so every
write goes to a sibling ``.tmp`` file first and is then swapped in with
``os.replace`` (atomic on the same filesystem, works on Windows too).

The payload is a single line of UTF-8 JSON whose key order is exactly the
``SignalJSON`` field order.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import SignalDiagnostics, SignalJSON

LATEST_NAME = "latest.json"
DIAGNOSTICS_NAME = "latest_diagnostics.json"
TMP_SUFFIX = ".tmp"
ARCHIVE_DIRNAME = "archive"
DEFAULT_TZ = "UTC"
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _now(tz_name: str = DEFAULT_TZ) -> datetime:
    """Current time in the configured zone, falling back to UTC."""
    try:
        return datetime.now(tz=ZoneInfo(tz_name))
    except (ZoneInfoNotFoundError, ValueError):
        return datetime.now(tz=timezone.utc)


def utc_stamp(moment: datetime) -> str:
    """Format a moment as a filesystem-safe ``YYYYMMDDTHHMMSSZ`` UTC stamp."""
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def safe_name(text: str) -> str:
    """Reduce arbitrary text to ``[A-Za-z0-9._-]`` for filenames."""
    cleaned = _SAFE_RE.sub("-", text.strip()).strip("-._")
    return cleaned or "match"


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically (sibling temp file + ``os.replace``).

    The temp file lives in the same directory as ``path`` so the final
    ``os.replace`` is atomic on the same filesystem. Its name is derived from the
    target (``.{name}.{pid}.tmp``) so cleanup is trivial and no global temp dir
    is involved.

    Args:
        path: Final destination.
        text: Payload, written exactly as given (no newline is appended here).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}{TMP_SUFFIX}")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def signal_line(signal: SignalJSON) -> str:
    """Serialise a signal to one line of compact UTF-8 JSON."""
    return signal.dumps()


def archive_filename(signal: SignalJSON, moment: datetime, tz_name: str = DEFAULT_TZ) -> str:
    """Build the archive filename ``{timestamp}_{match_slug}.json``."""
    return f"{utc_stamp(moment)}_{safe_name(signal.match)}.json"


def write_signal(
    signal: SignalJSON,
    out_dir: Path,
    *,
    tz_name: str = DEFAULT_TZ,
    keep_archive: bool = True,
) -> Path:
    """Write ``latest.json`` atomically and archive a timestamped copy.

    Args:
        signal: The signal to persist.
        out_dir: Signal directory (created when missing).
        tz_name: IANA zone used for the archive timestamp.
        keep_archive: Set ``False`` in tests that only care about ``latest.json``.

    Returns:
        Path to ``latest.json``.

    Raises:
        OSError: The directory or file cannot be written.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    latest = out_dir / LATEST_NAME
    atomic_write_text(latest, signal_line(signal) + "\n")
    if keep_archive:
        moment = _now(tz_name)
        archive_dir = out_dir / ARCHIVE_DIRNAME
        target = archive_dir / archive_filename(signal, moment, tz_name)
        atomic_write_text(target, signal_line(signal) + "\n")
    return latest


def write_diagnostics(diagnostics: SignalDiagnostics, out_dir: Path) -> Path:
    """Write the rich side-car to ``signals/latest_diagnostics.json`` (atomically).

    A separate file, never merged into ``latest.json``: the order engine's
    contract is fixed at nine fields, while this one carries model names,
    timings and key reasons for humans and for debugging.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / DIAGNOSTICS_NAME
    atomic_write_text(target, diagnostics.dumps() + "\n")
    return target


def read_signal(out_dir: Path) -> SignalJSON:
    """Read back ``latest.json`` and validate it against the contract."""
    raw = (Path(out_dir) / LATEST_NAME).read_text(encoding="utf-8")
    return SignalJSON.loads(raw)


def read_diagnostics(out_dir: Path) -> SignalDiagnostics:
    """Read back ``latest_diagnostics.json``."""
    raw = (Path(out_dir) / DIAGNOSTICS_NAME).read_text(encoding="utf-8")
    return SignalDiagnostics.model_validate_json(raw)


__all__ = [
    "ARCHIVE_DIRNAME",
    "DIAGNOSTICS_NAME",
    "LATEST_NAME",
    "archive_filename",
    "atomic_write_text",
    "read_diagnostics",
    "read_signal",
    "safe_name",
    "signal_line",
    "utc_stamp",
    "write_diagnostics",
    "write_signal",
]
