"""Real-money order handling for recorded signals.

Log-only by default (``live.mode: log_only``): for every recorded prediction
the trader writes the exact order it WOULD place to ``signals/live_orders.jsonl``
and places nothing. This is the verification phase Ryan approved on 2026-12-04:
run a few days in log-only, compare the intents against the simulation's fills,
and only then consider flipping to live.

Live mode (``live.mode: live``), built 2026-12-06, migrated to
py-clob-client-v2 (1.2.2) on 2026-12-07 (Ryan approved; v1 archived, CLOB V2):
places a real GTC limit BUY order through the v2 client for every NEW signal,
after the safety rails below. It never touches the raw wallet key: the order
is EIP-712-signed with ``SSP_SIGNING_KEY`` read from the environment / ``.env``
at runtime, plus the revocable ``CLOB_API_KEY`` / ``CLOB_API_SECRET`` /
``CLOB_API_PASSPHRASE`` derived on 2026-12-06. API credentials alone are NOT
enough to place an order - the library needs the signing key (``create_order``
requires Level-1 auth and the OrderBuilder signs with the signer), so a live
run without ``SSP_SIGNING_KEY`` refuses loudly instead of placing anything.

Signer vs funder (verified 2026-12-06): the private key belongs to the SIGNER
wallet 0x5769E28f6ca8157Ce1DF036E69A0D83722968C23, whose CLOB balance is 0. The
funds live in the FUNDER wallet 0x8d6c30d1FFbe79baAEc8B65c79164B822965C143
($19.04 cash / $21.51 portfolio on Ryan's screenshot) - Polymarket's deposit
wallet: the signer signs, the funder funds. The live client is therefore
built with ``key=SSP_SIGNING_KEY`` AND ``funder=<FUNDER address>``; the funder
is REQUIRED in live mode (``LiveCfg`` refuses a live config without one, and
the trader refuses to build a client without one). Order signing uses
signature_type 3 (POLY_1271): in v2 the deposit wallet's orders are signed
via ERC-7739 nested TypedDataSign, so the EOA signs on the wallet's behalf
and the order's signer/maker is the funder. The balance read uses the same
type 3 (the v2 client reads the client's signature_type for it).

Funding rail - a LOCAL cash ledger, not ``get_balance_allowance()`` (that
returns the signer's balance, 0, not the funder's):

    cash_available = starting_cash_usdc
                   + sum(realised P&L of settled live orders)
                   - sum(sizes of placed-but-unsettled live orders)

``starting_cash_usdc`` is the funder wallet's cash at the last verified check
($19.04 on 2026-12-06); the main agent updates it when the wallet is topped
up - the code never guesses a top-up. A new order is blocked when
``cash_available`` is below one order's amount (10 x the entry price, about
$3.50-$6.50 across the band). At $19.04 the cash ledger is the binding
constraint (~4 bets of 10 shares at 0.39), ahead of the $50 open-exposure cap. Every intent
row records its pre-append ``cash_available_usdc`` and every settlement writes
``realized_pnl_usdc``, so the daily stats can reconcile the ledger from the
file alone (plus the config value).

Safety rails (checked BEFORE placing, all from ``live_orders.jsonl`` +
``predictions.jsonl``):

(a) daily realised live P&L, CST calendar date, must stay above
    ``-max_daily_loss_usdc`` (default -$20): once today's realised loss
    reaches the cap, no new order is placed;
(b) open exposure = placed-but-unsettled live orders + this order's amount
    must stay at or below ``max_open_exposure_usdc`` (default $50);
(c) shares (fixed 10.0 per order) must be >= 5 and order value (10 x the
    limit price) >= $1;
(d) the market's actual ``min_order_size`` from the CLOB book when available,
    else 5 shares;
(e) funding: the local cash ledger (starting cash + settled realised P&L -
    open reservations) must cover this order's amount - see the module docstring.

A blocked order is recorded as an intent with ``mode: live`` and a note naming
the rail that blocked it; no order is placed. A placement failure is recorded
the same way (never raised: the loop must keep running). Idempotency: a slug
with an already-placed order is never ordered twice, and a slug that already
has a ``log_only`` intent (#99-#104 and any earlier log-only row) is never
ordered live - live applies to NEW signals only.

Reconciliation: :meth:`LiveTrader.reconcile` refreshes each placed order via
``client.get_order`` and, once its prediction settles, writes the realised
live P&L from the actual fill when known (``filled_basis: "actual"``), falling
back to an assumed full fill (``filled_basis: "assumed_full"``) only when the
fill status is unknown. The loop calls it after every cycle's settle step;
the daily stats can call it too.

Credential values are NEVER printed, logged, or written anywhere: only the
names of missing variables are ever mentioned.
"""

from __future__ import annotations

import json
import math
import os
import socket
import subprocess
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from ._compat import logger
from .config import LiveCfg
from .models import MarketSnapshot, _Strict
from .order_lock import cross_line_order_lock
from .results import PREDICTIONS_NAME, Prediction, load_predictions

LIVE_ORDERS_NAME = "live_orders.jsonl"

CLOB_HOST = "https://clob.polymarket.com"
POLYGON_CHAIN_ID = 137
# Environment variables the live client needs. The loop's load_settings()
# already loads .env into os.environ at startup; the trader re-reads .env
# itself as a fallback so it also works when constructed directly.
SIGNING_KEY_ENV = "SSP_SIGNING_KEY"
API_KEY_ENV = "CLOB_API_KEY"
API_SECRET_ENV = "CLOB_API_SECRET"
API_PASSPHRASE_ENV = "CLOB_API_PASSPHRASE"
# Beijing time has no daylight saving; a fixed UTC+8 offset needs no tz data.
CST = timezone(timedelta(hours=8))

# Polymarket CLOB order minimums (verified 2026-12-04 against Polymarket docs):
# limit orders need >= 5 shares (per-market `min_order_size`, usually 5, but
# it is returned per market and can vary) and order value >= $1. Orders are a
# fixed 10 shares (Ryan decided 2026-12-06; it was a fixed $5 stake, and a 2U
# stake at 0.42 was only 4.76 shares and would be rejected).
MIN_SHARES = 5.0
MIN_ORDER_VALUE_USDC = 1.0
# Maker tick (2026-12-10, Ryan: "挂 maker"): a maker limit sits 1 tick
# (1 cent) below the best ask so it rests on the book and pays 0 fee
# instead of crossing the ask as a taker (0.05 fee, ~$0.12/order).
MAKER_TICK = 0.01


class LiveTradingNotImplemented(NotImplementedError):
    """Kept for backwards compatibility; live mode is implemented since 2026-12-06.

    Older code raised this when ``mode`` was ``live``. The trader now places
    real orders in live mode and refuses (by recording a failed intent) only
    when the signing key or API credentials are missing.
    """


class LiveCredentialsMissing(Exception):
    """The live client cannot be built: a required credential is absent.

    ``reason`` is one of ``missing_signing_key``, ``missing_api_creds``,
    ``missing_funder``, ``socks_proxy_failed`` or ``client_build_failed``.
    The message names variables, never values.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class LiveOrderIntent(_Strict):
    """One recorded order attempt: log-only hypothetical, live placed, or blocked.

    New fields (2026-12-06) are all optional so rows written before the live
    build (#99-#104, log-only) still parse: they simply have no order.
    """

    slug: str
    match: str
    side: str
    token_id: str | None = None
    # V2 market (Gamma version "v2"): the order routes via position_id /
    # Exchange V3 instead of token_id / Exchange V2 (2026-12-08 Celtics
    # fix). False for V1 (CTF) markets and for rows written before the fix.
    is_position: bool = False
    limit_price: float
    size_usdc: float
    shares: float
    model_prob: float
    edge: float
    confidence: str
    made_at: str
    kickoff: str | None = None
    ask_at_signal: float | None = None
    ask_size_at_signal: float | None = None
    would_fill_fully: bool = False
    below_min_shares: bool = False
    below_min_value: bool = False
    mode: str = "log_only"
    open_exposure_usdc: float | None = None
    note: str = ""
    # Live-only fields. ``order_id`` set means a real order was placed.
    order_id: str | None = None
    order_status: str | None = None
    placed_at: str | None = None
    filled_shares: float | None = None
    # "actual" (from get_order) or "assumed_full" (fill status unknown).
    filled_basis: str | None = None
    realized_pnl_usdc: float | None = None
    # Which safety rail blocked the order, if any (see module docstring).
    blocked_reason: str | None = None
    # Maker-to-market conversion (2026-12-10): the cancelled resting
    # order's id, set when this row was converted to a market buy. A row
    # with this set is never converted again.
    converted_from_order_id: str | None = None
    # Local cash ledger snapshot (live mode only): cash available BEFORE this
    # order, from starting_cash_usdc + settled realised P&L - open reservations.
    cash_available_usdc: float | None = None


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _ensure_socks_tunnel(socks_proxy: str, script: Path | None = None) -> None:
    """Make sure the SOCKS tunnel behind ``socks_proxy`` is up.

    The trader runs inside the loop, a main-agent-started process, so a
    tunnel it starts survives; a cron/worker-started one is reaped within
    minutes. Checks the SOCKS port with a short TCP connect; if it is down,
    runs ``run_socks_tunnel.sh`` once (40s budget) and re-checks. Raises
    :class:`LiveCredentialsMissing` ("socks_tunnel_down") when the tunnel
    cannot be brought up: the caller records a failed intent and no order is
    placed. Never blocks the sim for long: ~2s when healthy.
    """
    proxy = (socks_proxy or "").strip()
    if not proxy:
        return
    parsed = urlparse(proxy)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 1080

    def _port_open() -> bool:
        try:
            with socket.create_connection((host, port), timeout=2):
                return True
        except OSError:
            return False

    if _port_open():
        return
    script_path = script or (
        Path(__file__).resolve().parent.parent.parent / "run_socks_tunnel.sh"
    )
    if script_path.is_file():
        try:
            proc = subprocess.run(
                ["bash", str(script_path)], timeout=40, capture_output=True
            )
        except (OSError, subprocess.TimeoutExpired):
            proc = None
        if proc is not None and proc.returncode == 0 and _port_open():
            return
    raise LiveCredentialsMissing(
        "socks_tunnel_down",
        "live SOCKS tunnel is down and could not be restarted "
        f"({proxy}); no order placed - check Ryan's PC is on, its proxy "
        "running, and run_socks_tunnel.sh works",
    )


def tiered_shares(edge: float, confidence: str) -> float:
    """Ryan 2026-12-13 sizing table: edge band x confidence -> shares."""
    high = confidence == "high"
    if edge < 0.03:
        return 5.0
    if edge < 0.06:
        return 18.0 if high else 35.0
    if edge < 0.10:
        return 22.0 if high else 40.0
    return 5.0 if high else 12.0

class LiveTrader:
    """Records (log-only) or places (live) orders for signals.

    The trader never touches a private key directly: the live client reads
    ``SSP_SIGNING_KEY`` from the environment / ``.env`` at runtime, and the
    key value is never logged or stored by this module. In log-only mode no
    client is ever built and no credential is needed at all.
    """

    def __init__(
        self,
        cfg: LiveCfg,
        out_dir: Path,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self.out_dir = Path(out_dir)
        self.log = logger.bind(component="live_trading")
        # Tests inject a fake client here; production builds the real one.
        self._client_factory = client_factory
        self._client: Any | None = None

    # -- public API -----------------------------------------------------

    @staticmethod
    def _maker_limit(entry: float, snapshot: MarketSnapshot | None) -> float:
        """Maker limit price: 1 tick below the best ask, never above entry.

        Ryan 2026-12-10 ("挂 maker"): the order rests on the book (maker,
        0 fee) instead of crossing the ask (taker, 0.05 fee). When the book
        is unavailable the best maker guess is entry - 1 tick.
        """
        if snapshot is not None and float(snapshot.best_ask) > 0:
            return round(min(entry, float(snapshot.best_ask) - MAKER_TICK), 2)
        return round(entry - MAKER_TICK, 2)

    def on_signal(
        self,
        prediction: Prediction,
        snapshot: MarketSnapshot | None,
        token_id: str | None,
        is_position: bool = False,
    ) -> LiveOrderIntent | None:
        """Record (log-only) or place (live) the order for this signal.

        ``is_position`` marks a Polymarket V2 market: the order is built
        with ``position_id`` (Exchange V3) instead of ``token_id``
        (Exchange V2). Defaults to False (V1/CTF market).

        Returns the intent, or ``None`` when the trader is disabled or the
        entry price is invalid. Never raises: a live-mode refusal or placement
        failure is recorded as a failed intent instead, so the loop keeps
        running and the daily stats can see exactly what happened.
        """
        if not self.cfg.enabled:
            return None
        entry = float(prediction.entry_price)
        if entry <= 0:
            return None
        # Shares per order: fixed shares_per_order, or tiered by edge x
        # confidence when tiered_sizing is on (Ryan 2026-12-13 live trial,
        # table from the 98-bet report; 5-40 shares).
        if self.cfg.tiered_sizing:
            shares = tiered_shares(prediction.edge, prediction.confidence)
        else:
            shares = float(self.cfg.shares_per_order)
        # Maker mode (Ryan 2026-12-10): the order price is 1 tick below
        # the best ask, never above the signal entry, so it rests as a
        # maker (0 fee) instead of crossing the ask as a taker.
        limit = (
            self._maker_limit(entry, snapshot)
            if self.cfg.maker_mode
            else entry
        )
        # Longshot minimum sizing (user 2026-12-17): below 0.35, trade
        # only the minimum that satisfies Polymarket's >=5 shares and
        # >=$1 order value, whatever the normal sizing table says.
        if limit < 0.35:
            shares = max(MIN_SHARES, float(math.ceil(MIN_ORDER_VALUE_USDC / limit)))
        # Per-order premium cap (user 2026-12-19, soccer $7): tiered
        # sizing gave 40 shares/$14 on Bristol City, ~14% of account cash
        # on one uncalibrated signal. Cap shares so even a maker->market
        # conversion at entry+convert cap stays within the premium cap.
        if self.cfg.max_order_usdc is not None:
            if self.cfg.maker_mode and self.cfg.convert_cap_basis == "signal_ask":
                signal_ask = (
                    float(snapshot.best_ask)
                    if snapshot is not None and float(snapshot.best_ask) > 0
                    else entry
                )
                worst_price = signal_ask + float(self.cfg.convert_price_cap_usdc)
            else:
                worst_price = limit + (
                    float(self.cfg.convert_price_cap_usdc) if self.cfg.maker_mode else 0.0
                )
            shares = min(shares, float(math.floor(self.cfg.max_order_usdc / worst_price)))
        size = shares * limit
        ask_size = float(snapshot.ask_size) if snapshot is not None else None
        below_min_shares = shares < MIN_SHARES
        below_min_value = size < MIN_ORDER_VALUE_USDC
        notes: list[str] = []
        if token_id is None:
            notes.append(
                "token unresolved at signal time; re-resolve before any live flip"
            )
        if self.cfg.maker_mode:
            # A resting maker order does not fill at placement by design;
            # it fills only if the market comes to it before kickoff. If it
            # still hasn't filled 30 min before kickoff, convert_due_makers
            # (called every loop cycle) cancels it and re-buys at the ask.
            would_fill = False
            if snapshot is not None:
                notes.append(
                    f"maker: resting {limit:.2f}, 1c below ask "
                    f"{float(snapshot.best_ask):.2f}; no taker fee if filled"
                )
            else:
                notes.append(
                    f"maker: resting {limit:.2f} (no book snapshot; entry - 1c)"
                )
        else:
            would_fill = ask_size is not None and ask_size >= shares
            if not would_fill:
                notes.append(
                    f"ask size {ask_size} < {shares:.2f} shares: a limit order at "
                    f"{limit} would only partially fill"
                )
        if below_min_shares:
            notes.append(
                f"shares {shares:.2f} < Polymarket minimum {MIN_SHARES:g}: "
                "a limit order would be rejected"
            )
        if below_min_value:
            notes.append(
                f"order value ${size:.2f} < ${MIN_ORDER_VALUE_USDC:.2f} minimum: "
                "a limit order would be rejected"
            )
        # Large-edge guardrail (user 2026-12-21): edge above the cap means
        # suspect inputs, not a bigger opportunity. Skip live placement and
        # record the intent as simulation only (prediction ledger already
        # holds the signal, so it still settles into the sim record).
        edge_over_cap = (
            self.cfg.mode == "live"
            and self.cfg.max_edge_live is not None
            and float(prediction.edge) > float(self.cfg.max_edge_live)
        )
        if edge_over_cap:
            notes.append(
                f"edge {float(prediction.edge):+.3f} > live cap "
                f"{float(self.cfg.max_edge_live):.2f}: skipped live, sim only"
            )
        # Low-price live floor (user 2026-12-24): order price below the
        # floor never trades live; record as simulation only.
        price_below_floor = (
            self.cfg.mode == "live"
            and self.cfg.min_entry_price_live is not None
            and limit < float(self.cfg.min_entry_price_live)
        )
        if price_below_floor:
            notes.append(
                f"limit {limit:.2f} < live floor "
                f"{float(self.cfg.min_entry_price_live):.2f}: skipped live, sim only"
            )
        blocked_reason = (
            "edge_above_live_cap" if edge_over_cap
            else "price_below_live_floor" if price_below_floor
            else self.cfg.log_only_reason if self.cfg.mode == "log_only"
            else None
        )
        if self.cfg.mode == "log_only" and self.cfg.log_only_reason:
            notes.append(f"log_only: {self.cfg.log_only_reason}; no live order placed")
        note = "; ".join(notes)
        if self.cfg.mode == "log_only" or blocked_reason:
            intent = LiveOrderIntent(
                slug=prediction.slug,
                match=prediction.match,
                side=prediction.side,
                token_id=token_id,
                is_position=is_position,
                limit_price=limit,
                size_usdc=size,
                shares=round(shares, 4),
                model_prob=float(prediction.model_prob),
                edge=float(prediction.edge),
                confidence=prediction.confidence,
                made_at=prediction.made_at,
                kickoff=prediction.kickoff,
                ask_at_signal=float(snapshot.best_ask) if snapshot is not None else None,
                ask_size_at_signal=ask_size,
                would_fill_fully=would_fill,
                below_min_shares=below_min_shares,
                below_min_value=below_min_value,
                mode="log_only" if blocked_reason else self.cfg.mode,
                open_exposure_usdc=self._open_exposure(),
                note=note,
                blocked_reason=blocked_reason,
            )
            self._append(intent)
            return intent
        # M1: serialize duplicate/cross-line check + placement +
        # ledger append against other lines and the copy-trader.
        try:
            with cross_line_order_lock(self.out_dir):
                return self._on_signal_live(
                    prediction,
                    snapshot,
                    token_id,
                    is_position=is_position,
                    limit=limit,
                    size=size,
                    shares=shares,
                    would_fill=would_fill,
                    below_min_shares=below_min_shares,
                    below_min_value=below_min_value,
                    note=note,
                )
        except TimeoutError as exc:
            # Fail closed: no order rather than risk a stacked duplicate.
            self.log.error("live order skipped for {}: {}", prediction.slug, exc)
            return None

    def reconcile(self, slugs: list[str] | None = None) -> dict[str, Any]:
        """Refresh placed orders' status/fills; write realised P&L once settled.

        For every row with an ``order_id`` (first placed row per slug wins),
        calls ``client.get_order`` and updates ``order_status`` /
        ``filled_shares`` / ``filled_basis``. When the prediction has settled,
        writes ``realized_pnl_usdc`` from the actual fill when known, or from
        an assumed full fill (``filled_basis: "assumed_full"``) when the fill
        status is unknown. Void predictions get no realised P&L.

        Returns ``{"updated": n, "errors": [...], "realized_today_usdc": x}``.
        Never raises. No-op (no client built) when no placed rows exist, so it
        is safe to call from the loop every cycle and from the daily stats.
        """
        summary: dict[str, Any] = {
            "updated": 0,
            "errors": [],
            "realized_today_usdc": None,
        }
        try:
            rows = self._read_rows()
        except Exception as exc:
            summary["errors"].append(f"cannot read {LIVE_ORDERS_NAME}: {exc}")
            return summary
        seen: set[str] = set()
        todo: list[dict[str, Any]] = []
        for row in rows:
            if not row.get("order_id"):
                continue
            if row.get("slug") in seen:
                continue
            seen.add(row["slug"])
            todo.append(row)
        if slugs is not None:
            wanted = set(slugs)
            todo = [row for row in todo if row.get("slug") in wanted]
        if not todo:
            return summary
        try:
            client = self._get_client()
        except LiveCredentialsMissing as exc:
            summary["errors"].append(str(exc))
            return summary
        try:
            ledger = {
                row.slug: row
                for row in load_predictions(self.out_dir / PREDICTIONS_NAME)
            }
        except Exception as exc:
            summary["errors"].append(f"cannot read {PREDICTIONS_NAME}: {exc}")
            return summary
        changed = False
        for row in todo:
            try:
                resp = client.get_order(row["order_id"])
                if isinstance(resp, dict):
                    status = resp.get("status")
                    matched = resp.get("size_matched", resp.get("sizeMatched"))
                    if status is not None:
                        row["order_status"] = str(status)
                    if matched is not None:
                        # Converted rows: new order matched is only the
                        # remainder; add the pre-conversion fill back.
                        pre = float(row.get("pre_convert_filled") or 0.0)
                        total_filled = pre + float(matched)
                        if total_filled > 0 or str(status or "").lower() in self.DEAD_ORDER_STATUSES:
                            row["filled_shares"] = round(total_filled, 4)
                            row["filled_basis"] = "actual"
                prediction = ledger.get(row.get("slug", ""))
                if (
                    prediction is not None
                    and prediction.resolved
                    and not prediction.void
                ):
                    status_l = str(row.get("order_status") or "").strip().lower()
                    filled = row.get("filled_shares")
                    if filled is None and status_l == "matched":
                        row["filled_shares"] = float(row.get("shares", 0.0))
                        row["filled_basis"] = "assumed_full"
                        filled = row["filled_shares"]
                    # Never write a 0-fill P&L for a matched/unknown order:
                    # get_order returns null/0 for settled V2 orders, which
                    # wrote realized=-0.0 permanently (Kings 2026-12-21).
                    # Leave realized unset until fill is known; recompute
                    # whenever filled_shares changes.
                    if filled is not None and (float(filled) > 0 or status_l in self.DEAD_ORDER_STATUSES):
                        row["realized_pnl_usdc"] = round(
                            self._pnl_for_row(row, prediction), 4
                        )
                changed = True
                summary["updated"] += 1
            except Exception as exc:
                summary["errors"].append(f"{row.get('slug')}: {exc}")
        if changed:
            try:
                self._write_rows(rows)
            except Exception as exc:
                summary["errors"].append(f"cannot rewrite {LIVE_ORDERS_NAME}: {exc}")
        try:
            summary["realized_today_usdc"] = self._daily_realized_pnl_usdc()
        except Exception:
            pass
        return summary

    def convert_due_makers(self, now: datetime | None = None) -> dict[str, Any]:
        """Cancel resting orders near kickoff and re-buy at the ask (taker).

        Ryan 2026-12-10 ("maker first, convert to market 30 min before
        kickoff if unfilled"): a resting maker order that still hasn't
        filled this many minutes before kickoff is cancelled and its
        unfilled remainder is bought at the current best ask, so the trade
        actually gets on instead of lapsing unfilled. The conversion is a
        limit order AT the ask (same placement path as a new order), so it
        fills immediately as a taker and never pays more than the ask.

        Rules, each row at most once:
        - only in live mode with maker_mode on; log-only never converts;
        - only while kickoff is in the future and within
          ``convert_to_market_minutes_before_kickoff`` minutes;
        - skip when the ask is above signal ask + ``convert_price_cap_usdc``
          (model-line hard cap, user 2026-12-29; no chasing);
        - skip when model_prob - ask <= 0, so conversion cannot spend the
          whole remaining edge (unless a separately approved trial opts out);
        - skip when the remainder is below the order minimums or cash
          does not cover it;
        - after kickoff nothing converts (no in-play buying on a
          pre-match signal).

        Returns ``{"converted": n, "skipped": [...], "errors": [...]}``.
        Never raises. The loop calls it every cycle after reconcile, so a
        due order is caught within one cycle (30 min).
        """
        summary: dict[str, Any] = {"converted": 0, "skipped": [], "errors": []}
        if not self.cfg.enabled or self.cfg.mode != "live" or not self.cfg.maker_mode:
            return summary
        try:
            rows = self._read_rows()
        except Exception as exc:
            summary["errors"].append(f"cannot read {LIVE_ORDERS_NAME}: {exc}")
            return summary
        seen: set[str] = set()
        todo: list[dict[str, Any]] = []
        for row in rows:
            if not row.get("order_id"):
                continue
            if row.get("slug") in seen:
                continue
            seen.add(row["slug"])
            todo.append(row)
        if not todo:
            return summary
        try:
            client = self._get_client()
        except LiveCredentialsMissing as exc:
            summary["errors"].append(str(exc))
            return summary
        try:
            ledger = {
                row.slug: row
                for row in load_predictions(self.out_dir / PREDICTIONS_NAME)
            }
        except Exception as exc:
            summary["errors"].append(f"cannot read {PREDICTIONS_NAME}: {exc}")
            return summary
        now = now or datetime.now(tz=UTC)
        window = timedelta(minutes=float(self.cfg.convert_to_market_minutes_before_kickoff))
        cap_extra = float(self.cfg.convert_price_cap_usdc)
        changed = False
        for row in todo:
            slug = str(row.get("slug") or "")
            if row.get("converted_from_order_id"):
                continue
            prediction = ledger.get(slug)
            if prediction is None or prediction.resolved:
                continue
            kickoff = _parse_dt(prediction.kickoff)
            if kickoff is None:
                continue
            to_kickoff = kickoff - now
            if to_kickoff > window:
                continue
            if to_kickoff <= timedelta(0):
                # Expired maker: cancel any resting remainder so it cannot
                # fill in-play at a stale pre-match price.
                if str(row.get("order_status") or "").strip().lower() in ("live", "open"):
                    try:
                        from py_clob_client_v2.clob_types import OrderPayload
                        client.cancel_order(OrderPayload(orderID=row["order_id"]))
                        row["order_status"] = "canceled"
                        changed = True
                        summary["skipped"].append(f"{slug}: cancelled resting maker at kickoff")
                    except Exception as exc:
                        summary["errors"].append(f"{slug}: kickoff cancel failed: {exc}")
                continue
            token_id = row.get("token_id")
            if not token_id:
                summary["skipped"].append(f"{slug}: no token recorded")
                continue
            try:
                resp = client.get_order(row["order_id"])
            except Exception as exc:
                summary["errors"].append(f"{slug}: get_order failed: {exc}")
                continue
            if not isinstance(resp, dict) or not resp:
                # Fill state unknown (get_order returns null for some V2
                # orders). Converting blind can double-buy a filled maker
                # (Kings: 8 maker + 8 conversion + 8 reverse = 24 shares).
                summary["skipped"].append(f"{slug}: get_order unknown; not converting")
                continue
            status = ""
            matched: Any = None
            if isinstance(resp, dict):
                status = str(resp.get("status") or "").strip().lower()
                matched = resp.get("size_matched", resp.get("sizeMatched"))
            if status in self.DEAD_ORDER_STATUSES:
                row["order_status"] = status
                changed = True
                continue
            # Fail closed (Codex audit 2026-12-29 H1): a non-empty
            # get_order dict without size_matched does NOT prove the
            # maker is unfilled. Falling back to the stale ledger
            # filled_shares can re-buy shares that already filled.
            if matched is None:
                summary["skipped"].append(
                    f"{slug}: get_order missing size_matched; not converting")
                continue
            try:
                filled = float(matched)
            except (TypeError, ValueError):
                summary["skipped"].append(
                    f"{slug}: get_order size_matched unreadable; not converting")
                continue
            if filled < 0:
                summary["skipped"].append(
                    f"{slug}: get_order size_matched negative; not converting")
                continue
            shares = float(row.get("shares", 0.0))
            remaining = round(shares - filled, 4)
            if remaining <= 0:
                row["order_status"] = status or row.get("order_status")
                row["filled_shares"] = filled
                row["filled_basis"] = "actual"
                changed = True
                continue
            entry = float(prediction.entry_price)
            best_ask = self._best_ask(client, token_id)
            if best_ask is None:
                summary["skipped"].append(f"{slug}: no ask on the book")
                continue
            raw_signal_ask = row.get("ask_at_signal")
            try:
                signal_ask = float(raw_signal_ask) if raw_signal_ask is not None else entry
            except (TypeError, ValueError):
                signal_ask = entry
            if signal_ask <= 0:
                signal_ask = entry
            cap_base = signal_ask if self.cfg.convert_cap_basis == "signal_ask" else entry
            cap = round(cap_base + cap_extra, 2)
            if best_ask > cap + 1e-9:
                reason = "convert_ask_above_hard_cap"
                detail = (
                    f"ask {best_ask:.2f} above {self.cfg.convert_cap_basis}+cap "
                    f"{cap:.2f} (signal ask {signal_ask:.2f}, entry {entry:.2f})"
                )
                row["convert_blocked_reason"] = reason
                row["convert_blocked_detail"] = detail
                row["convert_blocked_at"] = _now_iso()
                changed = True
                summary["skipped"].append(f"{slug}: {reason}: {detail}; leaving resting")
                continue
            remaining_edge = float(prediction.model_prob) - best_ask
            if self.cfg.convert_require_positive_remaining_edge and remaining_edge <= 1e-12:
                reason = "convert_no_remaining_edge"
                detail = (
                    f"model_prob {float(prediction.model_prob):.4f} - ask "
                    f"{best_ask:.2f} = {remaining_edge:+.4f} <= 0"
                )
                row["convert_blocked_reason"] = reason
                row["convert_blocked_detail"] = detail
                row["convert_blocked_at"] = _now_iso()
                changed = True
                summary["skipped"].append(f"{slug}: {reason}: {detail}; leaving resting")
                continue
            cost = round(remaining * best_ask, 4)
            if remaining < MIN_SHARES or cost < MIN_ORDER_VALUE_USDC:
                summary["skipped"].append(
                    f"{slug}: remainder {remaining:g} shares / ${cost:.2f} below minimum"
                )
                continue
            min_size = self._min_order_size(client, token_id)
            if remaining < min_size:
                summary["skipped"].append(
                    f"{slug}: remainder {remaining:g} shares < market minimum {min_size:g}"
                )
                continue
            cash = self._cash_available()
            if cash < cost:
                summary["skipped"].append(
                    f"{slug}: cash ${cash:.2f} < ${cost:.2f} for the remainder"
                )
                continue
            try:
                from py_clob_client_v2.clob_types import OrderPayload

                client.cancel_order(OrderPayload(orderID=row["order_id"]))
            except Exception as exc:
                summary["errors"].append(f"{slug}: cancel failed: {exc}")
                continue
            # The cancel may have raced a fill: re-check before re-buying.
            try:
                resp2 = client.get_order(row["order_id"])
                matched2: Any = None
                status2 = ""
                if isinstance(resp2, dict):
                    matched2 = resp2.get("size_matched", resp2.get("sizeMatched"))
                    status2 = str(resp2.get("status") or "").strip().lower()
                # Fail closed (H1): post-cancel dict without
                # size_matched is unknown fill, never re-buy on the
                # pre-cancel remainder.
                if not isinstance(resp2, dict) or not resp2 or matched2 is None:
                    summary["skipped"].append(
                        f"{slug}: post-cancel fill unknown; not re-buying")
                    continue
                if matched2 is not None:
                    filled2 = float(matched2)
                    if filled2 < 0:
                        summary["skipped"].append(
                            f"{slug}: post-cancel size_matched negative; not re-buying")
                        continue
                    if filled2 >= shares:
                        row["order_status"] = status2 or "matched"
                        row["filled_shares"] = filled2
                        row["filled_basis"] = "actual"
                        changed = True
                        summary["skipped"].append(
                            f"{slug}: filled fully before the cancel landed"
                        )
                        continue
                    filled = filled2
                    remaining = round(shares - filled, 4)
                    cost = round(remaining * best_ask, 4)
            except Exception:
                summary["skipped"].append(
                    f"{slug}: post-cancel fill check failed; not re-buying")
                continue
            if not isinstance(resp2, dict) or not resp2:
                summary["skipped"].append(
                    f"{slug}: post-cancel fill unknown; not re-buying")
                continue
            if remaining <= 0:
                continue
            try:
                from py_clob_client_v2.clob_types import (
                    OrderArgsV2,
                    PartialCreateOrderOptions,
                )

                if row.get("is_position"):
                    order_args = OrderArgsV2(
                        position_id=token_id,
                        price=round(best_ask, 2),
                        size=remaining,
                        side="BUY",
                    )
                else:
                    order_args = OrderArgsV2(
                        token_id=token_id,
                        price=round(best_ask, 2),
                        size=remaining,
                        side="BUY",
                    )
                response = client.create_and_post_order(
                    order_args,
                    PartialCreateOrderOptions(version=2, neg_risk=None),
                )
            except Exception as exc:
                summary["errors"].append(
                    f"{slug}: conversion placement failed: {type(exc).__name__}: {exc}"
                )
                continue
            new_id = self._order_id_from(response)
            if not new_id:
                summary["errors"].append(
                    f"{slug}: conversion placement returned no order id: {response!r}"
                )
                continue
            old_id = str(row["order_id"])
            row.pop("convert_blocked_reason", None)
            row.pop("convert_blocked_detail", None)
            row.pop("convert_blocked_at", None)
            row["converted_from_order_id"] = old_id
            row["order_id"] = new_id
            if isinstance(response, dict) and response.get("status"):
                row["order_status"] = str(response["status"])
            else:
                row["order_status"] = "live"
            row["pre_convert_price"] = float(row.get("limit_price") or 0.0)
            row["limit_price"] = round(best_ask, 2)
            row["pre_convert_filled"] = filled
            # The conversion order's fill is not known yet. Recording the
            # pre-convert fill as the total (basis "actual") froze
            # filled_shares at 0 for fully-filled conversions, so
            # settlement wrote pnl 0 (NBA trial #2/#7, venue activity
            # showed BUY 5 + REDEEM 5). Leave unknown; reconciliation
            # fills it from get_order (pre + matched) or matched status.
            row["filled_shares"] = None
            row["filled_basis"] = None
            row["note"] = (
                (row.get("note") or "")
                + f"; converted to market {_now_iso()}: cancelled {old_id}, "
                f"bought {remaining:g} @ {best_ask:.2f} (taker; was resting maker)"
            )
            changed = True
            summary["converted"] += 1
            self.log.info(
                "maker->market converted for {}: {} -> {} ({} shares @ {:.2f})",
                slug,
                old_id,
                new_id,
                remaining,
                best_ask,
            )
        if changed:
            try:
                self._write_rows(rows)
            except Exception as exc:
                summary["errors"].append(f"cannot rewrite {LIVE_ORDERS_NAME}: {exc}")
        return summary

    @staticmethod
    def _best_ask(client: Any, token_id: str) -> float | None:
        """Best ask from the CLOB book, or None when the book is unreadable.

        Asks are not guaranteed sorted best-first, so take the minimum
        price across the ask side.
        """
        try:
            book = client.get_order_book(token_id)
        except Exception:
            return None
        asks = None
        if isinstance(book, dict):
            asks = book.get("asks")
        else:
            asks = getattr(book, "asks", None)
        prices: list[float] = []
        for ask in asks or []:
            if isinstance(ask, dict):
                raw = ask.get("price")
            else:
                raw = getattr(ask, "price", None)
            if raw is None:
                continue
            try:
                prices.append(float(raw))
            except (TypeError, ValueError):
                continue
        return min(prices) if prices else None

    def daily_realized_pnl_usdc(self, day: Any = None) -> float:
        """Realised live P&L for one CST calendar date (default: today).

        Sums placed orders whose prediction settled that day: the stored
        realised value when reconciliation already computed it, otherwise an
        assumed-full-fill computation. Void predictions contribute nothing.
        """
        return self._daily_realized_pnl_usdc(day)

    # -- live path ------------------------------------------------------

    def _on_signal_live(
        self,
        prediction: Prediction,
        snapshot: MarketSnapshot | None,
        token_id: str | None,
        *,
        is_position: bool = False,
        limit: float,
        size: float,
        shares: float,
        would_fill: bool,
        below_min_shares: bool,
        below_min_value: bool,
        note: str,
    ) -> LiveOrderIntent:
        """Place the order for a new signal after the safety rails.

        ``limit`` is the order price: the signal entry, or the maker price
        (1 tick below the best ask) when maker mode is on.
        """

        def blocked(reason: str, message: str) -> LiveOrderIntent:
            self.log.warning("live order blocked for {}: {}", prediction.slug, message)
            intent = self._base_intent(
                prediction,
                snapshot,
                token_id,
                is_position=is_position,
                limit=limit,
                size=size,
                shares=shares,
                would_fill=would_fill,
                below_min_shares=below_min_shares,
                below_min_value=below_min_value,
                note=f"{message}; {note}" if note else message,
                blocked_reason=reason,
            )
            self._append(intent)
            return intent

        # Idempotency: never place two orders for one slug.
        placed = self._placed_row(prediction.slug)
        if placed is not None:
            return blocked(
                "duplicate_order",
                f"order {placed.get('order_id')} already placed for this slug; skipping",
            )
        # Live applies to NEW signals only: a slug already recorded log-only
        # (#99-#104 and any earlier log-only row) is never ordered live.
        if self._any_log_only_row(prediction.slug):
            return blocked(
                "already_log_only",
                "slug already has a log_only intent; live applies to new signals only",
            )
        cross = self._cross_line_holder(token_id) if token_id else None
        if cross is not None:
            return blocked(
                "cross_line_duplicate",
                f"token already held by {cross}; skipping to avoid stacked "
                "exposure (cross-line dedupe 2026-12-21)",
            )
        # Opposite-side hedge block (user 2026-12-30): whichever line
        # placed first on a slug keeps the exposure; a later line on the
        # opposite side records sim only. Two filled sides lock in the
        # spread and contaminate both lines' trial samples.
        opposite = self._cross_line_opposite_holder(
            prediction.slug, prediction.side)
        if opposite is not None:
            return blocked(
                "cross_line_opposite_hedge",
                f"opposite side of this slug already held by {opposite}; "
                "skipping live to avoid a hedged pair (user 2026-12-30), "
                "sim only",
            )
        if token_id is None:
            return blocked(
                "token_unresolved",
                "token unresolved at signal time; cannot place a live order",
            )
        # Rail (c): minimum shares / minimum order value.
        if below_min_shares or below_min_value:
            return blocked(
                "below_minimum",
                f"order would be rejected: {shares:.2f} shares / ${size:.2f} "
                f"is below the Polymarket minimum ({MIN_SHARES:g} shares / "
                f"${MIN_ORDER_VALUE_USDC:.2f})",
            )
        # The client needs the signing key + API creds; without them refuse
        # loudly (log + failed intent), never silently fall back to log-only.
        try:
            client = self._get_client()
        except LiveCredentialsMissing as exc:
            self.log.error("live order refused for {}: {}", prediction.slug, exc)
            return blocked(exc.reason, str(exc))
        except Exception as exc:
            self.log.error(
                "live client build failed for {}: {}", prediction.slug, exc
            )
            return blocked("client_build_failed", f"live client build failed: {exc}")
        # Rail (a): daily realised loss cap (CST calendar date).
        pnl_today = self._daily_realized_pnl_usdc()
        if pnl_today <= -float(self.cfg.max_daily_loss_usdc):
            return blocked(
                "daily_loss_cap",
                f"daily realised live P&L ${pnl_today:.2f} has reached the "
                f"-${self.cfg.max_daily_loss_usdc:.2f} cap; no new orders today",
            )
        # Rail (b): open exposure cap.
        exposure = self._open_exposure()
        if exposure is None:
            return blocked(
                "exposure_unknown",
                "cannot read the ledger to verify open exposure; refusing to place",
            )
        if exposure + size > float(self.cfg.max_open_exposure_usdc):
            return blocked(
                "exposure_cap",
                f"open exposure ${exposure:.2f} + ${size:.2f} would exceed the "
                f"${self.cfg.max_open_exposure_usdc:.2f} cap",
            )
        # Rail (e): funding - the funder's live CLOB cash (via sig_type 3;
        # ledger fallback) must cover the stake. The $50 exposure cap sits
        # above the $24.47 cash, so cash binds first.
        cash = self._cash_available()
        if cash < size:
            return blocked(
                "insufficient_cash",
                f"cash available ${cash:.2f} < ${size:.2f} stake "
                f"(starting cash ${self.cfg.starting_cash_usdc:.2f}); "
                "top up the funder wallet before placing",
            )
        # Rail (d): the market's actual minimum order size when available.
        min_size = self._min_order_size(client, token_id)
        if shares < min_size:
            return blocked(
                "min_order_size",
                f"shares {shares:.2f} < market minimum order size {min_size:g}",
            )
        # Place a GTC limit BUY at ``limit`` (the signal entry, or the maker
        # price 1 tick below the ask when maker mode is on, Ryan 2026-12-10).
        # OrderArgsV2.size is SHARES (ConditionalToken amount), not USDC: the
        # order is a fixed 10 shares, so price * size is the amount (10 x the
        # order price, $3.90 at 0.39). Version 2 pins the V2 exchange (no
        # get_version call); tick_size still resolves from the market (a read,
        # not an order).
        # neg_risk=None lets the v2 client ask CLOB /neg-risk for this
        # token (cached per client) instead of assuming. That matters:
        # soccer three-outcome markets ARE neg-risk, so the old hardcoded
        # neg_risk=False signed them against exchange_v2 instead of
        # neg_risk_exchange_v2 — the EIP-712 domain separator was wrong
        # and the server rejected every sandbox soccer order since the
        # V2 migration with "invalid POLY_1271 signature"
        # (#108 Napoli, 2026-12-08 22:08). NBA moneyline markets are
        # neg-risk False, which is why those fills worked with False.
        # V2 markets are the exception: they trade on Exchange V3 via
        # position_id, not on Exchange V2 via token_id (2026-12-08:
        # the Celtics NBA market failed 4x with "invalid POLY_1271
        # signature" on the token_id path — the EIP-712 domain separator
        # binds the exchange). The client overrides version to 3 when
        # position_id is set (_resolve_order_routing), so version=2 stays
        # as given for both routes. For a V2 market the asset id IS the
        # position id (clobTokenIds == positionIds), so the book lookup
        # above still works unchanged.
        try:
            from py_clob_client_v2.clob_types import (
                OrderArgsV2,
                PartialCreateOrderOptions,
            )

            if is_position:
                order_args = OrderArgsV2(
                    position_id=token_id,
                    price=limit,
                    size=round(shares, 4),
                    side="BUY",
                )
            else:
                order_args = OrderArgsV2(
                    token_id=token_id,
                    price=limit,
                    size=round(shares, 4),
                    side="BUY",
                )
            response = client.create_and_post_order(
                order_args,
                PartialCreateOrderOptions(version=2, neg_risk=None),
            )
        except Exception as exc:
            self.log.error(
                "live order placement failed for {}: {}", prediction.slug, exc
            )
            return blocked(
                "placement_failed",
                f"placement failed: {type(exc).__name__}: {exc}",
            )
        order_id = self._order_id_from(response)
        if not order_id:
            return blocked(
                "placement_failed",
                f"placement returned no order id: {response!r}",
            )
        status = "live"
        if isinstance(response, dict) and response.get("status"):
            status = str(response["status"])
        intent = self._base_intent(
            prediction,
            snapshot,
            token_id,
            is_position=is_position,
            limit=limit,
            size=size,
            shares=shares,
            would_fill=would_fill,
            below_min_shares=below_min_shares,
            below_min_value=below_min_value,
            note=(
                f"{note}; placed {order_id} (GTC BUY {round(shares, 4)} @ {limit}); "
                f"status {status}"
                if note
                else f"placed {order_id} (GTC BUY {round(shares, 4)} @ {limit}); "
                f"status {status}"
            ),
        )
        intent.order_id = order_id
        intent.order_status = status
        intent.placed_at = _now_iso()
        self._append(intent)
        self.log.info(
            "live order placed for {}: {} @ {:.3f} x {:.2f} shares (${:.2f})",
            prediction.slug,
            order_id,
            limit,
            shares,
            size,
        )
        return intent

    def _base_intent(
        self,
        prediction: Prediction,
        snapshot: MarketSnapshot | None,
        token_id: str | None,
        *,
        is_position: bool = False,
        limit: float,
        size: float,
        shares: float,
        would_fill: bool,
        below_min_shares: bool,
        below_min_value: bool,
        note: str,
        blocked_reason: str | None = None,
    ) -> LiveOrderIntent:
        return LiveOrderIntent(
            slug=prediction.slug,
            match=prediction.match,
            side=prediction.side,
            token_id=token_id,
            is_position=is_position,
            limit_price=limit,
            size_usdc=size,
            shares=round(shares, 4),
            model_prob=float(prediction.model_prob),
            edge=float(prediction.edge),
            confidence=prediction.confidence,
            made_at=prediction.made_at,
            kickoff=prediction.kickoff,
            ask_at_signal=float(snapshot.best_ask) if snapshot is not None else None,
            ask_size_at_signal=float(snapshot.ask_size)
            if snapshot is not None
            else None,
            would_fill_fully=would_fill,
            below_min_shares=below_min_shares,
            below_min_value=below_min_value,
            mode=self.cfg.mode,
            open_exposure_usdc=self._open_exposure(),
            note=note,
            blocked_reason=blocked_reason,
            cash_available_usdc=self._cash_available()
            if self.cfg.mode == "live"
            else None,
        )

    # -- client ---------------------------------------------------------

    def _get_client(self) -> Any:
        """Build (once) and cache the real CLOB client.

        Raises :class:`LiveCredentialsMissing` when the signing key or the
        API credentials are absent, or the key cannot be used. The caller
        records the refusal as a failed intent; nothing is ever placed.
        """
        if self._client is not None:
            return self._client
        # The funder is REQUIRED: the signing wallet holds no cash, so an
        # order built without it could never be funded. Checked before the
        # factory path too, so tests cannot accidentally build a client
        # without one.
        if not (self.cfg.funder or "").strip():
            raise LiveCredentialsMissing(
                "missing_funder",
                "live mode refused: live.funder is not set; the signing wallet "
                "holds no cash, the funder wallet funds the orders",
            )
        if self._client_factory is not None:
            self._client = self._client_factory()
            return self._client
        # SOCKS tunnel: the trader is the only process that can reliably
        # (re)start it (worker-started tunnels are reaped). Ensure it is up
        # before building the client, so a dead tunnel becomes a loud failed
        # intent instead of a silent 403.
        if (self.cfg.socks_proxy or "").strip():
            _ensure_socks_tunnel(self.cfg.socks_proxy)
        signing_key = os.environ.get(SIGNING_KEY_ENV, "").strip()
        api_key = os.environ.get(API_KEY_ENV, "").strip()
        api_secret = os.environ.get(API_SECRET_ENV, "").strip()
        api_passphrase = os.environ.get(API_PASSPHRASE_ENV, "").strip()
        if not signing_key or not api_key or not api_secret or not api_passphrase:
            # The loop's load_settings() already loads .env; this covers
            # direct construction (daily stats, replays) in a fresh process.
            try:
                from .config import load_env_files

                load_env_files()
            except Exception:
                pass
            signing_key = signing_key or os.environ.get(SIGNING_KEY_ENV, "").strip()
            api_key = api_key or os.environ.get(API_KEY_ENV, "").strip()
            api_secret = api_secret or os.environ.get(API_SECRET_ENV, "").strip()
            api_passphrase = (
                api_passphrase or os.environ.get(API_PASSPHRASE_ENV, "").strip()
            )
        if not signing_key:
            raise LiveCredentialsMissing(
                "missing_signing_key",
                f"live mode refused: {SIGNING_KEY_ENV} is not set in the "
                "environment or .env; set it before flipping to live "
                "(the raw wallet key is never pasted into chat or code)",
            )
        if not api_key or not api_secret or not api_passphrase:
            raise LiveCredentialsMissing(
                "missing_api_creds",
                "live mode refused: CLOB_API_KEY / CLOB_API_SECRET / "
                "CLOB_API_PASSPHRASE are not all set in the environment or .env",
            )
        try:
            from py_clob_client_v2.client import ClobClient
            from py_clob_client_v2.clob_types import ApiCreds

            # SOCKS proxy for the trader's CLOB traffic (LiveCfg.socks_proxy):
            # the sandbox egress is US-blocked by Polymarket, so live orders go
            # through the tunnel to Ryan's PC. py-clob-client-v2 has no proxy
            # option; all its HTTP goes through the module-level _http_client,
            # so swap it for a SOCKS-proxied one. The loop's own market-data
            # client (polymarket.py) is untouched. Unset = default egress.
            if (self.cfg.socks_proxy or "").strip():
                try:
                    import httpx as _httpx
                    from py_clob_client_v2.http_helpers import helpers as _clob_http

                    _clob_http._http_client = _httpx.Client(
                        http2=True,
                        proxy=self.cfg.socks_proxy.strip(),
                    )
                except Exception as exc:
                    raise LiveCredentialsMissing(
                        "socks_proxy_failed",
                        f"live SOCKS proxy failed: {exc}",
                    ) from exc

            self._client = ClobClient(
                CLOB_HOST,
                chain_id=POLYGON_CHAIN_ID,
                key=signing_key,
                creds=ApiCreds(
                    api_key=api_key,
                    api_secret=api_secret,
                    api_passphrase=api_passphrase,
                ),
                # None means "the signer address" (OrderBuilder default);
                # set live.funder to trade from another address instead.
                funder=self.cfg.funder,
                # Order-signing signature type (py-clob-client-v2
                # SignatureTypeV2): 3 = POLY_1271, the funder is a
                # deposit wallet (ERC-1271). v2 signs these via ERC-7739
                # nested TypedDataSign, so 3 is valid here — v1's
                # py-order-utils enum had NO 3 for signing ("Invalid order
                # inputs", #106) and v1 itself was then rejected
                # server-side ("invalid order version", CLOB V2, #107).
                # The balance read (funder_cash_usdc) also uses 3.
                signature_type=self.cfg.order_signature_type,
            )
        except Exception as exc:
            raise LiveCredentialsMissing(
                "client_build_failed", f"live client build failed: {exc}"
            ) from exc
        return self._client

    # -- rails helpers ---------------------------------------------------

    def _min_order_size(self, client: Any, token_id: str) -> float:
        """The market's actual minimum order size, else the 5-share default.

        ``get_order_book`` is an unauthenticated (Level-0) endpoint; any
        failure falls back to :data:`MIN_SHARES` rather than blocking the
        trade on a read error.
        """
        try:
            book = client.get_order_book(token_id)
            raw = None
            if isinstance(book, dict):
                raw = book.get("min_order_size")
            else:
                raw = getattr(book, "min_order_size", None)
            if raw is not None:
                value = float(raw)
                if value > 0:
                    return value
        except Exception as exc:
            self.log.warning(
                "min_order_size lookup failed for {}: {}; assuming {}",
                token_id,
                exc,
                MIN_SHARES,
            )
        return MIN_SHARES

    @staticmethod
    def _order_id_from(response: Any) -> str | None:
        if isinstance(response, dict):
            for key in ("orderID", "orderId", "order_id", "id"):
                value = response.get(key)
                if value:
                    return str(value)
        return None

    def _pnl_for_row(self, row: dict[str, Any], prediction: Prediction) -> float:
        """Realised P&L for one settled placed order, from its actual fill.

        A full fill of S shares at price p costs S*p; a win pays S*1. When the
        fill size is unknown the caller assumes a full fill (``shares``).
        """
        filled = row.get("filled_shares")
        if filled is None:
            filled = float(row.get("shares", 0.0))
        price = float(row.get("limit_price", 0.0))
        if prediction.won:
            return float(filled) * (1.0 - price)
        return -float(filled) * price

    def _daily_realized_pnl_usdc(self, day: Any = None) -> float:
        """Realised live P&L for one CST date (default today), see :meth:`daily_realized_pnl_usdc`."""
        if day is None:
            day = datetime.now(tz=CST).date()
        try:
            ledger = {
                row.slug: row
                for row in load_predictions(self.out_dir / PREDICTIONS_NAME)
            }
            rows = self._read_rows()
        except Exception:
            return 0.0
        seen: set[str] = set()
        total = 0.0
        for row in rows:
            if not row.get("order_id") or row.get("slug") in seen:
                continue
            seen.add(row["slug"])
            prediction = ledger.get(row["slug"])
            if prediction is None or not prediction.resolved or prediction.void:
                # Reverse-away ledger has no Prediction rows; its live rows
                # carry realized_pnl_usdc + settled_at directly.
                stored = row.get("realized_pnl_usdc")
                settled_at = _parse_dt(row.get("settled_at"))
                if stored is not None and settled_at is not None \
                        and settled_at.astimezone(CST).date() == day:
                    total += float(stored)
                continue
            settled_at = _parse_dt(prediction.settled_at)
            if settled_at is None or settled_at.astimezone(CST).date() != day:
                continue
            stored = row.get("realized_pnl_usdc")
            if stored is not None:
                total += float(stored)
            else:
                total += self._pnl_for_row(row, prediction)
        return round(total, 4)

    def cash_available_usdc(self) -> float:
        """Cash available for a new order: live funder cash first, ledger fallback.

        The live CLOB cash (``funder_cash_usdc()``) is the ground truth: it
        sees browser-placed orders (no ``order_id``) and the shared
        PolymarketBot wallet, which the local ledger cannot. When the live
        read is unavailable (log-only mode, tunnel down, CLOB error, test
        fakes), it falls back to the local ledger
        (``starting_cash_usdc + settled realised P&L - open reservations``).
        Void predictions release their reservation (a voided market cancels
        orders and refunds fills). Fail-closed: 0.0 when neither source can
        be read.
        """
        return self._cash_available()

    def ledger_cash_usdc(self) -> float:
        """Cash available from the local ledger only (diagnostic).

        ``starting_cash_usdc + settled realised P&L - open reservations``,
        counting only rows WITH an ``order_id``. Browser-placed orders and
        the shared PolymarketBot wallet are invisible here, so this can
        drift from the live cash; ``check_cash.py`` reports both.
        """
        return self._ledger_cash()

    def funder_cash_usdc(self) -> float | None:
        """The funder wallet's live CLOB cash (USDC), or None if unreadable.

        Reads ``get_balance_allowance(COLLATERAL)`` through the trader's
        client. The funder is a Polymarket deposit wallet (signature_type
        3, ERC-1271), so the balance call MUST use sig_type 3: sig 1/2
        return $0 and the EOA default reads the SIGNER's balance (0).
        Verified 2026-12-07: sig_type 3 returns $24.47, matching Ryan's
        screenshot. In v2 the balance call reads the CLIENT's
        signature_type (order_signature_type, 3), so it matches order
        signing. Returns None (never a wrong number) in log-only mode,
        when the client cannot be built, when the client has no balance
        method (test fakes), or when the call fails — the caller falls
        back to the local ledger.
        """
        if self.cfg.mode != "live":
            return None
        try:
            client = self._get_client()
        except Exception:
            return None
        get_balance = getattr(client, "get_balance_allowance", None)
        if get_balance is None:
            return None
        try:
            from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

            result = get_balance(
                BalanceAllowanceParams(
                    asset_type=AssetType.COLLATERAL,
                    signature_type=self.cfg.signature_type,
                )
            )
        except Exception:
            return None
        try:
            if isinstance(result, dict):
                raw = result.get("balance")
            else:
                raw = getattr(result, "balance", None)
            if raw is None:
                return None
            return round(float(raw) / 1e6, 4)
        except Exception:
            return None

    def _cash_available(self) -> float:
        """Cash available for a new order: live funder cash first, ledger fallback.

        The live CLOB cash is the ground truth (see ``funder_cash_usdc``);
        the local ledger (``_ledger_cash``) is the fallback when the live
        read is unavailable. Never raises: a read failure degrades to the
        ledger, and a ledger failure degrades to 0.0 (fail-closed).
        """
        live = self.funder_cash_usdc()
        if live is not None:
            return round(live, 4)
        return self._ledger_cash()

    def _ledger_cash(self) -> float:
        try:
            ledger = {
                row.slug: row
                for row in load_predictions(self.out_dir / PREDICTIONS_NAME)
            }
            rows = self._read_rows()
        except Exception:
            return 0.0
        seen: set[str] = set()
        realised = 0.0
        reserved = 0.0
        for row in rows:
            if not row.get("order_id") or row.get("slug") in seen:
                continue
            seen.add(row["slug"])
            prediction = ledger.get(row["slug"])
            if prediction is None or not prediction.resolved:
                reserved += float(row.get("size_usdc", 0.0))
            elif prediction.void:
                continue
            else:
                stored = row.get("realized_pnl_usdc")
                if stored is not None:
                    realised += float(stored)
                else:
                    realised += self._pnl_for_row(row, prediction)
        return round(
            float(self.cfg.starting_cash_usdc) + realised - reserved, 4
        )

    # -- file helpers ----------------------------------------------------

    def _append(self, intent: LiveOrderIntent) -> None:
        path = self.out_dir / LIVE_ORDERS_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(intent.model_dump(), ensure_ascii=False) + "\n")

    def _read_rows(self) -> list[dict[str, Any]]:
        path = self.out_dir / LIVE_ORDERS_NAME
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def _write_rows(self, rows: list[dict[str, Any]]) -> None:
        path = self.out_dir / LIVE_ORDERS_NAME
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp, path)

    # Order statuses that mean the exchange-side order is dead and can never
    # fill again, so they must NOT block a retry. A resting ("live") or
    # filled ("matched") order still blocks, to prevent duplicates. Learned
    # 2026-12-08: an NBA Nets limit order went INVALID (never filled, likely
    # invalidated at kickoff) and the old check blocked its V2 retry.
    DEAD_ORDER_STATUSES = frozenset({"invalid", "cancelled", "canceled", "expired"})

    # Ledger dirs of every live line sharing this account. A token bought
    # by one line must not be bought again by another: Kings 2026-12-21
    # stacked main 8 + reverse-away 8 (+8 conversion race = 24 shares).
    CROSS_LINE_DIRS = ("signals", "signals_nba", "signals_nba_away_shadow",
                       "esports/signals_live")

    def _cross_line_holder(self, token_id: str | None) -> str | None:
        """Name of another line holding an unsettled real order on token."""
        if not token_id:
            return None
        root = self.out_dir.parent
        # copy-trade positions (state.json keyed by token)
        try:
            state = json.loads((root / "copytrade_dolphin" / "state.json").read_text())
            if str(token_id) in (state.get("positions") or {}):
                return "copytrade"
        except Exception:
            pass
        for rel in self.CROSS_LINE_DIRS:
            path = root / rel / LIVE_ORDERS_NAME
            if path.parent == self.out_dir or not path.is_file():
                continue
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    if str(token_id) not in line:
                        continue
                    row = json.loads(line)
                    if (str(row.get("token_id")) == str(token_id)
                            and row.get("order_id")
                            and row.get("realized_pnl_usdc") is None
                            and str(row.get("order_status") or "").strip().lower()
                            not in self.DEAD_ORDER_STATUSES):
                        return rel
            except Exception:
                continue
        return None

    def _cross_line_opposite_holder(
            self, slug: str, side: str) -> str | None:
        """Name of another line holding the opposite side of ``slug``.

        A dead order confirmed unfilled (filled_shares == 0) holds no
        exposure and does not block. A dead order that filled, or whose
        fill is still unknown, does block: canceled makers can have
        filled (reverse-away trial #5/#8/#13), so unknown stays unknown
        and fails closed.
        """
        if not slug or not side:
            return None
        root = self.out_dir.parent
        for rel in self.CROSS_LINE_DIRS:
            path = root / rel / LIVE_ORDERS_NAME
            if path.parent == self.out_dir or not path.is_file():
                continue
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    if slug not in line:
                        continue
                    row = json.loads(line)
                    if (row.get("slug") != slug
                            or not row.get("order_id")
                            or row.get("realized_pnl_usdc") is not None
                            or not row.get("side")
                            or row.get("side") == side):
                        continue
                    status = str(row.get("order_status") or "").strip().lower()
                    filled = row.get("filled_shares")
                    if (status in self.DEAD_ORDER_STATUSES
                            and filled is not None
                            and float(filled) == 0.0):
                        continue
                    return rel
            except Exception:
                continue
        return None

    def _placed_row(self, slug: str) -> dict[str, Any] | None:
        """First row for ``slug`` whose order is still live or filled, if any.

        Rows whose exchange-side order died (INVALID / CANCELLED / EXPIRED)
        are skipped, so a dead order does not block a legitimate retry.
        """
        for row in self._read_rows():
            if row.get("slug") == slug and row.get("order_id"):
                status = str(row.get("order_status") or "").strip().lower()
                if status in self.DEAD_ORDER_STATUSES:
                    continue
                return row
        return None

    def _any_log_only_row(self, slug: str) -> bool:
        return any(
            row.get("slug") == slug and row.get("mode") == "log_only"
            for row in self._read_rows()
        )

    def _open_exposure(self) -> float | None:
        """USDC at risk in unsettled orders (pre-append: before this signal).

        Live mode counts only rows that actually placed an order (``order_id``
        set); log-only counts every recorded intent as the hypothetical
        exposure it always showed. One row per slug (first placed row wins),
        and a slug counts only while its prediction is unsettled. Best-effort:
        ``None`` when the ledger cannot be read - the live rail then refuses
        to place rather than guessing.
        """
        try:
            ledger = load_predictions(self.out_dir / PREDICTIONS_NAME)
            settled = {row.slug for row in ledger if row.settled_at is not None}
            rows = self._read_rows()
            seen: set[str] = set()
            total = 0.0
            for row in rows:
                slug = row.get("slug")
                if self.cfg.mode == "live" and not row.get("order_id"):
                    continue
                if slug in seen:
                    continue
                seen.add(slug)
                if str(row.get("order_status") or "").strip().lower() in self.DEAD_ORDER_STATUSES:
                    continue
                if row.get("realized_pnl_usdc") is not None:
                    continue
                if slug not in settled:
                    total += float(row.get("size_usdc", 0.0))
            return round(total, 2)
        except Exception:
            return None
