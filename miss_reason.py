"""Lightweight miss_reason backcheck (user 2026-12-20).

Set difference only: wallet BUY fill token vs shadow pool token set,
rejected-sample slugs, and WS signal slugs. No Gamma re-query per
fill -- classification must stay cheap enough to run on every fill.

Reasons:
  in_pool_signal_seen   covered, WS saw it (recall hit)
  in_pool_no_signal     in pool AT FILL TIME but no WS signal
                        (queue/instant/baseline/log-sampling)
  not_in_pool_at_fill_added_later
                        token in CURRENT pool but first_seen_ts is
                        after trade_ts (e.g. Bengals 13:03 fill,
                        pool expanded 13:54): coverage-incomplete,
                        excluded from recall denominator, NOT a
                        queue/baseline/instant-fill miss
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
             signal_slugs=None, pool_first_seen=None,
             signal_index=None):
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
        first_seen = (pool_first_seen or {}).get(token)
        trade_ts = fill.get("trade_ts")
        if first_seen and trade_ts and first_seen > trade_ts:
            return "not_in_pool_at_fill_added_later"
        if signal_index is not None:
            # Signal must precede the fill (his bid rests before it
            # fills); a slug signal only AFTER trade_ts is not a
            # recall hit. Earliest signal ts per token/slug.
            seen_ts = signal_index.get(token)
            if seen_ts is None:
                seen_ts = signal_index.get(fill.get("slug"))
            if seen_ts is not None and (
                    not trade_ts or seen_ts <= trade_ts + 300):
                return "in_pool_signal_seen"
            return "in_pool_no_signal"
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


def load_pool_first_seen(path=POOL_PATH):
    try:
        toks = json.load(open(path))["tokens"]
        return {t: m.get("first_seen_ts") for t, m in toks.items()}
    except Exception:
        return {}


def load_signal_index(path=SIGNALS_PATH, tail_bytes=8_000_000):
    """Earliest signal ts per token and per slug (tail read)."""
    idx = {}
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - tail_bytes))
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                ts = rec.get("ts")
                if not ts:
                    continue
                for key in (rec.get("token"), rec.get("slug")):
                    if key and (key not in idx or ts < idx[key]):
                        idx[key] = ts
    except OSError:
        pass
    return idx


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
        self._first_seen = {}
        self._rejected, self._rej_mtime = {}, None
        self._signals, self._sig_at = set(), 0.0
        self._signal_index = {}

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
                if attr == "_pool":
                    self._first_seen = load_pool_first_seen()
        if time.time() - self._sig_at > 60:
            self._signals = load_signal_slugs()
            self._signal_index = load_signal_index()
            self._sig_at = time.time()

    def check(self, fill, log=True):
        self._refresh()
        reason = classify(fill, self._pool, self._rejected,
                          self._signals,
                          pool_first_seen=self._first_seen,
                          signal_index=self._signal_index)
        rec = {"event": "miss_reason", "miss_reason": reason,
               "wallet": fill.get("wallet"), "slug": fill.get("slug"),
               "title": fill.get("title"), "outcome": fill.get("outcome"),
               "price": fill.get("price"), "size": fill.get("size"),
               "token": fill.get("token"),
               "trade_ts": fill.get("trade_ts"), "ts": time.time(),
               "pool_first_seen_ts": self._first_seen.get(
                   str(fill.get("token") or "")),
               "coverage_complete": reason not in (
                   "not_in_pool_at_fill_added_later",
                   "price_band_outside"),
               "denominator_excluded": reason in (
                   "not_in_pool_at_fill_added_later",
                   "price_band_outside")}
        if log:
            try:
                with open(OUT_PATH, "a") as f:
                    f.write(json.dumps(rec) + "\n")
            except OSError:
                pass
        return rec
