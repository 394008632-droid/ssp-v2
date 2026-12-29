"""Cross-process order-placement lock (Codex audit 2026-12-29 M1).

Cross-line same-token dedupe was check-then-place with no atomicity:
two processes (model line + copy-trader, or two model lines) could
both pass the holder check before either wrote its ledger row and
stack exposure on one token. This flock serializes the whole
check -> place -> ledger-append critical section across processes.

A SQLite token-reservation table would also work and additionally
survive crashes mid-placement, but it needs every line migrated,
stale-reservation expiry/reconciliation against venue positions, and
settlement-time release; that is scheduled as a follow-up design, not
rushed in. The flock closes the race window for live processes; the
copy-trader pending journal (H3) covers its crash window.
"""
from __future__ import annotations

import fcntl
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

LOCK_NAME = ".cross_line_order.lock"


def lock_path_for(out_dir: Path) -> Path:
    """Repo-root lock file: walk up to the dir holding copytrade_dolphin."""
    here = Path(out_dir).resolve()
    for cand in [here, *here.parents[:3]]:
        if (cand / "copytrade_dolphin").is_dir() or (cand / "copy_trader.py").is_file():
            return cand / LOCK_NAME
    return here.parent / LOCK_NAME


@contextmanager
def cross_line_order_lock(root: Path, timeout_s: float = 60.0) -> Iterator[None]:
    """Exclusive flock; raises TimeoutError (fail closed) if not acquired."""
    path = Path(root) / LOCK_NAME if Path(root).is_dir() and (
        (Path(root) / "copy_trader.py").is_file()
        or (Path(root) / "copytrade_dolphin").is_dir()) else lock_path_for(Path(root))
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+")
    deadline = time.time() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise TimeoutError(f"cross-line order lock busy: {path}")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        fh.close()
