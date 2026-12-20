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

Recall pools (2026-12-20, 0xf2f66c specific Exact Score No @0.95):
  recall_pool="target_002"  buy <=0.021: the 0.02 recall denominator.
  recall_pool="probe"       buy 0.94-0.97 (exact-score maker band):
                            denominator_excluded=True means excluded
                            from the *0.02* denominator only
                            (denominator_scope="002_recall"); probe
                            fills form their own denominator via
                            recall_pool, never pooled with 0.02.
  recall_pool="outside"     any other price.
  coverage_complete is False for every not_in_pool_* reason (the
  pool did not cover the fill), True only for in_pool_*.
  signal_type for probe fills is probe_* (BUY 0.94-0.97 increments),
  never the 0.02-only no_signal.

Signal type split (user 2026-12-20, 1288 sample): a disappearance
delta at fill time is NOT an advance signal. signal_type is
  incremental_fill       positive 0.02 BUY increment seen before
                         trade_ts; lead_time_s = trade_ts - that ts
  baseline_existing_fill no positive increment before trade_ts, but
                         the 0.02 level vanished by ~fill size around
                         trade_ts: his bid rested since before our
                         baseline seed; lead_time_s=null, not a miss
  no_signal              neither observed
"""
import json
import os
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
POOL_PATH = os.path.join(ROOT, "lottery", "ws_tokens.json")
REJECTED_PATH = os.path.join(ROOT, "lottery", "rejected_sample.jsonl")
SIGNALS_PATH = os.path.join(ROOT, "lottery", "ws_signals.jsonl")
OUT_PATH = os.path.join(ROOT, "lottery", "miss_reason.jsonl")


def price_band_of(fill):
    """(price_band, recall_pool) for a BUY fill."""
    try:
        price = float(fill.get("price"))
    except (TypeError, ValueError):
        return "unknown", "outside"
    if price <= 0.021:
        return "target_002", "target_002"
    if 0.94 <= price <= 0.97:
        return "probe_094_097", "probe"
    return "outside", "outside"


def denominator_excluded_of(fill, reason):
    """Excluded from the 0.02 recall denominator: probe-band and
    outside-band fills always; target fills only when the token
    entered the pool after the fill (coverage-incomplete, not a
    queue miss). not_in_pool target fills stay IN the denominator
    -- they are exactly the coverage misses recall must count."""
    _, recall_pool = price_band_of(fill)
    if recall_pool != "target_002":
        return True
    return reason == "not_in_pool_at_fill_added_later"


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


def load_pool_meta(path=POOL_PATH):
    try:
        return json.load(open(path))["tokens"]
    except Exception:
        return {}


def load_signal_index(path=SIGNALS_PATH, tail_bytes=8_000_000):
    """Earliest signal ts per token and per slug (tail read)."""
    idx = {}
    for rec in load_signal_records(path, tail_bytes):
        ts = rec.get("ts")
        if not ts:
            continue
        for key in (rec.get("token"), rec.get("slug")):
            if key and (key not in idx or ts < idx[key]):
                idx[key] = ts
    return idx


def load_signal_records(path=SIGNALS_PATH, tail_bytes=8_000_000):
    recs = []
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - tail_bytes))
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("event") == "level_delta":
                    recs.append(rec)
    except OSError:
        pass
    return recs


def classify_signal_type(fill, records):
    """(signal_type, lead_time_s, evidence) for a BUY fill.

    Target band (<=0.021): positive 0.02 BUY increment before
    trade_ts = incremental_fill; only a disappearance of ~fill size
    around trade_ts = baseline_existing_fill; else no_signal.

    Probe band (0.94-0.97, exact-score maker): same logic on BUY
    0.94-0.97 increments, labelled probe_incremental_fill /
    probe_baseline_existing_fill / probe_no_signal. The old
    0.02-only classifier labelled every 0.95 fill no_signal even
    when its resting bid increment was in ws_signals.
    Outside both bands: not_applicable."""
    band, _ = price_band_of(fill)
    if band == "outside" or band == "unknown":
        return "not_applicable", None, {"price_band": band}
    probe = band == "probe_094_097"
    prefix = "probe_" if probe else ""
    token, slug = str(fill.get("token") or ""), fill.get("slug")
    trade_ts = fill.get("trade_ts")
    try:
        fill_size = float(fill.get("size") or 0)
    except (TypeError, ValueError):
        fill_size = 0
    rel = [r for r in records or []
           if (str(r.get("token") or "") == token and token)
           or (slug and r.get("slug") == slug)]
    if probe:
        rel = [r for r in rel if r.get("side") == "BUY"
               and 0.94 <= float(r.get("price") or 0) <= 0.97]
    else:
        rel = [r for r in rel if r.get("side") == "BUY"
               and abs(float(r.get("price") or 0) - 0.02) < 1e-9]
    pos = [r for r in rel if float(r.get("delta_size") or 0) > 0
           and trade_ts and r.get("ts") and r["ts"] <= trade_ts + 5]
    if pos:
        first = min(r["ts"] for r in pos)
        return (f"{prefix}incremental_fill",
                round(trade_ts - first, 1) if trade_ts else None,
                {"first_positive_ts": first,
                 "positive_increments": len(pos),
                 "price_band": band})
    gone = [r for r in rel
            if float(r.get("delta_size") or 0) < 0
            and trade_ts and r.get("ts")
            and trade_ts - 300 <= r["ts"] <= trade_ts + 300
            and (fill_size <= 0 or abs(float(r["delta_size"]))
                 >= 0.5 * fill_size)]
    if gone:
        r = min(gone, key=lambda x: abs(x["ts"] - trade_ts))
        return (f"{prefix}baseline_existing_fill", None,
                {"disappearance_ts": r["ts"],
                 "disappearance_delta": r.get("delta_size"),
                 "prev_size": r.get("prev_size"),
                 "via_complement": r.get("via_complement"),
                 "price_band": band})
    return f"{prefix}no_signal", None, {"price_band": band}


def bucket_of_fill(fill):
    title = (fill.get("title") or "").lower()
    slug = fill.get("slug") or ""
    if "exact margin" in title or "exact-margin" in slug:
        return "exact_margin_tie" if "tie" in title else "exact_margin_002"
    if "exact score" in title or "-exact-score-" in slug:
        # Specific scoreline (Everton 1-5) vs Any Other: separate
        # buckets, matching ws_monitor.bucket_of / template names.
        if "any other" in title or "any-other" in slug:
            return "exact_score_any_other"
        return "exact_score_specific"
    if "passing touchdowns" in title or "total touchdowns" in title:
        return "ou_touchdown_under"
    return None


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
        self._pool_meta = {}
        self._first_seen = {}
        self._rejected, self._rej_mtime = {}, None
        self._signals, self._sig_at = set(), 0.0
        self._signal_index = {}
        self._signal_records = []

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
                    self._pool_meta = load_pool_meta()
        if time.time() - self._sig_at > 60:
            self._signals = load_signal_slugs()
            self._signal_index = load_signal_index()
            self._signal_records = load_signal_records()
            self._sig_at = time.time()

    def check(self, fill, log=True):
        self._refresh()
        reason = classify(fill, self._pool, self._rejected,
                          self._signals,
                          pool_first_seen=self._first_seen,
                          signal_index=self._signal_index)
        sig_type, lead_s, evidence = classify_signal_type(
            fill, self._signal_records)
        if reason == "in_pool_signal_seen" and \
                sig_type in ("baseline_existing_fill",
                             "probe_baseline_existing_fill"):
            # Disappearance-only was counted a recall hit; it is
            # baseline stock eaten, coverage complete, no lead time.
            reason = "in_pool_baseline_existing_fill"
        band, recall_pool = price_band_of(fill)
        if reason == "in_pool_signal_seen" and \
                sig_type in ("no_signal", "probe_no_signal"):
            # Signal index is band-agnostic (any slug/token signal);
            # a 0.02/exit signal must not make a 0.95 probe fill a
            # recall hit when no probe-band increment was seen.
            reason = "in_pool_no_signal"
        meta = self._pool_meta.get(str(fill.get("token") or "")) or {}
        excluded = denominator_excluded_of(fill, reason)
        rec = {"event": "miss_reason", "miss_reason": reason,
               "signal_type": sig_type, "lead_time_s": lead_s,
               "signal_evidence": evidence,
               "bucket": bucket_of_fill(fill),
               "price_band": band, "recall_pool": recall_pool,
               "pool": meta.get("pool"),
               "template": meta.get("template"),
               "wallet": fill.get("wallet"), "slug": fill.get("slug"),
               "title": fill.get("title"), "outcome": fill.get("outcome"),
               "price": fill.get("price"), "size": fill.get("size"),
               "token": fill.get("token"),
               "trade_ts": fill.get("trade_ts"), "ts": time.time(),
               "pool_first_seen_ts": self._first_seen.get(
                   str(fill.get("token") or "")),
               # Complete only if the pool covered the token at fill
               # time; every not_in_pool_* (probe included) is a
               # coverage gap, not coverage_complete=True as before.
               "coverage_complete": reason.startswith("in_pool_"),
               # Scope is the 0.02 recall denominator; probe fills
               # are excluded here and counted via recall_pool.
               "denominator_excluded": excluded,
               "denominator_scope": "002_recall",
               "in_002_recall_denominator": not excluded}
        if log:
            try:
                with open(OUT_PATH, "a") as f:
                    f.write(json.dumps(rec) + "\n")
            except OSError:
                pass
        return rec
