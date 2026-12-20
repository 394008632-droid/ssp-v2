"""Data API v2 wallet polling: per-wallet cursor, dedupe, backoff."""
import wallet_watch as ww

ADDR_A = "0xe188937db643232f8056e608ebbcb76c6c8ea504"   # tmills-149
ADDR_B = "0xf2f66c6ed29409218707967fbc50bca2c7437697"   # 0xf2f66c


def _row(tx, ts, token="tok1", side="BUY", size=124, price=0.02):
    return {"transaction_hash": tx, "token_id": token, "side": side,
            "size": size, "price": price, "timestamp": ts,
            "title": "Titans Total Touchdowns: O/U 2.5",
            "outcome": "Under", "slug": "nfl-ind-ten-team-tds"}


def test_dedupe_key_and_audit_lag():
    key = ww.dedupe_key(_row("0x1", 1000))
    assert key == "0x1|tok1|BUY|124|0.02"
    # Same fill, different tx = different key; price/size normalized.
    assert ww.dedupe_key(_row("0x2", 1000)) != key
    assert ww.dedupe_key(_row("0x1", 9999, size=124.0)) == key
    assert ww.audit_lag_s(1060.0, 1000.0) == 60.0


def test_backoff_exponential_capped():
    assert ww.backoff_delay(0) == 0
    assert ww.backoff_delay(1) == 60
    assert ww.backoff_delay(2) == 120
    assert ww.backoff_delay(3) == 240
    assert ww.backoff_delay(99) == ww.BACKOFF_MAX_S


def test_first_run_seeds_without_reporting_history():
    poller = ww.WalletPoller()
    rows = [_row("0x1", 1000), _row("0x2", 2000)]
    assert poller.process_rows(ADDR_A, rows, polled_at=2060.0) == []
    st = poller.state[ADDR_A]
    assert st["seeded"] and st["cursor_ts"] == 2000
    # Restart from persisted state: history still not re-reported.
    poller2 = ww.WalletPoller(poller.state)
    assert poller2.process_rows(ADDR_A, rows, polled_at=2120.0) == []
    fresh = poller2.process_rows(
        ADDR_A, rows + [_row("0x3", 2100)], polled_at=2160.0)
    assert len(fresh) == 1
    rec = fresh[0]
    assert rec["source"] == "data_api" and rec["tx_hash"] == "0x3"
    assert rec["trade_ts"] == 2100 and rec["audit_lag_s"] == 60.0
    assert rec["wallet"] == "tmills-149"


def test_per_wallet_cursors_are_independent():
    poller = ww.WalletPoller()
    poller.process_rows(ADDR_A, [_row("0xa1", 5000)], polled_at=5060.0)
    # Wallet B first run seeds on its own history, unaffected by A.
    assert poller.process_rows(ADDR_B, [_row("0xb1", 1000)],
                               polled_at=5060.0) == []
    assert poller.state[ADDR_B]["cursor_ts"] == 1000
    assert poller.state[ADDR_A]["cursor_ts"] == 5000
    # B's next fill reports even though its ts is behind A's cursor.
    fresh = poller.process_rows(
        ADDR_B, [_row("0xb1", 1000), _row("0xb2", 1100)],
        polled_at=5120.0)
    assert [r["tx_hash"] for r in fresh] == ["0xb2"]


def test_rtds_reported_fill_is_deduped_once():
    poller = ww.WalletPoller()
    poller.process_rows(ADDR_A, [_row("0x0", 100)], polled_at=160.0)
    rtds = ww.RtdsDedupe()
    rtds.add("tmills-149", "tok1", "BUY", 124, 0.02, ts=1005.0)
    rows = [_row("0x0", 100), _row("0x1", 1000), _row("0x2", 1010)]
    fresh = poller.process_rows(ADDR_A, rows, polled_at=1060.0,
                                rtds=rtds)
    # First identical fill deduped against RTDS; the repeat is real.
    assert [r["tx_hash"] for r in fresh] == ["0x2"]
    assert poller.state[ADDR_A]["deduped_rtds"] == 1


def test_poll_state_persistence_roundtrip(tmp_path):
    path = str(tmp_path / "wallet_poll_state.json")
    poller = ww.WalletPoller()
    poller.process_rows(ADDR_A, [_row("0x1", 1000)], polled_at=1060.0)
    ww.save_poll_state(poller.state, path)
    loaded = ww.load_poll_state(path)
    assert loaded[ADDR_A]["cursor_ts"] == 1000
    assert loaded[ADDR_A]["seen"] == poller.state[ADDR_A]["seen"]
    assert ww.load_poll_state(str(tmp_path / "missing.json")) == {}


def test_fetch_wallet_activity_ascending_v2():
    seen = {}

    class FakeHttp:
        def get_json(self, url, params=None):
            seen["url"] = url
            seen["params"] = params
            return {"data": [_row("0x2", 2000), _row("0x1", 1000)]}

    rows = ww.fetch_wallet_activity(FakeHttp(), ADDR_A)
    assert [r["timestamp"] for r in rows] == [1000, 2000]
    assert seen["url"].endswith("/v2/activity")
    assert seen["params"] == {"user": ADDR_A, "limit": ww.POLL_LIMIT,
                              "type": "TRADE"}
