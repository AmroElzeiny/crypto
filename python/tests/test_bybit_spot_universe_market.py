from __future__ import annotations

import json
from decimal import Decimal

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
