from __future__ import annotations

import hashlib
import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Callable

import pytest

from bybit_spot.market_data import MarketDataBridge, fetch_m1_history, normalize_contiguous_bars
from bybit_spot.models import Instrument, Kline, Ticker
from bybit_spot.universe import UniverseBuilder


def instrument(symbol: str, *, quote: str = "USDT", status: str = "Trading") -> Instrument:
    base = symbol[: -len(quote)] if symbol.endswith(quote) else symbol
    return Instrument(
        symbol=symbol,
        base_coin=base,
        quote_coin=quote,
        status=status,
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        max_limit_qty=Decimal("100"),
        max_market_qty=Decimal("50"),
        min_notional=Decimal("5"),
    )


def ticker(symbol: str, change: str, turnover: str, volume: str = "1") -> Ticker:
    return Ticker(
        symbol=symbol,
        change_24h=Decimal(change),
        turnover_24h=Decimal(turnover),
        volume_24h=Decimal(volume),
        last_price=Decimal("100"),
        bid=Decimal("99"),
        ask=Decimal("100"),
    )


def test_universe_is_deduplicated_union_ranked_by_change_and_quote_turnover() -> None:
    symbols = ["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT"]
    rows = [instrument(value) for value in symbols]
    ticks = [
        ticker("AAAUSDT", "0.30", "10", "999999"),
        ticker("BBBUSDT", "0.20", "900", "1"),
        ticker("CCCUSDT", "-0.40", "800", "2"),
        ticker("DDDUSDT", "-0.20", "700", "3"),
    ]
    result = UniverseBuilder(top_gainers=2, top_losers=2, top_volume=1).build(rows, ticks)
    assert [row.instrument.symbol for row in result] == sorted(symbols)
    mapped = {row.instrument.symbol: row for row in result}
    assert mapped["BBBUSDT"].rank_sources == {"gainer", "turnover"}
    assert "turnover" not in mapped["AAAUSDT"].rank_sources  # raw base volume is ignored
    assert all(row.ticker.volume_24h > 0 and row.ticker.turnover_24h > 0 for row in result)


def test_universe_filters_quote_status_exclusions_and_missing_ticker() -> None:
    rows = [
        instrument("AAAUSDT"),
        instrument("BBBUSD", quote="USD"),
        instrument("CCCUSDT", status="PreLaunch"),
        instrument("DDDUSDT"),
        instrument("EEEUSDT"),
    ]
    ticks = [ticker(item.symbol, "0.1", "10") for item in rows[:3]]
    result = UniverseBuilder(excluded={"AAAUSDT"}, top_gainers=10, top_losers=10, top_volume=10).build(rows, ticks)
    assert result == []


def test_managed_symbol_leaving_ranked_universe_stays_synced_but_blocks_entries() -> None:
    rows = [instrument("AAAUSDT"), instrument("BBBUSDT")]
    ticks = [ticker("AAAUSDT", "1", "100"), ticker("BBBUSDT", "0", "1")]
    result = UniverseBuilder(top_gainers=1, top_losers=0, top_volume=0).build(
        rows, ticks, managed_symbols={"BBBUSDT"}
    )
    managed = next(row for row in result if row.instrument.symbol == "BBBUSDT")
    assert managed.active_universe is False
    assert managed.managed_only is True
    assert managed.allow_new_entries is False
    assert managed.rank_sources == {"managed"}


def test_managed_symbol_survives_status_quote_exclusion_and_missing_ticker() -> None:
    rows = [
        instrument("AAAUSDT"),
        instrument("HALTUSDT", status="Suspended"),
        instrument("OLDUSD", quote="USD", status="Suspended"),
    ]
    result = UniverseBuilder(
        excluded={"HALTUSDT", "OLDUSD"}, top_gainers=1, top_losers=0, top_volume=0
    ).build(
        rows,
        [ticker("AAAUSDT", "1", "100")],
        managed_symbols={"HALTUSDT", "OLDUSD"},
    )
    managed = {row.instrument.symbol: row for row in result if row.managed_only}
    assert set(managed) == {"HALTUSDT", "OLDUSD"}
    assert all(not row.allow_new_entries and not row.active_universe for row in managed.values())
    assert all(row.ticker.last_price == 0 for row in managed.values())


class HistorySource:
    def __init__(self, rows: list[list[str]]) -> None:
        self.rows = rows
        self.calls = 0

    def klines(self, symbol: str, **kwargs: object) -> list[list[str]]:
        self.calls += 1
        end = kwargs.get("end_ms")
        eligible = self.rows if end is None else [row for row in self.rows if int(row[0]) <= int(end)]
        return list(reversed(eligible[-1000:]))


def raw_bar(start: int, price: str, volume: str = "1") -> list[str]:
    return [str(start), price, price, price, price, volume, str(Decimal(price) * Decimal(volume))]


def test_history_bootstrap_is_oldest_first_contiguous_and_fills_no_trade_minute() -> None:
    source = HistorySource([raw_bar(60_000, "10"), raw_bar(180_000, "12")])
    bars = fetch_m1_history(source, "AAAUSDT", bars_required=3)
    assert [bar.start_ms for bar in bars] == [60_000, 120_000, 180_000]
    assert bars[1].open == bars[1].close == Decimal("10")
    assert bars[1].volume == 0


def test_conflicting_duplicate_history_fails_closed() -> None:
    with pytest.raises(ValueError, match="conflicting_duplicate"):
        normalize_contiguous_bars(
            [
                Kline(60_000, Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1")),
                Kline(60_000, Decimal("2"), Decimal("2"), Decimal("2"), Decimal("2"), Decimal("1"), Decimal("2")),
            ],
            limit=10,
        )


def test_custom_symbol_files_live_updates_staleness_duplicates_and_reconnect(tmp_path) -> None:
    now = [1_000_000]
    bridge = MarketDataBridge(tmp_path, stale_after_sec=10, clock_ms=lambda: now[0])
    inst = instrument("AAAUSDT")
    bridge.bootstrap(HistorySource([raw_bar(840_000, "10"), raw_bar(900_000, "11")]), inst, bars_required=2)
    bridge.set_connected(True)
    bridge.recover_symbol(inst.symbol)
    assert bridge.on_ticker(
        inst.symbol,
        {"bid1Price": "10", "ask1Price": "11", "lastPrice": "10.5"},
        event_ms=1_000_001,
    )
    live_bar = {
        "start": 900_000,
        "open": "11",
        "high": "12",
        "low": "10",
        "close": "11.5",
        "volume": "2",
        "turnover": "23",
        "confirm": False,
    }
    assert bridge.on_kline(inst.symbol, live_bar, event_ms=1_000_002)
    assert bridge.readiness(inst.symbol, now_ms=1_000_003) == (True, "ok")
    assert bridge.on_ticker(inst.symbol, {"bid1Price": "10.1"}, event_ms=1_000_003)
    assert bridge.states[inst.symbol].ask == Decimal("11")
    assert bridge.states[inst.symbol].last == Decimal("10.5")
    assert (tmp_path / "AAAUSDT.history.csv").exists()
    live = json.loads((tmp_path / "AAAUSDT.live.json").read_text())
    assert live["mt5_symbol"] == "BYBIT_AAAUSDT"
    assert live["bar"]["start_ms"] == 900_000

    assert not bridge.on_kline(inst.symbol, live_bar, event_ms=1_000_002)
    assert bridge.readiness(inst.symbol)[1] == "duplicate_kline"
    bridge.recover_symbol(inst.symbol)
    assert not bridge.on_kline(inst.symbol, {**live_bar, "start": 840_000}, event_ms=1_000_003)
    assert bridge.readiness(inst.symbol)[1] == "out_of_order_kline"

    bridge.set_connected(False)
    assert bridge.readiness(inst.symbol)[1] == "public_websocket_disconnected"
    bridge.set_connected(True)
    bridge.recover_symbol(inst.symbol)
    now[0] = 1_020_100
    assert bridge.readiness(inst.symbol)[1] == "stale_market_data"


# Bybit's Spot ``tickers`` topic publishes 24h statistics and lastPrice only —
# there is no bid1Price/ask1Price on it at all.  Captured verbatim from
# wss://stream.bybit.com/v5/public/spot.
SPOT_TICKER = {
    "symbol": "AAAUSDT",
    "lastPrice": "10.5",
    "highPrice24h": "11",
    "lowPrice24h": "9",
    "prevPrice24h": "9.5",
    "volume24h": "100",
    "turnover24h": "1000",
    "price24hPcnt": "0.05",
    "usdIndexPrice": "10.49",
}


def spot_orderbook(bid: str, ask: str) -> dict:
    return {"s": "AAAUSDT", "b": [[bid, "0.5"]], "a": [[ask, "0.5"]], "u": 1, "seq": 1}


def quoteless_bridge(tmp_path, now: list[int]) -> tuple[MarketDataBridge, Instrument]:
    bridge = MarketDataBridge(tmp_path, stale_after_sec=10, clock_ms=lambda: now[0])
    inst = instrument("AAAUSDT")
    bridge.bootstrap(
        HistorySource([raw_bar(840_000, "10"), raw_bar(900_000, "11")]), inst, bars_required=2
    )
    bridge.set_connected(True)
    bridge.recover_symbol(inst.symbol)
    return bridge, inst


def test_spot_tickers_topic_alone_is_never_ready_until_the_orderbook_quotes(tmp_path) -> None:
    now = [1_000_000]
    bridge, inst = quoteless_bridge(tmp_path, now)

    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=1_000_001)
    state = bridge.states[inst.symbol]
    assert state.last == Decimal("10.5")
    assert state.bid == 0 and state.ask == 0
    assert state.last_quote_ms == 0
    assert bridge.readiness(inst.symbol, now_ms=1_000_002) == (False, "awaiting_orderbook_quote")
    assert bridge.live_quote(inst.symbol, now_ms=1_000_002) is None
    live = json.loads((tmp_path / "AAAUSDT.live.json").read_text())
    assert live["last_quote_ms"] == 0
    assert live["feed_healthy"] is False
    assert live["fault"] == "awaiting_orderbook_quote"

    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10", "11"), event_ms=1_000_002)
    assert bridge.readiness(inst.symbol, now_ms=1_000_003) == (True, "ok")
    assert bridge.live_quote(inst.symbol, now_ms=1_000_003) == (Decimal("10"), Decimal("11"))
    live = json.loads((tmp_path / "AAAUSDT.live.json").read_text())
    assert live["last_quote_ms"] == 1_000_002
    assert live["bid"] == "10" and live["ask"] == "11"


def test_fresh_ticker_never_vouches_for_a_stale_orderbook(tmp_path) -> None:
    now = [1_000_000]
    bridge, inst = quoteless_bridge(tmp_path, now)
    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=1_000_001)
    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10", "11"), event_ms=1_000_002)
    assert bridge.readiness(inst.symbol, now_ms=1_000_003) == (True, "ok")

    # The book goes silent while tickers and klines keep flowing: the quote is
    # the oldest clock, so the feed is stale even though every other clock is fresh.
    now[0] = 1_012_000
    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=1_012_000)
    assert bridge.on_kline(
        inst.symbol,
        {
            "start": 960_000, "open": "11", "high": "12", "low": "10",
            "close": "11.5", "volume": "2", "turnover": "23", "confirm": False,
        },
        event_ms=1_012_000,
    )
    assert bridge.readiness(inst.symbol, now_ms=1_012_001) == (False, "stale_market_data")
    assert bridge.live_quote(inst.symbol, now_ms=1_012_001) is None

    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10.2", "11.2"), event_ms=1_012_001)
    assert bridge.readiness(inst.symbol, now_ms=1_012_002) == (True, "ok")


def test_orderbook_rejects_out_of_order_and_one_sided_quotes_fail_closed(tmp_path) -> None:
    now = [1_000_000]
    bridge, inst = quoteless_bridge(tmp_path, now)
    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=1_000_001)

    # A one-sided delta before any complete quote exists cannot establish one.
    assert not bridge.on_orderbook(
        inst.symbol, {"s": "AAAUSDT", "a": [["11", "0.5"]], "u": 1, "seq": 1}, event_ms=1_000_002
    )
    assert bridge.readiness(inst.symbol)[1] == "awaiting_orderbook_quote"

    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10", "11"), event_ms=1_000_003)
    assert not bridge.on_orderbook(inst.symbol, spot_orderbook("9", "9.5"), event_ms=1_000_002)
    assert bridge.readiness(inst.symbol)[1] == "duplicate_or_out_of_order_quote"
    state = bridge.states[inst.symbol]
    assert (state.bid, state.ask) == (Decimal("10"), Decimal("11"))

    # A crossed book is refused and the last good quote is retained.
    bridge.recover_symbol(inst.symbol)
    assert not bridge.on_orderbook(inst.symbol, spot_orderbook("12", "11"), event_ms=1_000_004)
    assert (state.bid, state.ask) == (Decimal("10"), Decimal("11"))


def test_resync_clears_the_quote_clock_so_a_stale_book_cannot_survive_a_reconnect(tmp_path) -> None:
    now = [1_000_000]
    bridge, inst = quoteless_bridge(tmp_path, now)
    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=1_000_001)
    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10", "11"), event_ms=1_000_002)
    assert bridge.readiness(inst.symbol, now_ms=1_000_003) == (True, "ok")

    bridge.set_connected(False)
    now[0] = 1_100_000
    state = bridge.resync(
        HistorySource([raw_bar(900_000, "11"), raw_bar(960_000, "12"), raw_bar(1_020_000, "13")]),
        inst,
    )
    assert state.last_event_ms == state.last_ticker_ms == state.last_quote_ms == 0
    bridge.set_connected(True)
    assert bridge.readiness(inst.symbol)[1] == "stale_market_data"


def test_reconnect_resync_closes_real_bar_gap_and_requires_fresh_ws_events(tmp_path) -> None:
    now = [1_100_000]
    bridge = MarketDataBridge(tmp_path, stale_after_sec=10, clock_ms=lambda: now[0])
    inst = instrument("AAAUSDT")
    bridge.bootstrap(
        HistorySource([raw_bar(840_000, "10"), raw_bar(900_000, "11")]),
        inst,
        bars_required=2,
    )
    bridge.set_connected(False)
    recovery = HistorySource([
        raw_bar(900_000, "11"), raw_bar(960_000, "12"), raw_bar(1_020_000, "13")
    ])
    state = bridge.resync(recovery, inst)
    assert [bar.start_ms for bar in state.history] == [960_000, 1_020_000]
    assert state.history_generation == 2
    assert state.last_event_ms == state.last_ticker_ms == 0
    bridge.set_connected(True)
    assert bridge.readiness(inst.symbol)[1] == "stale_market_data"


def test_resync_refreshes_the_last_forming_bar_so_the_cache_survives_restart(tmp_path) -> None:
    inst = instrument("AAAUSDT")
    now = [1_000_000]
    bridge = MarketDataBridge(tmp_path, clock_ms=lambda: now[0])
    bridge.bootstrap(
        HistorySource([raw_bar(60_000, "10"), raw_bar(120_000, "11"), raw_bar(180_000, "12", "1")]),
        inst, bars_required=2,
    )
    now[0] = 1_060_000
    state = bridge.resync(
        HistorySource([
            raw_bar(60_000, "10"), raw_bar(120_000, "11"),
            raw_bar(180_000, "12", "5"), raw_bar(240_000, "13", "1"),
        ]),
        inst,
    )
    assert [bar.start_ms for bar in state.history] == [180_000, 240_000]
    assert state.history[0].volume == Decimal("5")   # refreshed, not the frozen "1"

    grown = [
        raw_bar(60_000, "10"), raw_bar(120_000, "11"), raw_bar(180_000, "12", "5"),
        raw_bar(240_000, "13", "5"), raw_bar(300_000, "14", "1"),
    ]
    restarted = MarketDataBridge(tmp_path, clock_ms=lambda: 1_120_000).bootstrap(
        HistorySource(grown), inst, bars_required=2
    )
    assert restarted.history_origin == "cache_delta"
    assert restarted.history == fetch_m1_history(HistorySource(grown), inst.symbol, bars_required=2)


# ---------------------------------------------------------------------------
# <symbol>.history.csv is a validated cache: a restart fetches only the delta,
# and a cache that cannot be proven equal to the exchange series is refetched.
# ---------------------------------------------------------------------------


def _minute_rows(first_minute: int, count: int) -> list[list[str]]:
    return [
        raw_bar(60_000 * minute, str(10 + minute % 7))
        for minute in range(first_minute, first_minute + count)
    ]


def _cache_paths(root: Path) -> tuple[Path, Path]:
    return root / "AAAUSDT.history.csv", root / "AAAUSDT.history.meta.json"


def test_restart_reuses_the_validated_history_cache_and_fetches_only_the_delta(tmp_path) -> None:
    inst = instrument("AAAUSDT")
    rows = _minute_rows(1, 3_000)
    first = MarketDataBridge(tmp_path, clock_ms=lambda: 1)
    state = first.bootstrap(HistorySource(rows), inst, bars_required=2_500)
    assert (state.history_origin, state.history_rest_pages) == ("rest_full", 3)
    assert first.load_history_cache(inst) == state.history

    grown = rows + _minute_rows(3_001, 10)
    restarted = MarketDataBridge(tmp_path, clock_ms=lambda: 2).bootstrap(
        HistorySource(grown), inst, bars_required=2_500
    )
    assert (restarted.history_origin, restarted.history_rest_pages) == ("cache_delta", 1)
    # Identical to what a full fetch of the same exchange series produces.
    assert restarted.history == fetch_m1_history(HistorySource(grown), inst.symbol, bars_required=2_500)


def _append_byte(root: Path, rows: list[list[str]]) -> list[list[str]]:
    csv_path, _ = _cache_paths(root)
    csv_path.write_bytes(csv_path.read_bytes() + b"0")
    return rows


def _foreign_schema(root: Path, rows: list[list[str]]) -> list[list[str]]:
    _, meta_path = _cache_paths(root)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["schema_version"] = "bybit_spot_m1_history_cache_v0"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return rows


def _drop_cached_minute(root: Path, rows: list[list[str]]) -> list[list[str]]:
    # A consistent sidecar for a CSV with a hole: only contiguity catches it.
    csv_path, meta_path = _cache_paths(root)
    lines = csv_path.read_bytes().splitlines(keepends=True)
    del lines[1_000]
    payload = b"".join(lines)
    csv_path.write_bytes(payload)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["bars"] -= 1
    meta["sha256"] = hashlib.sha256(payload).hexdigest()
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return rows


def _rest_disagrees(root: Path, rows: list[list[str]]) -> list[list[str]]:
    changed = list(rows)
    changed[2_499] = raw_bar(60_000 * 2_500, "99")  # inside the overlap window
    return changed


def _rest_lacks_a_traded_minute(root: Path, rows: list[list[str]]) -> list[list[str]]:
    return rows[:2_499] + rows[2_500:]


@pytest.mark.parametrize(
    "corrupt,reason,pages",
    [
        (_append_byte, "cache_digest_mismatch", 3),
        (_foreign_schema, "cache_schema_mismatch", 3),
        (_drop_cached_minute, "cache_not_contiguous", 3),
        (_rest_disagrees, "cache_overlap_mismatch", 4),
        (_rest_lacks_a_traded_minute, "cache_overlap_mismatch", 4),
    ],
)
def test_an_unprovable_history_cache_is_refetched_in_full(
    tmp_path,
    caplog,
    corrupt: Callable[[Path, list[list[str]]], list[list[str]]],
    reason: str,
    pages: int,
) -> None:
    inst = instrument("AAAUSDT")
    rows = _minute_rows(1, 3_000)
    MarketDataBridge(tmp_path, clock_ms=lambda: 1).bootstrap(HistorySource(rows), inst, bars_required=2_500)
    grown = corrupt(tmp_path, rows + _minute_rows(3_001, 10))
    with caplog.at_level(logging.INFO, logger="po3.bybit"):
        bridge = MarketDataBridge(tmp_path, clock_ms=lambda: 2)
        state = bridge.bootstrap(HistorySource(grown), inst, bars_required=2_500)
    assert state.history_origin == "rest_full"
    assert state.history_rest_pages == pages  # a failed delta page is still counted
    assert f"kline_cache_invalid symbol=AAAUSDT reason={reason}" in caplog.text
    assert state.history == fetch_m1_history(HistorySource(grown), inst.symbol, bars_required=2_500)
    # The refetched history is written back as a cache that proves itself.
    assert bridge.load_history_cache(inst) == state.history


def test_a_symbol_bootstrapped_while_the_stream_is_up_becomes_ready_without_a_reconnect(
    tmp_path,
) -> None:
    now = [1_000_000]
    bridge = MarketDataBridge(tmp_path, stale_after_sec=10, clock_ms=lambda: now[0])
    bridge.set_connected(True)
    inst = instrument("AAAUSDT")
    state = bridge.bootstrap(
        HistorySource([raw_bar(840_000, "10"), raw_bar(900_000, "11")]), inst, bars_required=2
    )
    assert state.fault == ""
    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=1_000_001)
    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10", "11"), event_ms=1_000_002)
    assert bridge.readiness(inst.symbol, now_ms=1_000_003) == (True, "ok")

    cold_dir = tmp_path / "cold"
    cold_dir.mkdir()
    cold = MarketDataBridge(cold_dir, stale_after_sec=10, clock_ms=lambda: now[0])
    cold_state = cold.bootstrap(
        HistorySource([raw_bar(840_000, "10"), raw_bar(900_000, "11")]), inst, bars_required=2
    )
    assert cold_state.fault == "awaiting_live_websocket"
    assert cold.readiness(inst.symbol)[0] is False


# ---------------------------------------------------------------------------
# R2 (run 20260912T233722Z-ca076524): at every minute rollover Bybit sends
# the closing bar and the new bar as TWO kline messages that share one ``ts``
# (documented push cadence 1-60 s).  on_kline must accept the successor of a
# confirmed prior at the SAME event_ms and nothing else that reuses it.
# ---------------------------------------------------------------------------


ROLLOVER_SHARED_TS = 1_020_500


def _rollover_bridge(tmp_path, now: list[int]):
    """Bridge whose clock sits in the NEW minute while both rollover messages
    carry the shared generation ts.  Bootstrap clock is the previous tick so
    the confirmed closing bar is a normal (later-event) update."""

    now[0] = 1_000_000
    bridge = MarketDataBridge(tmp_path, stale_after_sec=10, clock_ms=lambda: now[0])
    inst = instrument("AAAUSDT")
    bridge.bootstrap(
        HistorySource([raw_bar(840_000, "10"), raw_bar(900_000, "11")]), inst, bars_required=2
    )
    bridge.set_connected(True)
    bridge.recover_symbol(inst.symbol)
    now[0] = 1_020_000
    return bridge, inst


def _confirmed_closing_bar() -> dict:
    return {
        "start": 960_000, "open": "11", "high": "12", "low": "10",
        "close": "11.5", "volume": "2", "turnover": "23", "confirm": True,
    }


def _successor_bar() -> dict:
    return {
        "start": 1_020_000, "open": "11.5", "high": "11.6", "low": "11.4",
        "close": "11.55", "volume": "0.5", "turnover": "6", "confirm": False,
    }


def test_equal_timestamp_rollover_successor_after_confirmed_prior_is_accepted(tmp_path) -> None:
    now = [0]
    bridge, inst = _rollover_bridge(tmp_path, now)
    assert bridge.on_kline(inst.symbol, _confirmed_closing_bar(), event_ms=ROLLOVER_SHARED_TS)
    state = bridge.states[inst.symbol]
    assert bridge.on_kline(inst.symbol, _successor_bar(), event_ms=ROLLOVER_SHARED_TS)
    assert state.fault == ""
    assert state.last_event_ms == ROLLOVER_SHARED_TS  # unchanged by the accept
    assert state.last_kline.start_ms == 1_020_000  # the successor is stored
    assert state.out_of_order_rejected == 0


def test_exact_duplicate_bar_at_the_same_timestamp_is_still_duplicate(tmp_path) -> None:
    now = [0]
    bridge, inst = _rollover_bridge(tmp_path, now)
    assert bridge.on_kline(inst.symbol, _confirmed_closing_bar(), event_ms=ROLLOVER_SHARED_TS)
    successor = _successor_bar()
    assert bridge.on_kline(inst.symbol, successor, event_ms=ROLLOVER_SHARED_TS)
    assert not bridge.on_kline(inst.symbol, successor, event_ms=ROLLOVER_SHARED_TS)
    state = bridge.states[inst.symbol]
    assert state.fault == "duplicate_kline"
    assert state.duplicates_rejected == 1
    assert state.last_kline.start_ms == 1_020_000


def test_older_bars_are_rejected_as_out_of_order(tmp_path) -> None:
    now = [0]
    bridge, inst = _rollover_bridge(tmp_path, now)
    assert bridge.on_kline(inst.symbol, _confirmed_closing_bar(), event_ms=ROLLOVER_SHARED_TS)
    state = bridge.states[inst.symbol]
    # smaller start_ms under a newer event timestamp
    assert not bridge.on_kline(
        inst.symbol,
        {**_confirmed_closing_bar(), "start": 900_000, "close": "11.2", "high": "11.3"},
        event_ms=ROLLOVER_SHARED_TS + 1,
    )
    assert state.fault == "out_of_order_kline"
    # smaller event_ms for the SAME (current) bar
    assert not bridge.on_kline(inst.symbol, _confirmed_closing_bar(), event_ms=ROLLOVER_SHARED_TS - 1)
    assert state.fault == "out_of_order_kline"
    assert state.last_kline.start_ms == 960_000  # nothing older was stored


def test_equal_timestamp_without_the_rollover_shape_is_out_of_order(tmp_path) -> None:
    # (a) prior bar unconfirmed: a same-minute re-publish is a replay.
    now = [0]
    bridge, inst = _rollover_bridge(tmp_path, now)
    opening = {
        "start": 960_000, "open": "11", "high": "12", "low": "10",
        "close": "11.5", "volume": "2", "turnover": "23", "confirm": False,
    }
    assert bridge.on_kline(inst.symbol, opening, event_ms=ROLLOVER_SHARED_TS)
    assert not bridge.on_kline(
        inst.symbol, {**opening, "close": "11.9", "high": "12.1", "volume": "3"},
        event_ms=ROLLOVER_SHARED_TS,
    )
    state = bridge.states[inst.symbol]
    assert state.fault == "out_of_order_kline"

    # (b) prior confirmed but start_ms is not the immediate successor minute.
    now = [0]
    second, inst2 = _rollover_bridge(tmp_path / "second", now)
    assert second.on_kline(inst2.symbol, _confirmed_closing_bar(), event_ms=ROLLOVER_SHARED_TS)
    assert not second.on_kline(
        inst2.symbol, {**_confirmed_closing_bar(), "close": "11.6"}, event_ms=ROLLOVER_SHARED_TS
    )
    state2 = second.states[inst2.symbol]
    assert state2.fault == "out_of_order_kline"


# ---------------------------------------------------------------------------
# R3 (same run): the kline clock gets its own documented bound (75 s >= the
# provider's 1-60 s push cadence); ticker and quote freshness is NOT relaxed.
# ---------------------------------------------------------------------------


def _health_bridge(tmp_path, now: list[int]):
    now[0] = 900_000
    bridge = MarketDataBridge(tmp_path, stale_after_sec=15, clock_ms=lambda: now[0])
    inst = instrument("AAAUSDT")
    bridge.bootstrap(
        HistorySource([raw_bar(840_000, "10"), raw_bar(900_000, "11")]), inst, bars_required=2
    )
    bridge.set_connected(True)
    bridge.recover_symbol(inst.symbol)
    return bridge, inst


def test_a_kline_clock_fifty_seconds_old_is_healthy_against_its_own_bound(tmp_path) -> None:
    now = [0]
    bridge, inst = _health_bridge(tmp_path, now)
    assert bridge.stale_after_ms == 15_000
    assert bridge.kline_stale_after_ms == 75_000  # constructor default
    now[0] = 1_000_000
    assert bridge.on_kline(
        inst.symbol,
        {
            "start": 900_000, "open": "11", "high": "11.2", "low": "10.9",
            "close": "11.1", "volume": "2", "turnover": "22", "confirm": True,
        },
        event_ms=950_000,  # 50 s old at the reading clock: inside 75, outside 15
    )
    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=999_000)
    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10", "11"), event_ms=999_000)
    state = bridge.states[inst.symbol]
    assert bridge._healthy(state, 1_000_000) is True
    assert bridge.readiness(inst.symbol, now_ms=1_000_000) == (True, "ok")

    # The SAME bridge, 30 s later: the kline clock is now 80 s old while the
    # ticker and quote are 1 s old -- only the kline can be responsible.
    now[0] = 1_029_000
    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=1_029_000)
    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10", "11"), event_ms=1_029_000)
    assert bridge._healthy(state, 1_030_000) is False
    assert bridge.readiness(inst.symbol, now_ms=1_030_000) == (False, "stale_market_data")


def test_ticker_and_quote_keep_the_unrelaxed_fifteen_second_bound(tmp_path) -> None:
    # A ticker 16 s old fails while the kline and quote are fresh: price
    # freshness was NOT moved onto the kline's 75 s cadence bound.
    now = [0]
    bridge, inst = _health_bridge(tmp_path, now)
    now[0] = 1_014_000
    assert bridge.on_ticker(inst.symbol, dict(SPOT_TICKER), event_ms=1_014_000)
    now[0] = 1_030_000
    assert bridge.on_kline(
        inst.symbol,
        {
            "start": 960_000, "open": "10.5", "high": "11", "low": "10",
            "close": "10.6", "volume": "1", "turnover": "11", "confirm": False,
        },
        event_ms=1_030_000,
    )
    assert bridge.on_orderbook(inst.symbol, spot_orderbook("10", "11"), event_ms=1_029_500)
    assert bridge._healthy(bridge.states[inst.symbol], 1_030_000) is False
    assert bridge.readiness(inst.symbol, now_ms=1_030_000) == (False, "stale_market_data")

    # The quote's own 16 s must fail the same way.
    now = [0]
    second, inst2 = _health_bridge(tmp_path / "quote-bound", now)
    now[0] = 1_014_000
    assert second.on_orderbook(inst2.symbol, spot_orderbook("10", "11"), event_ms=1_014_000)
    now[0] = 1_030_000
    assert second.on_ticker(inst2.symbol, dict(SPOT_TICKER), event_ms=1_030_000)
    assert second.on_kline(
        inst2.symbol,
        {
            "start": 960_000, "open": "10.5", "high": "11", "low": "10",
            "close": "10.6", "volume": "1", "turnover": "11", "confirm": False,
        },
        event_ms=1_030_000,
    )
    assert second._healthy(second.states[inst2.symbol], 1_030_000) is False
    assert second.readiness(inst2.symbol, now_ms=1_030_000) == (False, "stale_market_data")
