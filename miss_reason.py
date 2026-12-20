"""Lightweight miss_reason backcheck (user 2026-12-20).

Set difference only: wallet BUY fill token vs shadow pool token set,
rejected-sample slugs, and WS signal slugs. No Gamma re-query per
fill -- classification must stay cheap enough to run on every fill.

Reasons:
  in_pool_signal_seen   covered, WS saw it (recall hit)
  in_pool_no_signal     in pool but no WS signal (queue/instant/baseline)
  not_in_pool_side_not_ok / not_in_pool_type_not_enumerated
                        rejected at scan, reason from rejected_sample
  not_in_pool_unknown   window/scan-lag/closed/new type: needs review
  price_band_outside    buy price outside 0.02 target / probe bands,
                        not part of 0.02 recall denominator
"""
import json
import os
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
POOL_PATH = os.path.join(ROOT, "lottery", "ws_tokens.json")
REJECTED_PATH = os.path.join(ROOT, "lottery", "rejected_sample.jsonl")
SIGNALS_PATH = os.path.join(ROOT, "lottery", "ws_signals.jsonl")
OUT_PATH = os.path.join(ROOT, "lottery", "miss_reason.jsonl")


def classify(fill, pool_tokens, rejected_by_slug=None,
             signal_slugs=None):
    try:
        price = float(fill.get("price"))
    except (TypeError, ValueError):
        price = None
    in_target_band = price is not None and price <= 0.021
    in_probe_band = price is not None and 0.94 <= price <= 0.97
    if not (in_target_band or in_probe_band):
        return "price_band_outside"
    token = str(fill.get("token") or "")
    if token in pool_tokens:
        if signal_slugs and fill.get("slug") in signal_slugs:
            return "in_pool_signal_seen"
        return "in_pool_no_signal"
    reason = (rejected_by_slug or {}).get(fill.get("slug"))
    if reason in ("side_not_ok", "type_not_enumerated"):
        return f"not_in_pool_{reason}"
    return "not_in_pool_unknown"


def load_pool_tokens(path=POOL_PATH):
    try:
        return set(json.load(open(path))["tokens"])
    except Exception:
        return set()


def load_rejected(path=REJECTED_PATH):
    out = {}
    try:
        for line in open(path):
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("slug"):
                out[rec["slug"]] = rec.get("rejected_reason")
    except OSError:
        pass
    return out


def load_signal_slugs(path=SIGNALS_PATH, tail_bytes=2_000_000):
    slugs = set()
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - tail_bytes))
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("slug"):
                    slugs.add(rec["slug"])
    except OSError:
        pass
    return slugs


class MissReasonChecker:
    """Caches pool/rejected sets by mtime; signal slugs refreshed
    at most every 60s (tail read only)."""

    def __init__(self):
        self._pool, self._pool_mtime = set(), None
        self._rejected, self._rej_mtime = {}, None
        self._signals, self._sig_at = set(), 0.0

    def _refresh(self):
        for path, attr, loader in (
                (POOL_PATH, "_pool", load_pool_tokens),
                (REJECTED_PATH, "_rej", load_rejected)):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if getattr(self, attr + "_mtime") != mtime:
                setattr(self, attr, loader(path))
                setattr(self, attr + "_mtime", mtime)
        if time.time() - self._sig_at > 60:
            self._signals = load_signal_slugs()
            self._sig_at = time.time()

    def check(self, fill, log=True):
        self._refresh()
        reason = classify(fill, self._pool, self._rejected,
                          self._signals)
        rec = {"event": "miss_reason", "miss_reason": reason,
               "wallet": fill.get("wallet"), "slug": fill.get("slug"),
               "title": fill.get("title"), "outcome": fill.get("outcome"),
               "price": fill.get("price"), "size": fill.get("size"),
               "token": fill.get("token"),
               "trade_ts": fill.get("trade_ts"), "ts": time.time()}
        if log:
            try:
                with open(OUT_PATH, "a") as f:
                    f.write(json.dumps(rec) + "\n")
            except OSError:
                pass
        return rec
