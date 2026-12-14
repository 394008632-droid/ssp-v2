"""Signal writer: atomicity, single-line JSON, fixed field order, archive copy."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from soccer_signal_pipeline.models import SIGNAL_FIELDS, SignalJSON
from soccer_signal_pipeline.signal_writer import (
    ARCHIVE_DIRNAME,
    LATEST_NAME,
    archive_filename,
    atomic_write_text,
    read_signal,
    safe_name,
    write_signal,
)

from .conftest import make_signal

EXPECTED_ORDER = [
    "match",
    "market",
    "side",
    "model_prob",
    "polymarket_mid",
    "edge",
    "kelly_fraction",
    "confidence",
    "reason",
]


def test_field_order_is_fixed(tmp_path: Path) -> None:
    """latest.json keys follow the SignalJSON definition order, exactly nine of them."""
    latest = write_signal(make_signal(), tmp_path)
    payload = json.loads(latest.read_text(encoding="utf-8"))
    assert list(payload) == EXPECTED_ORDER
    assert len(payload) == 9
    assert list(SIGNAL_FIELDS) == EXPECTED_ORDER


def test_latest_is_single_line_utf8(tmp_path: Path) -> None:
    """The file is one JSON line, UTF-8 encoded, with non-ASCII preserved."""
    latest = write_signal(make_signal(reason="主队优势：xG 1.62 vs 0.98"), tmp_path)
    raw_bytes = latest.read_bytes()
    raw = raw_bytes.decode("utf-8")
    assert raw.endswith("\n")
    assert raw.count("\n") == 1
    assert "主队优势" in raw
    json.loads(raw)


def test_no_temp_file_remains(tmp_path: Path) -> None:
    """The atomic swap leaves no ``.tmp`` siblings behind."""
    write_signal(make_signal(), tmp_path)
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_replace_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``os.replace`` is used, so a reader never sees a partial file."""
    calls: list[tuple[str, str]] = []
    real_replace = os.replace

    def spy(src: object, dst: object) -> None:
        calls.append((str(src), str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    latest = write_signal(make_signal(), tmp_path)
    assert calls, "os.replace was not used"
    src, dst = calls[0]
    assert src.endswith(".tmp")
    assert Path(dst) == latest


def test_failed_write_leaves_previous_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure mid-write keeps the previous latest.json intact and cleans the temp file."""
    first = write_signal(make_signal(edge=0.01), tmp_path)
    before = first.read_text(encoding="utf-8")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("soccer_signal_pipeline.signal_writer.os.replace", boom)
    with pytest.raises(OSError):
        write_signal(make_signal(edge=0.99), tmp_path)
    after = first.read_text(encoding="utf-8")
    assert after == before
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_archive_copy_is_written(tmp_path: Path) -> None:
    """Every signal is archived under signals/archive/{timestamp}_{slug}.json."""
    signal = make_signal(match="USA vs Mexico")
    write_signal(signal, tmp_path)
    archive = tmp_path / ARCHIVE_DIRNAME
    files = sorted(archive.glob("*.json"))
    assert len(files) == 1
    name = files[0].name
    assert name.endswith("_USA-vs-Mexico.json")
    assert read_archive(files[0]) == signal


def test_archive_can_be_disabled(tmp_path: Path) -> None:
    """``keep_archive=False`` writes only latest.json."""
    write_signal(make_signal(), tmp_path, keep_archive=False)
    assert (tmp_path / LATEST_NAME).is_file()
    assert not (tmp_path / ARCHIVE_DIRNAME).exists()


def test_read_signal_roundtrip(tmp_path: Path) -> None:
    """A written signal parses back into an equal model."""
    signal = make_signal(side="none", edge=-0.02, kelly_fraction=0.0, confidence="low")
    write_signal(signal, tmp_path)
    assert read_signal(tmp_path) == signal


def test_creates_missing_directory(tmp_path: Path) -> None:
    """A nested output directory is created on demand."""
    target = tmp_path / "nested" / "signals"
    latest = write_signal(make_signal(), target)
    assert latest.parent == target
    assert latest.is_file()


def test_helpers() -> None:
    """``safe_name`` and ``archive_filename`` sanitise and stamp correctly."""
    assert safe_name("USA vs Mexico/2026!") == "USA-vs-Mexico-2026"
    assert safe_name("  ") == "match"
    moment = datetime(2026, 10, 31, 11, 9, 42, tzinfo=UTC)
    assert archive_filename(make_signal(match="A B"), moment) == "20261031T110942Z_A-B.json"


def test_atomic_write_text_is_plain(tmp_path: Path) -> None:
    """The low-level writer stores text verbatim."""
    target = tmp_path / "x.json"
    atomic_write_text(target, '{"a":1}')
    assert target.read_text(encoding="utf-8") == '{"a":1}'


def read_archive(path: Path) -> SignalJSON:
    """Parse an archive file back into a signal model."""
    return SignalJSON.loads(path.read_text(encoding="utf-8"))
