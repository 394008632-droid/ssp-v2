"""Tests for the live trader (live_trading.py).

Log-only mode must record the exact order that WOULD be placed and never
place one. Live mode places a real order through a (mocked) CLOB client after
the safety rails, records blocks and failures as intents, and never raises
out of the trader. No test touches the network, a real key, or real credentials:
the fake client records placements in memory and the missing-key test runs
with all four credential variables deleted.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from soccer_signal_pipeline.config import LiveCfg
from soccer_signal_pipeline.live_trading import (
    LIVE_ORDERS_NAME,
    LiveCredentialsMissing,
    LiveTrader,
    _ensure_socks_tunnel,
)
from soccer_signal_pipeline.results import (
    PREDICTIONS_NAME,
    Prediction,
    save_predictions,
)

from tests.conftest import make_market


def _prediction(**overrides: object) -> Prediction:
    payload: dict[str, object] = {
        "slug": "cdr-zar-bur-2026-12-03",
        "match": "Real Zaragoza vs Burgos CF",
        "side": "home",
        "model_prob": 0.4875,
        "entry_price": 0.42,
        "confidence": "medium",
        "made_at": "2026-12-03T17:48:59+00:00",
        "mode": "simulate",
        "kelly_fraction": 0.03,
        "edge": 0.0375,
        "kickoff": "2026-12-03T20:00:00+00:00",
    }
    payload.update(overrides)
    return Prediction(**payload)  # type: ignore[arg-type]


def _read_intents(out_dir: Path) -> list[dict]:
    path = out_dir / LIVE_ORDERS_NAME
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _log_only_cfg(settings) -> LiveCfg:
    """A log-only copy of the production live config.

    The tests must not depend on the production mode: default.yaml flipped
    to live on 2026-12-06, so tests that mean "log-only" take an explicit
    copy instead of relying on the fixture's mode.
    """
    return settings.live.model_copy(update={"mode": "log_only", "tiered_sizing": False, "max_order_usdc": None})


def test_config_defaults(settings) -> None:
    # User 2026-12-29 paused soccer live; analysis/sim records continue.
    assert settings.live.enabled is True
    assert settings.live.mode == "log_only"
    assert settings.live.log_only_reason == "soccer_live_paused_user_20261229"
    assert settings.live.shares_per_order == 20.0
    # Funder wallet + verified cash are set in default.yaml (2026-12-07:
    # $24.47 via the sig_type=3 balance read + Ryan's screenshot).
    assert settings.live.funder == "0x8d6c30d1FFbe79baAEc8B65c79164B822965C143"
    assert settings.live.starting_cash_usdc == 151.94
    # The funder is a deposit wallet (ERC-1271): sig_type 3, not EOA (0).
    assert settings.live.signature_type == 3
    # Order signing uses 3 (POLY_1271) in v2: the deposit wallet's orders
    # are signed via ERC-7739 nested TypedDataSign, so 3 is valid for
    # signing now (v1's py-order-utils enum had NO 3, "Invalid order
    # inputs", #106; v1 itself was then rejected server-side, #107).
    assert settings.live.order_signature_type == 3
    # Maker mode is ON in production (Ryan decided 2026-12-10, "挂 maker"):
    # the limit rests 1 tick below the best ask (maker, 0 fee) instead of
    # crossing the ask (taker, ~$0.12/order).
    assert settings.live.maker_mode is True
    # Maker-to-market conversion is ON in production (Ryan decided
    # 2026-12-10): a resting order still unfilled 30 min before kickoff is
    # cancelled and re-bought at the best ask, hard-capped at signal ask + $0.01.
    assert settings.live.convert_to_market_minutes_before_kickoff == 30.0
    assert settings.live.convert_price_cap_usdc == 0.01
    assert settings.live.convert_cap_basis == "signal_ask"
    assert settings.live.convert_require_positive_remaining_edge is True
    # User 2026-12-19: soccer single-order premium cap $7.
    assert settings.live.max_order_usdc == 7.0


def test_log_only_records_intent(tmp_path: Path, settings) -> None:
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    snapshot = make_market(0.42, ask_size=2500.0)
    intent = trader.on_signal(_prediction(), snapshot, token_id="12345")
    assert intent is not None
    assert intent.mode == "log_only"
    assert intent.order_id is None
    assert intent.blocked_reason == "soccer_live_paused_user_20261229"
    assert "no live order placed" in intent.note
    # Maker mode is on in production: the limit rests 1 tick below the ask
    # (ask 0.425 -> limit 0.41), so it does not fill at placement and pays
    # no taker fee if filled later.
    assert intent.limit_price == pytest.approx(0.41, abs=1e-9)
    assert intent.shares == 20.0
    assert intent.size_usdc == pytest.approx(20.0 * 0.41, rel=1e-3)
    assert intent.token_id == "12345"
    assert intent.would_fill_fully is False
    assert intent.below_min_shares is False
    assert intent.below_min_value is False
    assert "maker" in intent.note
    rows = _read_intents(tmp_path)
    assert len(rows) == 1
    assert rows[0]["slug"] == "cdr-zar-bur-2026-12-03"
    assert rows[0]["shares"] == 20.0
    assert rows[0]["size_usdc"] == pytest.approx(8.2, rel=1e-3)


def test_partial_fill_is_flagged(tmp_path: Path, settings) -> None:
    # Partial-fill flagging is a taker-mode concern (the order tries to fill
    # at the ask); maker orders rest by design, so test it with maker off.
    cfg = settings.live.model_copy(update={"mode": "log_only", "maker_mode": False, "tiered_sizing": False, "max_order_usdc": None})
    trader = LiveTrader(cfg, tmp_path)
    snapshot = make_market(0.42, ask_size=1.0)  # less than the 10 shares wanted
    intent = trader.on_signal(_prediction(), snapshot, token_id="12345")
    assert intent is not None
    assert intent.would_fill_fully is False
    assert "partially fill" in intent.note


def test_maker_limit_is_one_tick_below_ask(tmp_path: Path, settings) -> None:
    """Maker mode: limit = min(entry, best_ask - 0.01), rests, no taker fee."""
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    snapshot = make_market(0.42, ask_size=2500.0)  # ask 0.425
    intent = trader.on_signal(_prediction(), snapshot, token_id="12345")
    assert intent is not None
    assert intent.limit_price == pytest.approx(0.41, abs=1e-9)
    assert intent.size_usdc == pytest.approx(8.2, rel=1e-3)
    assert intent.would_fill_fully is False
    assert "maker" in intent.note
    assert "no taker fee" in intent.note


def test_maker_limit_is_entry_when_entry_below_ask(tmp_path: Path, settings) -> None:
    """Maker mode: entry already below the ask, so the limit stays at entry."""
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    snapshot = make_market(0.42, ask_size=2500.0)  # ask 0.425
    intent = trader.on_signal(
        _prediction(entry_price=0.40), snapshot, token_id="12345"
    )
    assert intent is not None
    assert intent.limit_price == pytest.approx(0.40, abs=1e-9)
    assert intent.would_fill_fully is False
    assert "maker" in intent.note


def test_maker_limit_without_snapshot_is_entry_minus_tick(
    tmp_path: Path, settings
) -> None:
    """Maker mode without a book snapshot: best guess is entry - 1 tick."""
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    intent = trader.on_signal(_prediction(), None, token_id="12345")
    assert intent is not None
    assert intent.limit_price == pytest.approx(0.41, abs=1e-9)
    assert intent.would_fill_fully is False
    assert "maker" in intent.note
    assert "no book snapshot" in intent.note


def test_maker_mode_off_places_at_entry(tmp_path: Path, settings) -> None:
    """Maker mode off (taker): the limit is the entry and may fill at once."""
    cfg = settings.live.model_copy(update={"mode": "log_only", "maker_mode": False, "tiered_sizing": False, "max_order_usdc": None})
    trader = LiveTrader(cfg, tmp_path)
    snapshot = make_market(0.42, ask_size=2500.0)  # ask 0.425, size covers 10
    intent = trader.on_signal(_prediction(), snapshot, token_id="12345")
    assert intent is not None
    assert intent.limit_price == pytest.approx(0.42, abs=1e-9)
    assert intent.size_usdc == pytest.approx(8.4, rel=1e-3)
    assert intent.would_fill_fully is True
    assert "maker" not in intent.note


def test_maker_live_order_uses_maker_price(tmp_path: Path, settings) -> None:
    """Live mode with maker on posts the maker price to the CLOB client."""
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake, maker_mode=True)
    intent = trader.on_signal(
        _prediction(), make_market(0.42, ask_size=2500.0), token_id="12345"
    )
    assert intent is not None
    assert intent.order_id == "fake-order-1"
    assert len(fake.posted) == 1
    assert fake.posted[0].price == pytest.approx(0.41, abs=1e-9)
    assert fake.posted[0].size == 10.0
    assert intent.limit_price == pytest.approx(0.41, abs=1e-9)
    assert "maker" in intent.note


def test_token_unresolved_is_noted_not_dropped(tmp_path: Path, settings) -> None:
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id=None)
    assert intent is not None
    assert intent.token_id is None
    assert "re-resolve" in intent.note
    assert len(_read_intents(tmp_path)) == 1


def test_live_mode_missing_signing_key_refuses(tmp_path: Path, settings, monkeypatch) -> None:
    """Live mode without SSP_SIGNING_KEY records a failed intent, never raises.

    The refusal is loud (error log + blocked_reason + note naming the missing
    variable) and the mode stays "live" - it must NOT silently fall back to
    log-only, and the loop must keep running.
    """
    for var in (
        "SSP_SIGNING_KEY",
        "CLOB_API_KEY",
        "CLOB_API_SECRET",
        "CLOB_API_PASSPHRASE",
    ):
        monkeypatch.delenv(var, raising=False)
    # conftest's isolate_env already mocks load_env_files to [], so no .env
    # can sneak credentials in here.
    cfg = settings.live.model_copy(update={"mode": "live"})
    trader = LiveTrader(cfg, tmp_path)  # no factory: the real client path
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.mode == "live"
    assert intent.order_id is None
    assert intent.blocked_reason == "missing_signing_key"
    assert "SSP_SIGNING_KEY" in intent.note
    rows = _read_intents(tmp_path)
    assert len(rows) == 1
    assert rows[0]["blocked_reason"] == "missing_signing_key"
    assert rows[0]["mode"] == "live"


def test_disabled_trader_records_nothing(tmp_path: Path, settings) -> None:
    cfg = settings.live.model_copy(update={"enabled": False})
    trader = LiveTrader(cfg, tmp_path)
    assert trader.on_signal(_prediction(), make_market(0.42), token_id="12345") is None
    assert not (tmp_path / LIVE_ORDERS_NAME).exists()


def test_open_exposure_counts_only_unsettled(tmp_path: Path, settings) -> None:
    settled = _prediction(slug="settled-match", settled_at="2026-12-03T21:18:23+00:00")
    pending = _prediction(slug="pending-match", settled_at=None)
    save_predictions(tmp_path / PREDICTIONS_NAME, [settled, pending])
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    # An intent for the settled match must not count as open exposure.
    trader.on_signal(settled, make_market(0.42), token_id="1")
    assert trader._open_exposure() == 0.0
    trader.on_signal(pending, make_market(0.42), token_id="2")
    # Maker mode: the pending intent is 20 shares at the maker limit 0.41.
    assert trader._open_exposure() == pytest.approx(8.2)


def test_below_minimum_shares_is_flagged(tmp_path: Path, settings) -> None:
    # 4 shares is below the 5-share minimum: Polymarket would reject it.
    # (4 x 0.42 = $1.68, so the $1 minimum value still passes.)
    cfg = _log_only_cfg(settings).model_copy(update={"shares_per_order": 4.0})
    trader = LiveTrader(cfg, tmp_path)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.below_min_shares is True
    assert "minimum 5" in intent.note
    assert intent.below_min_value is False
    assert len(_read_intents(tmp_path)) == 1


def test_below_minimum_value_is_flagged(tmp_path: Path, settings) -> None:
    # 2 shares at 0.42 costs $0.84: below both the 5-share and $1 minimums.
    cfg = _log_only_cfg(settings).model_copy(update={"shares_per_order": 2.0})
    trader = LiveTrader(cfg, tmp_path)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.below_min_shares is True
    assert intent.below_min_value is True
    assert "minimum" in intent.note


def test_ten_shares_clears_minimum_across_entry_band(tmp_path: Path, settings) -> None:
    # 10 shares is >= 5 shares everywhere, and 10 x the entry price is
    # $3.50-$6.50 across the 0.35-0.65 entry band, so the $1 minimum passes too.
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    for entry in (0.35, 0.42, 0.65):
        intent = trader.on_signal(
            _prediction(entry_price=entry), make_market(entry), token_id="12345"
        )
        assert intent is not None
        assert intent.below_min_shares is False, entry
        assert intent.below_min_value is False, entry


def test_live_cfg_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError):
        LiveCfg(mode="paper")  # type: ignore[arg-type]


def test_analyse_records_live_intent_for_a_signal(tmp_path: Path, settings, monkeypatch) -> None:
    """Regression: _analyse must call _record_live_intent for every recorded signal.

    The helper existed since 2026-12-04 but _analyse never called it, so the
    log-only live-trading file stayed empty through the first post-hook signal
    (#99 Bristol City vs Swansea, 2026-12-05). The wiring, not the trader, was
    the missing piece.
    """
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    import soccer_signal_pipeline.loop as loop_mod
    from soccer_signal_pipeline.discover import UpcomingMatch
    from soccer_signal_pipeline.models import MatchRequest

    from tests.conftest import make_signal

    signal = make_signal(side="home", model_prob=0.425, polymarket_mid=0.365, edge=0.025)
    diagnostics = SimpleNamespace(
        signal=signal,
        match=MatchRequest(
            home_team="Bristol City FC",
            away_team="Swansea City AFC",
            polymarket_slug="elc-bri-swa-2026-12-05",
        ),
        markets={"home": make_market(0.365, ask_size=2683.47)},
        mode="simulate",
    )
    monkeypatch.setattr(loop_mod, "_precheck", lambda *a, **k: None)
    monkeypatch.setattr(loop_mod, "_run_match", lambda *a, **k: (signal, diagnostics))
    monkeypatch.setattr(loop_mod, "write_signal", lambda *a, **k: None)
    monkeypatch.setattr(loop_mod, "write_diagnostics", lambda *a, **k: None)
    monkeypatch.setattr(loop_mod, "append_market_snapshot", lambda *a, **k: None)
    calls: list[tuple] = []
    monkeypatch.setattr(loop_mod, "_record_live_intent", lambda *a, **k: calls.append(a))

    match = UpcomingMatch(
        "Bristol City FC", "Swansea City AFC", "elc-bri-swa-2026-12-05",
        datetime.now(tz=UTC) + timedelta(hours=6), "elc",
    )
    stats = loop_mod.LoopStats()
    loop_mod._analyse(settings, tmp_path, stats, match, simulate=True, client=None)

    assert stats.recorded == 1
    assert len(calls) == 1, "_record_live_intent must run once per recorded signal"
    prediction = calls[0][2]
    assert prediction.slug == "elc-bri-swa-2026-12-05"
    assert prediction.entry_price == 0.37


def test_analyse_skips_live_intent_when_no_trade(tmp_path: Path, settings, monkeypatch) -> None:
    """A no-trade verdict records no prediction, so no live intent either."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    import soccer_signal_pipeline.loop as loop_mod
    from soccer_signal_pipeline.discover import UpcomingMatch
    from soccer_signal_pipeline.models import MatchRequest

    from tests.conftest import make_signal

    signal = make_signal(side="none", model_prob=0.4, polymarket_mid=0.4, edge=-0.03)
    diagnostics = SimpleNamespace(
        signal=signal,
        match=MatchRequest(
            home_team="Bristol City FC",
            away_team="Swansea City AFC",
            polymarket_slug="elc-bri-swa-2026-12-05",
        ),
        markets={"home": make_market(0.4)},
        mode="simulate",
    )
    monkeypatch.setattr(loop_mod, "_precheck", lambda *a, **k: None)
    monkeypatch.setattr(loop_mod, "_run_match", lambda *a, **k: (signal, diagnostics))
    monkeypatch.setattr(loop_mod, "write_signal", lambda *a, **k: None)
    monkeypatch.setattr(loop_mod, "write_diagnostics", lambda *a, **k: None)
    monkeypatch.setattr(loop_mod, "append_market_snapshot", lambda *a, **k: None)
    calls: list[tuple] = []
    monkeypatch.setattr(loop_mod, "_record_live_intent", lambda *a, **k: calls.append(a))

    match = UpcomingMatch(
        "Bristol City FC", "Swansea City AFC", "elc-bri-swa-2026-12-05",
        datetime.now(tz=UTC) + timedelta(hours=6), "elc",
    )
    stats = loop_mod.LoopStats()
    loop_mod._analyse(settings, tmp_path, stats, match, simulate=True, client=None)

    assert stats.recorded == 0
    assert calls == []

# ---------------------------------------------------------------------------
# Live mode with a mocked CLOB client (no network, no key, no real credentials)
# ---------------------------------------------------------------------------

# Ryan's PolymarketBot wallet (public address): the funding wallet. The signer
# wallet holds no cash, so every live order is funded from here.
FUNDER = "0x8d6c30d1FFbe79baAEc8B65c79164B822965C143"


class FakeClobClient:
    """Stand-in for py-clob-client-v2's ClobClient: records placements in memory."""

    def __init__(self, min_order_size: str = "5") -> None:
        self.posted: list = []
        self.posted_options: list = []
        self.orders: dict[str, dict] = {}
        self.cancelled: list[str] = []
        self.books: dict[str, dict] = {}
        self.book_min_size = min_order_size
        self._next = 1

    def set_book(self, token_id: str, ask_price: float, ask_size: str = "1000") -> None:
        self.books[token_id] = {
            "asks": [{"price": str(ask_price), "size": ask_size}],
            "bids": [{"price": str(round(ask_price - 0.01, 2)), "size": ask_size}],
            "min_order_size": self.book_min_size,
        }

    def create_and_post_order(self, order_args, options=None):
        self.posted.append(order_args)
        self.posted_options.append(options)
        order_id = f"fake-order-{self._next}"
        self._next += 1
        self.orders[order_id] = {
            "id": order_id,
            "status": "live",
            "size_matched": "0",
            "original_size": str(order_args.size),
            "price": str(order_args.price),
        }
        return {"orderID": order_id, "status": "live"}

    def cancel_order(self, payload):
        # Real client takes an OrderPayload (py-clob-client-v2); accept a
        # bare id too so older call sites keep working in tests.
        order_id = getattr(payload, "orderID", payload)
        self.cancelled.append(order_id)
        if order_id in self.orders:
            self.orders[order_id]["status"] = "cancelled"
        return {"orderID": order_id, "status": "cancelled"}

    def get_order(self, order_id):
        return dict(self.orders[order_id])

    def get_order_book(self, token_id):
        return dict(
            self.books.get(
                token_id,
                {
                    "asks": [{"price": "0.42", "size": "1000"}],
                    "bids": [{"price": "0.41", "size": "1000"}],
                    "min_order_size": self.book_min_size,
                },
            )
        )


def _live_trader(tmp_path: Path, fake: FakeClobClient, **overrides) -> LiveTrader:
    fields: dict = {
        "mode": "live",
        "funder": FUNDER,
        "starting_cash_usdc": 19.04,
    }
    fields.update(overrides)
    cfg = LiveCfg(**fields)
    return LiveTrader(cfg, tmp_path, client_factory=lambda: fake)


def _write_row(tmp_path: Path, **fields) -> dict:
    row = {
        "slug": "x",
        "match": "X vs Y",
        "side": "home",
        "token_id": "1",
        "limit_price": 0.42,
        "size_usdc": 4.2,
        "shares": 10.0,
        "model_prob": 0.45,
        "edge": 0.03,
        "confidence": "low",
        "made_at": "2026-12-06T00:00:00+00:00",
        "mode": "live",
        "open_exposure_usdc": 0.0,
        "note": "",
    }
    row.update(fields)
    path = tmp_path / LIVE_ORDERS_NAME
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    return row


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(tz=UTC).isoformat()


def test_live_mode_places_order_once_with_correct_args(tmp_path: Path, settings) -> None:
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    intent = trader.on_signal(
        _prediction(), make_market(0.42, ask_size=2500.0), token_id="12345"
    )
    assert intent is not None
    assert intent.mode == "live"
    assert intent.order_id == "fake-order-1"
    assert intent.order_status == "live"
    assert intent.placed_at is not None
    assert intent.blocked_reason is None
    assert intent.cash_available_usdc == pytest.approx(19.04)
    assert len(fake.posted) == 1
    placed = fake.posted[0]
    assert placed.token_id == "12345"
    assert placed.price == 0.42
    # OrderArgs.size is SHARES, not USDC: a fixed 10-share order at 0.42
    # costs 10 x 0.42 = $4.20.
    assert placed.size == 10.0
    assert placed.side == "BUY"
    assert placed.price * placed.size == pytest.approx(4.2, rel=1e-3)
    # neg_risk=None: the v2 client asks CLOB /neg-risk for the token
    # (cached) instead of the trader assuming. Hardcoding False signed
    # neg-risk soccer markets against the wrong exchange and the server
    # rejected every sandbox soccer order with "invalid POLY_1271
    # signature" (#108 Napoli, 2026-12-08).
    assert len(fake.posted_options) == 1
    assert fake.posted_options[0].neg_risk is None
    assert fake.posted_options[0].version == 2
    rows = _read_intents(tmp_path)
    assert len(rows) == 1
    assert rows[0]["order_id"] == "fake-order-1"


def test_ten_shares_costs_3_90_at_0_39(tmp_path: Path, settings) -> None:
    """The handoff example: entry 0.39 -> 10 shares, $3.90 per order."""
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    intent = trader.on_signal(
        _prediction(entry_price=0.39), make_market(0.39, ask_size=2500.0),
        token_id="12345",
    )
    assert intent is not None
    assert intent.shares == 10.0
    assert intent.size_usdc == pytest.approx(3.9, rel=1e-3)
    assert len(fake.posted) == 1
    assert fake.posted[0].size == 10.0
    assert fake.posted[0].price * fake.posted[0].size == pytest.approx(3.9, rel=1e-3)


def test_live_mode_below_daily_loss_cap_places(tmp_path: Path, settings) -> None:
    # Three $4.20 losses today (10 shares lost at 0.42): realised -$12.60,
    # above the -$20 cap, so the next order is allowed. Cash is topped up
    # for this test so the cash rail does not bind first.
    now = _now_iso()
    preds = [
        _prediction(slug=f"loss-{i}", settled_at=now, outcome="away",
                    entry_price=0.42, made_at=now)
        for i in range(3)
    ]
    save_predictions(tmp_path / PREDICTIONS_NAME, preds)
    for i in range(3):
        _write_row(tmp_path, slug=f"loss-{i}", order_id=f"fake-order-{i + 1}",
                   order_status="matched", realized_pnl_usdc=-4.2)
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake, starting_cash_usdc=100.0)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.order_id is not None
    assert len(fake.posted) == 1


def test_live_mode_daily_loss_cap_blocks(tmp_path: Path, settings) -> None:
    # Five $4.20 losses settled today (CST): realised -$21.00, past the cap.
    # (Four losses would be only -$16.80, under the -$20 cap.)
    now = _now_iso()
    preds = [
        _prediction(slug=f"loss-{i}", settled_at=now, outcome="away",
                    entry_price=0.42, made_at=now)
        for i in range(5)
    ]
    save_predictions(tmp_path / PREDICTIONS_NAME, preds)
    for i in range(5):
        _write_row(tmp_path, slug=f"loss-{i}", order_id=f"fake-order-{i + 1}",
                   order_status="matched", realized_pnl_usdc=-4.2)
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.order_id is None
    assert intent.blocked_reason == "daily_loss_cap"
    assert fake.posted == []


def test_live_mode_exposure_cap_blocks(tmp_path: Path, settings) -> None:
    # Ten open $5 orders (10 shares at 0.50): $50 exposure + $5 would
    # exceed the $50 cap. Cash is topped up for this test so the exposure
    # rail (not cash) binds.
    for i in range(10):
        _write_row(tmp_path, slug=f"open-{i}", order_id=f"fake-order-{i + 1}",
                   order_status="live", limit_price=0.50, size_usdc=5.0)
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake, starting_cash_usdc=100.0)
    intent = trader.on_signal(
        _prediction(entry_price=0.50), make_market(0.50), token_id="12345"
    )
    assert intent is not None
    assert intent.order_id is None
    assert intent.blocked_reason == "exposure_cap"
    assert fake.posted == []


def test_live_mode_at_exposure_cap_boundary_places(tmp_path: Path, settings) -> None:
    # Nine open $5 orders (10 shares at 0.50): $45 + $5 = $50, exactly at
    # the cap, is allowed.
    for i in range(9):
        _write_row(tmp_path, slug=f"open-{i}", order_id=f"fake-order-{i + 1}",
                   order_status="live", limit_price=0.50, size_usdc=5.0)
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake, starting_cash_usdc=100.0)
    intent = trader.on_signal(
        _prediction(entry_price=0.50), make_market(0.50), token_id="12345"
    )
    assert intent is not None
    assert intent.order_id is not None
    assert len(fake.posted) == 1


def test_live_mode_idempotent_second_call_places_nothing(tmp_path: Path, settings) -> None:
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    first = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert first is not None
    assert first.order_id == "fake-order-1"
    second = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert second is not None
    assert second.order_id is None
    assert second.blocked_reason == "duplicate_order"
    assert "fake-order-1" in second.note
    assert len(fake.posted) == 1
    rows = _read_intents(tmp_path)
    assert len([row for row in rows if row.get("order_id")]) == 1


def test_live_mode_never_places_for_log_only_slug(tmp_path: Path, settings) -> None:
    # A slug already recorded log-only (#99-#104 era) is never ordered live.
    _write_row(tmp_path, slug="cdr-zar-bur-2026-12-03", mode="log_only",
               order_id=None)
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.order_id is None
    assert intent.blocked_reason == "already_log_only"
    assert fake.posted == []


def test_live_mode_min_order_size_from_book(tmp_path: Path, settings) -> None:
    # The book says this market needs 20 shares minimum: 10 shares is blocked.
    strict = FakeClobClient(min_order_size="20")
    trader = _live_trader(tmp_path, strict)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.order_id is None
    assert intent.blocked_reason == "min_order_size"
    assert strict.posted == []
    # A 5-share minimum lets the same order through (different slug: the
    # first attempt left a blocked row, which must not block a new signal).
    loose = FakeClobClient(min_order_size="5")
    trader2 = _live_trader(tmp_path, loose)
    intent2 = trader2.on_signal(
        _prediction(slug="other-match"), make_market(0.42), token_id="12345"
    )
    assert intent2 is not None
    assert intent2.order_id is not None
    assert len(loose.posted) == 1


def test_live_mode_insufficient_cash_blocks(tmp_path: Path, settings) -> None:
    # $19.04 starting cash with four open $4.20 orders (10 shares at 0.42):
    # $2.24 left < the $4.20 next order.
    for i in range(4):
        _write_row(tmp_path, slug=f"open-{i}", order_id=f"fake-order-{i + 1}",
                   order_status="live")
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.order_id is None
    assert intent.blocked_reason == "insufficient_cash"
    assert intent.cash_available_usdc == pytest.approx(2.24)
    assert fake.posted == []


def test_live_mode_settled_win_replenishes_cash(tmp_path: Path, settings) -> None:
    # One settled win (+$5.80: 10 shares won at 0.42) plus three open
    # $4.20 orders: cash is 19.04 + 5.80 - 12.60 = 12.24, enough for the
    # next $4.20 order.
    now = _now_iso()
    won = _prediction(slug="win-match", settled_at=now, outcome="home",
                      entry_price=0.42, made_at=now)
    save_predictions(tmp_path / PREDICTIONS_NAME, [won])
    _write_row(tmp_path, slug="win-match", order_id="fake-order-1",
               order_status="matched", realized_pnl_usdc=5.8)
    for i in range(3):
        _write_row(tmp_path, slug=f"open-{i}", order_id=f"fake-order-{i + 2}",
                   order_status="live")
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    assert trader.cash_available_usdc() == pytest.approx(12.24, rel=1e-3)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.order_id is not None
    assert len(fake.posted) == 1


def test_live_mode_cash_available_recorded_on_row(tmp_path: Path, settings) -> None:
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    first = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert first is not None
    assert first.cash_available_usdc == pytest.approx(19.04)
    second = trader.on_signal(
        _prediction(slug="other-match"), make_market(0.42), token_id="12345"
    )
    assert second is not None
    assert second.order_id is not None
    # Pre-append snapshot: one $4.20 order is now open, so $14.84 is left.
    assert second.cash_available_usdc == pytest.approx(14.84)


def test_funder_cash_usdc_returns_api_balance(tmp_path: Path, settings) -> None:
    # The funder is a deposit wallet (sig_type 3): the balance call returns
    # the raw 6-decimal balance; 24467702 == $24.4677, which the UI rounds
    # to $24.47 (verified 2026-12-07).
    fake = FakeClobClient()
    fake.get_balance_allowance = lambda params=None: {"balance": "24467702"}
    trader = _live_trader(tmp_path, fake)
    assert trader.funder_cash_usdc() == pytest.approx(24.4677)


def test_get_client_signs_orders_with_order_signature_type(
    tmp_path: Path, monkeypatch
) -> None:
    """_get_client passes order_signature_type (3, POLY_1271) to the v2
    ClobClient, with the funder, so deposit-wallet orders sign via
    ERC-7739 nested TypedDataSign.

    V2 migration (2026-12-07, Ryan approved): v1's py-order-utils enum
    had NO 3 for signing, so sig 3 was rejected client-side ("Invalid
    order inputs", #106) and the fix used 1 — but v1 itself was then
    rejected server-side ("invalid order version", CLOB V2, #107). In v2
    the split is gone: order signing AND the balance read both use 3.
    """
    monkeypatch.setenv("SSP_SIGNING_KEY", "0x" + "11" * 32)
    monkeypatch.setenv("CLOB_API_KEY", "key")
    monkeypatch.setenv("CLOB_API_SECRET", "secret")
    monkeypatch.setenv("CLOB_API_PASSPHRASE", "pass")
    captured: dict = {}

    class CapturingClient:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("py_clob_client_v2.client.ClobClient", CapturingClient)
    cfg = LiveCfg(mode="live", funder=FUNDER, starting_cash_usdc=19.04)
    trader = LiveTrader(cfg, tmp_path)
    trader._get_client()
    assert captured["signature_type"] == 3
    assert captured["signature_type"] == cfg.signature_type
    assert captured["signature_type"] == cfg.order_signature_type
    assert captured["funder"] == FUNDER
    assert captured["chain_id"] == 137


def test_v2_order_builds_for_deposit_wallet_offline() -> None:
    """The v2 client builds + signs a POLY_1271 order for the deposit
    wallet, offline, with a dummy key — the gate proof for the V2
    migration (2026-12-07).

    The Aug 2026 report (py-clob-client-v2 issue #111, v1.1.0) claimed
    the Python v2 client could not produce the ERC-7739 nested
    TypedDataSign wrapping a deposit wallet needs. 1.2.2 does:
    _build_poly_1271_order_signature returns the inner EOA signature
    plus the app domain separator, contents hash, contents type and
    length. No network, no real order (dummy key, never placed).
    """
    from py_clob_client_v2.clob_types import CreateOrderOptions, OrderArgsV2
    from py_clob_client_v2.order_builder.builder import OrderBuilder
    from py_clob_client_v2.order_utils import SignatureTypeV2
    from py_clob_client_v2.signer import Signer

    signer = Signer("0x" + "11" * 32, 137)
    builder = OrderBuilder(
        signer=signer, signature_type=SignatureTypeV2.POLY_1271, funder=FUNDER
    )
    signed = builder.build_order(
        OrderArgsV2(
            token_id="1283841054499464517589035832742555117800886026871448616058709777854826020864",
            price=0.42,
            size=10.0,
            side="BUY",
        ),
        CreateOrderOptions(tick_size="0.01", neg_risk=False),
        version=2,
    )
    assert signed.maker == FUNDER
    assert signed.signer == FUNDER
    assert int(signed.signatureType) == 3
    assert signed.timestamp  # V2: timestamp (ms), not nonce
    assert not hasattr(signed, "nonce")
    assert not hasattr(signed, "feeRateBps")
    assert not hasattr(signed, "taker")
    # ERC-7739 nested signature: inner sig + domain separator + contents
    # hash + contents type + length — far longer than a plain 65-byte sig.
    assert signed.signature.startswith("0x")
    assert len(signed.signature) > 200


def test_neg_risk_selects_neg_risk_exchange_v2(monkeypatch) -> None:
    """The EIP-712 domain binds the exchange: a neg-risk market order
    must be signed against neg_risk_exchange_v2, a standard market
    against exchange_v2.

    Regression for #108 Napoli (2026-12-08): the trader hardcoded
    neg_risk=False, so the neg-risk Napoli order was signed against
    exchange_v2 and the server rejected it with "invalid POLY_1271
    signature: signature does not match order hash". The NBA moneyline
    fills worked only because those markets are neg-risk False.
    Fixtures are the real tokens: Napoli Yes (Gamma negRisk True) and
    Warriors moneyline (Gamma negRisk False). Offline build only —
    dummy key, nothing is placed.
    """
    from py_clob_client_v2.clob_types import CreateOrderOptions, OrderArgsV2
    from py_clob_client_v2.config import get_contract_config
    from py_clob_client_v2.order_builder import builder as builder_mod
    from py_clob_client_v2.order_builder.builder import OrderBuilder
    from py_clob_client_v2.order_utils import SignatureTypeV2
    from py_clob_client_v2.signer import Signer

    cfg = get_contract_config(137)
    seen: dict = {}
    real_builder_cls = builder_mod.ExchangeOrderBuilderV2

    class CapturingBuilder(real_builder_cls):
        def __init__(self, contract_address, *args, **kwargs):
            seen["contract_address"] = contract_address
            super().__init__(contract_address, *args, **kwargs)

    monkeypatch.setattr(
        builder_mod, "ExchangeOrderBuilderV2", CapturingBuilder
    )
    signer = Signer("0x" + "11" * 32, 137)
    order_builder = OrderBuilder(
        signer=signer, signature_type=SignatureTypeV2.POLY_1271, funder=FUNDER
    )

    # Napoli Yes: neg-risk True -> neg_risk_exchange_v2.
    order_builder.build_order(
        OrderArgsV2(
            token_id="110848347047146123701544169251173861706616596085119039792630291544452781360287",
            price=0.53,
            size=10.0,
            side="BUY",
        ),
        CreateOrderOptions(tick_size="0.01", neg_risk=True),
        version=2,
    )
    assert seen["contract_address"] == cfg.neg_risk_exchange_v2

    # Warriors moneyline: neg-risk False -> exchange_v2.
    order_builder.build_order(
        OrderArgsV2(
            token_id="67046925213573070770122668701901970444652140442452768676064670841232776877037",
            price=0.59,
            size=5.0,
            side="BUY",
        ),
        CreateOrderOptions(tick_size="0.01", neg_risk=False),
        version=2,
    )
    assert seen["contract_address"] == cfg.exchange_v2


def test_funder_cash_usdc_uses_signature_type_3(tmp_path: Path, settings) -> None:
    """The balance call passes signature_type 3 (deposit wallet).

    In v2 the split is gone: order signing and the balance read both use
    3 (POLY_1271). Regression for #106 (the v1 balance read needed 3
    while v1 signing could not use it).
    """
    seen: dict = {}
    fake = FakeClobClient()

    def _bal(params=None):
        seen["signature_type"] = getattr(params, "signature_type", None)
        return {"balance": "24467702"}

    fake.get_balance_allowance = _bal
    trader = _live_trader(tmp_path, fake)
    assert trader.funder_cash_usdc() == pytest.approx(24.4677)
    assert seen["signature_type"] == 3


def test_funder_cash_usdc_none_when_client_has_no_balance_method(
    tmp_path: Path, settings
) -> None:
    # Plain fakes have no balance read: None, so the caller falls back to
    # the local ledger instead of a wrong number.
    fake = FakeClobClient()
    trader = _live_trader(tmp_path, fake)
    assert trader.funder_cash_usdc() is None
    assert trader.cash_available_usdc() == pytest.approx(19.04)


def test_funder_cash_usdc_none_when_balance_call_fails(
    tmp_path: Path, settings
) -> None:
    fake = FakeClobClient()

    def _boom(params=None):
        raise RuntimeError("CLOB down")

    fake.get_balance_allowance = _boom
    trader = _live_trader(tmp_path, fake)
    assert trader.funder_cash_usdc() is None
    assert trader.cash_available_usdc() == pytest.approx(19.04)


def test_cash_available_prefers_live_funder_cash(tmp_path: Path, settings) -> None:
    # When the live read works, it wins over the ledger (the ledger cannot
    # see browser-placed orders): ledger says 19.04, live says 24.4677.
    fake = FakeClobClient()
    fake.get_balance_allowance = lambda params=None: {"balance": "24467702"}
    trader = _live_trader(tmp_path, fake)
    assert trader.cash_available_usdc() == pytest.approx(24.4677)


def test_funder_cash_usdc_none_in_log_only_mode(tmp_path: Path, settings) -> None:
    # Log-only must never build a live client or touch CLOB auth.
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    assert trader.funder_cash_usdc() is None


def test_live_mode_missing_funder_refuses(tmp_path: Path, settings) -> None:
    # model_copy bypasses the LiveCfg validator, so the trader must refuse
    # a live config without a funder on its own.
    cfg = settings.live.model_copy(update={"mode": "live", "funder": None})
    fake = FakeClobClient()
    trader = LiveTrader(cfg, tmp_path, client_factory=lambda: fake)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.order_id is None
    assert intent.blocked_reason == "missing_funder"
    assert fake.posted == []


def test_live_cfg_requires_funder() -> None:
    with pytest.raises(ValueError, match="live.funder"):
        LiveCfg(mode="live")
    assert LiveCfg(mode="live", funder=FUNDER).funder == FUNDER
    assert LiveCfg().funder is None  # log-only needs no funder


def test_reconcile_updates_status_and_realized_pnl(tmp_path: Path, settings) -> None:
    now = _now_iso()
    won = _prediction(slug="win-match", settled_at=now, outcome="home",
                      entry_price=0.42, made_at=now)
    save_predictions(tmp_path / PREDICTIONS_NAME, [won])
    _write_row(tmp_path, slug="win-match", order_id="fake-order-1",
               order_status="live", limit_price=0.42, shares=10.0)
    fake = FakeClobClient()
    fake.orders["fake-order-1"] = {
        "id": "fake-order-1",
        "status": "matched",
        "size_matched": "10",
        "original_size": "10",
    }
    trader = _live_trader(tmp_path, fake)
    summary = trader.reconcile()
    assert summary["updated"] == 1
    assert summary["errors"] == []
    rows = _read_intents(tmp_path)
    assert rows[0]["order_status"] == "matched"
    assert rows[0]["filled_shares"] == pytest.approx(10.0)
    assert rows[0]["filled_basis"] == "actual"
    assert rows[0]["realized_pnl_usdc"] == pytest.approx(
        10.0 * (1 - 0.42), rel=1e-3
    )


def test_reconcile_assumed_full_fill_when_fill_unknown(tmp_path: Path, settings) -> None:
    # get_order reports a match but no fill size: fall back to a full fill
    # and say so in filled_basis.
    now = _now_iso()
    won = _prediction(slug="win-match", settled_at=now, outcome="home",
                      entry_price=0.42, made_at=now)
    save_predictions(tmp_path / PREDICTIONS_NAME, [won])
    _write_row(tmp_path, slug="win-match", order_id="fake-order-1",
               order_status="live", limit_price=0.42, shares=10.0)
    fake = FakeClobClient()
    fake.orders["fake-order-1"] = {"id": "fake-order-1", "status": "matched"}
    trader = _live_trader(tmp_path, fake)
    summary = trader.reconcile()
    assert summary["updated"] == 1
    rows = _read_intents(tmp_path)
    assert rows[0]["filled_shares"] == pytest.approx(10.0)
    assert rows[0]["filled_basis"] == "assumed_full"
    assert rows[0]["realized_pnl_usdc"] == pytest.approx(
        10.0 * (1 - 0.42), rel=1e-3
    )


def test_log_only_never_builds_client(tmp_path: Path, settings) -> None:
    def boom():
        raise AssertionError("log-only must not build a client")

    trader = LiveTrader(_log_only_cfg(settings), tmp_path, client_factory=boom)
    intent = trader.on_signal(_prediction(), make_market(0.42), token_id="12345")
    assert intent is not None
    assert intent.mode == "log_only"
    assert intent.order_id is None


def test_reconcile_live_orders_noop_in_log_only(tmp_path: Path, settings) -> None:
    """The loop's reconcile hook is a no-op in log-only: no client, no file."""
    import soccer_signal_pipeline.loop as loop_mod

    from types import SimpleNamespace

    log = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    loop_mod._reconcile_live_orders(settings, tmp_path, log)
    assert not (tmp_path / LIVE_ORDERS_NAME).exists()


def test_ensure_socks_tunnel_ok_when_port_open() -> None:
    """Healthy tunnel: a listening SOCKS port returns immediately, no script."""
    import socket

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        port = srv.getsockname()[1]
        _ensure_socks_tunnel(f"socks5://127.0.0.1:{port}")
    finally:
        srv.close()


def test_ensure_socks_tunnel_raises_when_down_and_no_script(tmp_path: Path) -> None:
    """Dead tunnel + no supervisor script: loud refusal, never a silent pass."""
    with pytest.raises(LiveCredentialsMissing) as excinfo:
        _ensure_socks_tunnel(
            "socks5://127.0.0.1:1", script=tmp_path / "nope.sh"
        )
    assert excinfo.value.reason == "socks_tunnel_down"


def test_ensure_socks_tunnel_runs_script_once_when_down(tmp_path: Path) -> None:
    """Dead tunnel: the supervisor script is invoked once; if the port stays
    down afterwards, it still refuses loudly."""
    marker = tmp_path / "script_ran"
    script = tmp_path / "fake_tunnel.sh"
    script.write_text(f"#!/bin/bash\ntouch {marker}\nexit 0\n")
    script.chmod(0o755)
    with pytest.raises(LiveCredentialsMissing) as excinfo:
        _ensure_socks_tunnel("socks5://127.0.0.1:1", script=script)
    assert excinfo.value.reason == "socks_tunnel_down"
    assert marker.exists()


# ---------------------------------------------------------------------------
# V2-market routing: position_id / Exchange V3 (2026-12-08 Celtics fix)
# ---------------------------------------------------------------------------

# Celtics vs Hawks (NBA, market 7625142, created 2026-12-06): a Polymarket
# V2 market — Gamma version "v2", clobTokenIds == positionIds. The home
# asset below is the real Celtics position id from the Dec 8 root-cause
# probe (/tmp/nba_sig_rootcause.md).
CELTICS_POSITION_ID = "621235203309740459932991957388947120811228304931791657858166675588062904320"
# Warriors vs Pelicans (V1/CTF market): the plain token id, for reference.
WARRIORS_TOKEN_ID = "67046925213573070770122668701901970444652140442452768676064670841232776877037"
# EIP-712 domain separators observed offline 2026-12-08 (see
# /tmp/nba_v3_proof.py): the separator binds the exchange contract, so a
# V2-signed order for a V3 market fails server-side as "signature does
# not match order hash".
EXCHANGE_V2_DOMAIN_SEPARATOR = "3264e159346253e26a64e00b69032db0e7d32f94628de3e6eecb50304d7af3d2"
EXCHANGE_V3_DOMAIN_SEPARATOR = "466c63910185bbd55e8679264200c4e0abdcbb0c6264eb3d41d13326022e095b"


class SigningFakeClobClient(FakeClobClient):
    """Fake client that really builds + signs the order offline (dummy key).

    ``create_and_post_order`` runs the order through the real v2
    OrderBuilder — routing resolved exactly as ClobClient.create_order
    does — records the signed order, then returns a fake order id.
    Nothing is posted anywhere. Lets the routing tests assert which
    exchange the order was actually signed for.
    """

    def __init__(self, min_order_size: str = "5") -> None:
        super().__init__(min_order_size)
        self.signed: list = []

    def create_and_post_order(self, order_args, options=None):
        from py_clob_client_v2.clob_types import CreateOrderOptions
        from py_clob_client_v2.order_builder.builder import OrderBuilder
        from py_clob_client_v2.order_builder.helpers import _resolve_order_routing
        from py_clob_client_v2.order_utils import SignatureTypeV2
        from py_clob_client_v2.signer import Signer

        _, version = _resolve_order_routing(
            order_args, getattr(options, "version", None)
        )
        builder = OrderBuilder(
            signer=Signer("0x" + "11" * 32, 137),
            signature_type=SignatureTypeV2.POLY_1271,
            funder=FUNDER,
        )
        signed = builder.build_order(
            order_args,
            CreateOrderOptions(tick_size="0.01", neg_risk=False),
            version=version or 2,
        )
        self.signed.append(signed)
        return super().create_and_post_order(order_args, options)


def _domain_separator_hex(signed) -> str:
    """Domain separator embedded in a POLY_1271 (ERC-7739) signature.

    Layout: 65-byte inner EOA signature, then the 32-byte app domain
    separator, then the contents hash (see ExchangeOrderBuilderV2
    _build_poly_1271_order_signature).
    """
    sig = str(signed.signature)
    assert sig.startswith("0x")
    return sig[2:][130:194]


def _expected_domain_separator(exchange_address: str, version: str) -> str:
    """Domain separator for one exchange contract + domain version.

    Computed from the exchange address the test names, through the same
    EIP-712 formula the builder uses — so the assertion ties the signed
    order to the contract, not to a copied constant.
    """
    from py_clob_client_v2.order_utils.exchange_order_builder_v2 import (
        ExchangeOrderBuilderV2,
    )
    from py_clob_client_v2.signer import Signer

    builder = ExchangeOrderBuilderV2(
        exchange_address,
        137,
        Signer("0x" + "11" * 32, 137),
        domain_version=version,
    )
    return builder.app_domain_separator.hex()


def test_live_mode_v2_market_routes_position_id_to_exchange_v3(
    tmp_path: Path, settings
) -> None:
    """A V2 market (is_position=True) is signed for Exchange V3, not V2.

    Regression for the Celtics NBA market (2026-12-08): the trader built
    OrderArgsV2(token_id=..., version=2) for a V2 market, so the order
    was signed for Exchange V2 and the server rejected it with
    "invalid POLY_1271 signature". With is_position the trader builds
    position_id instead, the client overrides version to 3, and the order
    is signed for Exchange V3 (0xe3333700cA9d93003F00f0F71f8515005F6c00Aa).
    """
    from py_clob_client_v2.config import get_contract_config

    fake = SigningFakeClobClient()
    trader = _live_trader(tmp_path, fake)
    intent = trader.on_signal(
        _prediction(entry_price=0.63), make_market(0.63, ask_size=2500.0),
        token_id=CELTICS_POSITION_ID, is_position=True,
    )
    assert intent is not None
    assert intent.order_id == "fake-order-1"
    assert intent.is_position is True
    assert len(fake.posted) == 1
    placed = fake.posted[0]
    assert placed.position_id == CELTICS_POSITION_ID
    assert placed.token_id is None
    assert placed.price == 0.63
    assert placed.size == 10.0
    assert placed.side == "BUY"
    assert len(fake.signed) == 1
    signed = fake.signed[0]
    assert signed.tokenId == CELTICS_POSITION_ID
    config = get_contract_config(137)
    assert config.exchange_v3 == "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
    assert config.exchange_v2 == "0xE111180000d2663C0091e4f400237545B87B996B"
    v3_sep = _expected_domain_separator(config.exchange_v3, "3")
    v2_sep = _expected_domain_separator(config.exchange_v2, "2")
    # Cross-check the computed separators against the values observed
    # offline on 2026-12-08 with the real client (/tmp/nba_v3_proof.py).
    assert v3_sep == EXCHANGE_V3_DOMAIN_SEPARATOR
    assert v2_sep == EXCHANGE_V2_DOMAIN_SEPARATOR
    assert _domain_separator_hex(signed) == v3_sep
    assert _domain_separator_hex(signed) != v2_sep
    rows = _read_intents(tmp_path)
    assert len(rows) == 1
    assert rows[0]["is_position"] is True


def test_live_mode_v1_market_still_routes_token_id_to_exchange_v2(
    tmp_path: Path, settings
) -> None:
    """A V1 (CTF) market keeps the token_id / Exchange V2 route.

    The default (is_position=False) must not change: the Warriors order
    below is the shape that filled live on 2026-12-08.
    """
    from py_clob_client_v2.config import get_contract_config

    fake = SigningFakeClobClient()
    trader = _live_trader(tmp_path, fake)
    intent = trader.on_signal(
        _prediction(entry_price=0.59), make_market(0.59, ask_size=2500.0),
        token_id=WARRIORS_TOKEN_ID,
    )
    assert intent is not None
    assert intent.order_id == "fake-order-1"
    assert intent.is_position is False
    placed = fake.posted[0]
    assert placed.token_id == WARRIORS_TOKEN_ID
    assert placed.position_id is None
    assert len(fake.signed) == 1
    config = get_contract_config(137)
    v2_sep = _expected_domain_separator(config.exchange_v2, "2")
    v3_sep = _expected_domain_separator(config.exchange_v3, "3")
    assert _domain_separator_hex(fake.signed[0]) == v2_sep
    assert _domain_separator_hex(fake.signed[0]) != v3_sep
    rows = _read_intents(tmp_path)
    assert len(rows) == 1
    assert rows[0]["is_position"] is False


def test_log_only_records_is_position_flag(tmp_path: Path, settings) -> None:
    """Log-only intents carry the routing flag for the future live flip."""
    trader = LiveTrader(_log_only_cfg(settings), tmp_path)
    intent = trader.on_signal(
        _prediction(), make_market(0.42), token_id=CELTICS_POSITION_ID,
        is_position=True,
    )
    assert intent is not None
    assert intent.is_position is True
    assert intent.order_id is None
    assert _read_intents(tmp_path)[0]["is_position"] is True


def test_dead_order_retry_unaffected_by_position_routing(
    tmp_path: Path, settings
) -> None:
    """A dead (INVALID) order does not block a V2-market retry.

    The 2026-12-08 Nets order went INVALID at kickoff and the retry must
    still place — now via the V3 route when the market is V2. And the
    retry is itself idempotent afterwards.
    """
    _write_row(
        tmp_path, slug="cdr-zar-bur-2026-12-03", order_id="fake-order-0",
        order_status="INVALID", token_id=CELTICS_POSITION_ID,
    )
    fake = SigningFakeClobClient()
    trader = _live_trader(tmp_path, fake)
    intent = trader.on_signal(
        _prediction(entry_price=0.63), make_market(0.63, ask_size=2500.0),
        token_id=CELTICS_POSITION_ID, is_position=True,
    )
    assert intent is not None
    assert intent.order_id == "fake-order-1"
    assert intent.blocked_reason is None
    assert fake.posted[0].position_id == CELTICS_POSITION_ID
    assert len(fake.signed) == 1
    second = trader.on_signal(
        _prediction(entry_price=0.63), make_market(0.63, ask_size=2500.0),
        token_id=CELTICS_POSITION_ID, is_position=True,
    )
    assert second is not None
    assert second.order_id is None
    assert second.blocked_reason == "duplicate_order"
    assert len(fake.posted) == 1


# --- Maker-to-market conversion (Ryan 2026-12-10) ---------------------------


def _convert_setup(
    tmp_path: Path,
    *,
    kickoff_minutes: float,
    entry: float = 0.43,
    ask: float = 0.43,
    filled: float = 0.0,
    shares: float = 20.0,
    already_converted: bool = False,
    signal_ask: float | None = None,
    model_prob: float = 0.4875,
    **cfg_overrides: object,
) -> tuple[FakeClobClient, LiveTrader, datetime]:
    """A resting maker row + prediction, ready for convert_due_makers."""
    fake = FakeClobClient()
    fake.set_book("tok-1", ask)
    trader = _live_trader(
        tmp_path, fake, maker_mode=True, starting_cash_usdc=100.0, **cfg_overrides
    )
    now = datetime.now(tz=UTC)
    kickoff = (now + timedelta(minutes=kickoff_minutes)).isoformat()
    save_predictions(
        tmp_path / PREDICTIONS_NAME,
        [_prediction(slug="x", entry_price=entry, model_prob=model_prob, kickoff=kickoff)],
    )
    fake.orders["fake-order-0"] = {
        "id": "fake-order-0",
        "status": "live",
        "size_matched": str(filled),
        "original_size": str(shares),
        "price": "0.42",
    }
    fields: dict = {
        "slug": "x",
        "token_id": "tok-1",
        "order_id": "fake-order-0",
        "order_status": "live",
        "limit_price": 0.42,
        "size_usdc": shares * 0.42,
        "shares": shares,
        "filled_shares": filled,
        "ask_at_signal": entry if signal_ask is None else signal_ask,
        "model_prob": model_prob,
    }
    if already_converted:
        fields["converted_from_order_id"] = "fake-order-older"
    _write_row(tmp_path, **fields)
    return fake, trader, now


def test_convert_due_maker_within_window(tmp_path: Path) -> None:
    """Unfilled 20 min before kickoff: cancel + re-buy the remainder at the ask."""
    fake, trader, now = _convert_setup(tmp_path, kickoff_minutes=20)
    summary = trader.convert_due_makers(now=now)
    assert summary["converted"] == 1
    assert summary["errors"] == []
    assert fake.cancelled == ["fake-order-0"]
    assert len(fake.posted) == 1
    args = fake.posted[0]
    assert float(args.price) == pytest.approx(0.43)
    assert float(args.size) == pytest.approx(20.0)
    assert args.token_id == "tok-1"
    rows = _read_intents(tmp_path)
    assert len(rows) == 1
    assert rows[0]["order_id"] == "fake-order-1"
    assert rows[0]["converted_from_order_id"] == "fake-order-0"
    assert rows[0]["limit_price"] == pytest.approx(0.43)
    # Conversion fill unknown until reconciliation; never freeze the
    # pre-convert fill (0) as the total, or settlement writes pnl 0.
    assert rows[0]["filled_shares"] is None
    assert rows[0]["pre_convert_filled"] == pytest.approx(0.0)
    assert "converted to market" in rows[0]["note"]
    # Idempotent: a converted row is never converted again.
    assert trader.convert_due_makers(now=now)["converted"] == 0
    assert len(fake.posted) == 1


def test_convert_partial_fill_converts_only_remainder(tmp_path: Path) -> None:
    fake, trader, now = _convert_setup(tmp_path, kickoff_minutes=20, filled=12.0)
    summary = trader.convert_due_makers(now=now)
    assert summary["converted"] == 1
    assert len(fake.posted) == 1
    assert float(fake.posted[0].size) == pytest.approx(8.0)
    assert float(fake.posted[0].price) == pytest.approx(0.43)


def test_convert_skipped_outside_window(tmp_path: Path) -> None:
    fake, trader, now = _convert_setup(tmp_path, kickoff_minutes=120)
    assert trader.convert_due_makers(now=now)["converted"] == 0
    assert fake.cancelled == []
    assert fake.posted == []


def test_convert_skipped_after_kickoff(tmp_path: Path) -> None:
    """No in-play buying; resting maker is cancelled at kickoff (2026-12-21)."""
    fake, trader, now = _convert_setup(tmp_path, kickoff_minutes=-10)
    assert trader.convert_due_makers(now=now)["converted"] == 0
    assert fake.cancelled == ["fake-order-0"]
    assert fake.posted == []


def test_convert_skipped_when_ask_above_cap(tmp_path: Path) -> None:
    """Ask 0.46 vs signal ask 0.43 + $0.01 hard cap: leave resting."""
    fake, trader, now = _convert_setup(tmp_path, kickoff_minutes=20, ask=0.46)
    summary = trader.convert_due_makers(now=now)
    assert summary["converted"] == 0
    assert fake.cancelled == []
    assert fake.posted == []
    assert len(summary["skipped"]) == 1
    assert "convert_ask_above_hard_cap" in summary["skipped"][0]
    assert _read_intents(tmp_path)[0]["convert_blocked_reason"] == "convert_ask_above_hard_cap"


def test_convert_hard_cap_uses_signal_ask_not_entry(tmp_path: Path) -> None:
    """Entry 0.45 would allow 0.45 under old logic; signal ask 0.43 caps at 0.44."""
    fake, trader, now = _convert_setup(
        tmp_path, kickoff_minutes=20, entry=0.45, signal_ask=0.43, ask=0.45
    )
    summary = trader.convert_due_makers(now=now)
    assert summary["converted"] == 0
    assert fake.cancelled == [] and fake.posted == []
    assert "convert_ask_above_hard_cap" in summary["skipped"][0]


def test_convert_skipped_when_no_remaining_edge(tmp_path: Path) -> None:
    """Ask within cap but model_prob == ask: conversion would spend all edge."""
    fake, trader, now = _convert_setup(
        tmp_path, kickoff_minutes=20, entry=0.43, signal_ask=0.43,
        ask=0.44, model_prob=0.44,
    )
    summary = trader.convert_due_makers(now=now)
    assert summary["converted"] == 0
    assert fake.cancelled == [] and fake.posted == []
    assert "convert_no_remaining_edge" in summary["skipped"][0]
    assert _read_intents(tmp_path)[0]["convert_blocked_reason"] == "convert_no_remaining_edge"


def test_convert_reverse_trial_override_preserves_entry_cap(tmp_path: Path) -> None:
    """Reverse-away opt-out keeps entry+0.02 and does not add remaining-edge gate."""
    fake, trader, now = _convert_setup(
        tmp_path, kickoff_minutes=20, entry=0.43, signal_ask=0.43,
        ask=0.45, model_prob=0.44,
        convert_price_cap_usdc=0.02,
        convert_cap_basis="entry",
        convert_require_positive_remaining_edge=False,
    )
    summary = trader.convert_due_makers(now=now)
    assert summary["converted"] == 1
    assert float(fake.posted[0].price) == pytest.approx(0.45)


def test_convert_skipped_when_already_converted(tmp_path: Path) -> None:
    fake, trader, now = _convert_setup(
        tmp_path, kickoff_minutes=20, already_converted=True
    )
    assert trader.convert_due_makers(now=now)["converted"] == 0
    assert fake.cancelled == []
    assert fake.posted == []


def test_convert_never_in_log_only_or_maker_off(tmp_path: Path) -> None:
    fake = FakeClobClient()
    fake.set_book("tok-1", 0.43)
    now = datetime.now(tz=UTC)
    kickoff = (now + timedelta(minutes=20)).isoformat()
    save_predictions(
        tmp_path / PREDICTIONS_NAME,
        [_prediction(slug="x", entry_price=0.43, kickoff=kickoff)],
    )
    fake.orders["fake-order-0"] = {
        "id": "fake-order-0",
        "status": "live",
        "size_matched": "0",
        "original_size": "20",
        "price": "0.42",
    }
    _write_row(
        tmp_path, slug="x", token_id="tok-1", order_id="fake-order-0",
        order_status="live", limit_price=0.42, size_usdc=8.4, shares=20.0,
    )
    log_only = LiveTrader(
        LiveCfg(mode="log_only", funder=FUNDER, starting_cash_usdc=100.0, maker_mode=True),
        tmp_path, client_factory=lambda: fake,
    )
    assert log_only.convert_due_makers(now=now)["converted"] == 0
    maker_off = LiveTrader(
        LiveCfg(mode="live", funder=FUNDER, starting_cash_usdc=100.0, maker_mode=False),
        tmp_path, client_factory=lambda: fake,
    )
    assert maker_off.convert_due_makers(now=now)["converted"] == 0
    assert fake.cancelled == []
    assert fake.posted == []


def test_max_order_usdc_caps_tiered_shares(tmp_path: Path, settings) -> None:
    """$7 cap: tiered 40 shares @0.35 maker becomes 18 (7/(0.35+0.02))."""
    cfg = settings.live.model_copy(update={"mode": "log_only", "tiered_sizing": True})
    trader = LiveTrader(cfg, tmp_path)
    snapshot = make_market(0.36, ask_size=5000.0)
    intent = trader.on_signal(
        _prediction(entry_price=0.36, edge=0.0675, confidence="medium"),
        snapshot,
        token_id="12345",
    )
    assert intent is not None
    assert intent.shares == 18.0
    assert intent.size_usdc <= 7.0


def _hedge_setup(tmp_path: Path, **opposite_fields):
    """Reverse-away line dir + NBA main line holding the opposite side."""
    main_dir = tmp_path / "signals_nba"
    away_dir = tmp_path / "signals_nba_away_shadow"
    main_dir.mkdir()
    away_dir.mkdir()
    row = {
        "slug": "nba-mia-dal-2026-12-29", "match": "Heat vs Mavericks",
        "side": "home", "token_id": "home-token", "order_id": "main-1",
        "order_status": "matched", "filled_shares": 5.0,
        "realized_pnl_usdc": None,
    }
    row.update(opposite_fields)
    (main_dir / LIVE_ORDERS_NAME).write_text(json.dumps(row) + "\n")
    fake = FakeClobClient()
    trader = _live_trader(away_dir, fake)
    pred = _prediction(
        slug="nba-mia-dal-2026-12-29", match="Heat vs Mavericks",
        side="away", entry_price=0.54, edge=0.06)
    return fake, trader, pred


def test_opposite_side_hedge_blocked(tmp_path: Path) -> None:
    """User 2026-12-30: later line on the opposite side stands down."""
    fake, trader, pred = _hedge_setup(tmp_path)
    intent = trader.on_signal(pred, make_market(0.54), token_id="away-token")
    assert intent is not None
    assert intent.order_id is None
    assert intent.blocked_reason == "cross_line_opposite_hedge"
    assert fake.posted == []


def test_opposite_side_dead_unfilled_does_not_block(tmp_path: Path) -> None:
    fake, trader, pred = _hedge_setup(
        tmp_path, order_status="canceled", filled_shares=0.0)
    intent = trader.on_signal(pred, make_market(0.54), token_id="away-token")
    assert intent is not None
    assert intent.blocked_reason != "cross_line_opposite_hedge"
    assert len(fake.posted) == 1


def test_opposite_side_dead_but_filled_still_blocks(tmp_path: Path) -> None:
    """Canceled makers can have filled; that exposure still hedges."""
    fake, trader, pred = _hedge_setup(
        tmp_path, order_status="canceled", filled_shares=5.0)
    intent = trader.on_signal(pred, make_market(0.54), token_id="away-token")
    assert intent is not None
    assert intent.blocked_reason == "cross_line_opposite_hedge"
    assert fake.posted == []
