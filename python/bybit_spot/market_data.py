from __future__ import annotations

import csv
import io
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from .io import atomic_write_bytes, atomic_write_json
from .models import Instrument, Kline, dec


class KlineSource(Protocol):
    def klines(
        self,
        symbol: str,
        *,
        interval: str = "1",
        limit: int = 1000,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list[list[str]]: ...


def parse_rest_kline(raw: list[Any]) -> Kline:
    if len(raw) < 7:
        raise ValueError("kline_field_count")
    bar = Kline(
        start_ms=int(raw[0]),
        open=dec(raw[1]),
        high=dec(raw[2]),
        low=dec(raw[3]),
        close=dec(raw[4]),
        volume=dec(raw[5]),
        turnover=dec(raw[6]),
        confirmed=True,
    )
    bar.validate()
    return bar


def normalize_contiguous_bars(bars: list[Kline], *, limit: int) -> list[Kline]:
    """Sort/dedupe M1 bars and make no-trade minutes explicit and deterministic."""

    if not bars:
        raise ValueError("history_empty")
    by_start: dict[int, Kline] = {}
    for bar in bars:
        bar.validate()
        if bar.start_ms in by_start and by_start[bar.start_ms] != bar:
            raise ValueError("conflicting_duplicate_history_bar")
        by_start[bar.start_ms] = bar
    ordered = [by_start[key] for key in sorted(by_start)]
    output: list[Kline] = [ordered[0]]
    for bar in ordered[1:]:
        previous = output[-1]
        gap = bar.start_ms - previous.start_ms
        if gap <= 0 or gap % 60_000:
            raise ValueError("history_timestamp_order_invalid")
        # A listed Spot instrument can have minutes without trades. Fill those
        # bars with the prior close and zero volume rather than shifting a Bybit
        # boundary or allowing MT5 to invent a different series.
        while output[-1].start_ms + 60_000 < bar.start_ms:
            prior = output[-1]
            output.append(
                Kline(
                    start_ms=prior.start_ms + 60_000,
                    open=prior.close,
                    high=prior.close,
                    low=prior.close,
                    close=prior.close,
                    volume=Decimal("0"),
                    turnover=Decimal("0"),
                    confirmed=True,
                )
            )
        output.append(bar)
    return output[-limit:]


def fetch_m1_history(source: KlineSource, symbol: str, *, bars_required: int) -> list[Kline]:
    collected: list[Kline] = []
    end_ms: int | None = None
    # Extra pages allow for duplicates at pagination boundaries and missing
    # trade minutes while keeping startup work absolutely bounded.
    max_pages = max(2, (bars_required + 999) // 1000 + 4)
    for _ in range(max_pages):
        rows = source.klines(symbol, interval="1", limit=1000, end_ms=end_ms)
        if not rows:
            break
        parsed = [parse_rest_kline(row) for row in rows]
        collected.extend(parsed)
        earliest = min(item.start_ms for item in parsed)
        next_end = earliest - 1
        if end_ms is not None and next_end >= end_ms:
            raise ValueError("history_pagination_not_progressing")
        end_ms = next_end
        try:
            normalized = normalize_contiguous_bars(collected, limit=bars_required)
        except ValueError:
            raise
        if len(normalized) >= bars_required:
            return normalized
    normalized = normalize_contiguous_bars(collected, limit=bars_required)
    if len(normalized) < bars_required:
        raise ValueError(f"insufficient_history:{len(normalized)}<{bars_required}")
    return normalized


@dataclass
class FeedState:
    instrument: Instrument
    history: list[Kline] = field(default_factory=list)
    history_generation: int = 0
    last_kline: Kline | None = None
    last_event_ms: int = 0
    last_ticker_ms: int = 0
    bid: Decimal = Decimal("0")
    ask: Decimal = Decimal("0")
    last: Decimal = Decimal("0")
    fault: str = "history_not_bootstrapped"
    duplicates_rejected: int = 0
    out_of_order_rejected: int = 0

    @property
    def history_ready(self) -> bool:
        return bool(self.history) and self.history_generation > 0


class MarketDataBridge:
    SCHEMA_VERSION = "bybit_spot_market_bridge_v1"

    def __init__(
        self,
        market_dir: Path,
        *,
        stale_after_sec: int = 15,
        clock_ms=lambda: int(time.time() * 1000),
    ) -> None:
        self.market_dir = market_dir
        self.stale_after_ms = max(1, stale_after_sec) * 1000
        self.clock_ms = clock_ms
        self.public_connected = False
        self.states: dict[str, FeedState] = {}

    def register(self, instrument: Instrument) -> FeedState:
        state = self.states.get(instrument.symbol)
        if state is None:
            state = FeedState(instrument=instrument)
            self.states[instrument.symbol] = state
        return state

    def bootstrap(self, source: KlineSource, instrument: Instrument, *, bars_required: int) -> FeedState:
        state = self.register(instrument)
        history = fetch_m1_history(source, instrument.symbol, bars_required=bars_required)
        state.history = history
        state.history_generation += 1
        state.last_kline = history[-1]
        state.last_event_ms = self.clock_ms()
        state.fault = "awaiting_live_websocket"
        self._write_history(state)
        self._write_live(state)
        return state

    def _write_history(self, state: FeedState) -> None:
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, lineterminator="\n")
        for bar in state.history:
            tick_volume = max(
                0,
                int(bar.volume / state.instrument.qty_step)
                if state.instrument.qty_step > 0
                else int(bar.volume),
            )
            writer.writerow(
                (
                    bar.start_ms // 1000,
                    str(bar.open),
                    str(bar.high),
                    str(bar.low),
                    str(bar.close),
                    tick_volume,
                    str(bar.volume),
                    str(bar.turnover),
                )
            )
        atomic_write_bytes(
            self.market_dir / f"{state.instrument.symbol}.history.csv",
            buffer.getvalue().encode("ascii"),
        )

    def _healthy(self, state: FeedState, now_ms: int) -> bool:
        return (
            self.public_connected
            and state.history_ready
            and not state.fault
            and state.last_event_ms > 0
            and state.last_ticker_ms > 0
            and now_ms - min(state.last_event_ms, state.last_ticker_ms) <= self.stale_after_ms
            and state.bid > 0
            and state.ask >= state.bid
        )

    def _write_live(self, state: FeedState) -> None:
        now_ms = self.clock_ms()
        bar = state.last_kline
        atomic_write_json(
            self.market_dir / f"{state.instrument.symbol}.live.json",
            {
                "schema_version": self.SCHEMA_VERSION,
                "bybit_symbol": state.instrument.symbol,
                "mt5_symbol": state.instrument.mt5_symbol,
                "generated_at_ms": now_ms,
                "public_connected": self.public_connected,
                "feed_healthy": self._healthy(state, now_ms),
                "fault": state.fault,
                "last_event_ms": state.last_event_ms,
                "last_ticker_ms": state.last_ticker_ms,
                "history_generation": state.history_generation,
                "history_ready": state.history_ready,
                "bid": str(state.bid),
                "ask": str(state.ask),
                "last": str(state.last),
                "bar": (
                    {
                        "start_ms": bar.start_ms,
                        "open": str(bar.open),
                        "high": str(bar.high),
                        "low": str(bar.low),
                        "close": str(bar.close),
                        "volume": str(bar.volume),
                        "turnover": str(bar.turnover),
                        "confirmed": bar.confirmed,
                    }
                    if bar
                    else {}
                ),
                "duplicates_rejected": state.duplicates_rejected,
                "out_of_order_rejected": state.out_of_order_rejected,
            },
        )

    def set_connected(self, connected: bool) -> None:
        self.public_connected = connected
        if not connected:
            for state in self.states.values():
                state.fault = "public_websocket_disconnected"
                self._write_live(state)

    def recover_symbol(self, symbol: str) -> None:
        state = self.states[symbol]
        state.fault = ""
        self._write_live(state)

    def on_ticker(self, symbol: str, raw: dict[str, Any], *, event_ms: int) -> bool:
        state = self.states.get(symbol)
        if state is None:
            return False
        if event_ms <= state.last_ticker_ms:
            state.duplicates_rejected += 1
            state.fault = "duplicate_or_out_of_order_ticker"
            self._write_live(state)
            return False
        bid = dec(raw.get("bid1Price"))
        ask = dec(raw.get("ask1Price"))
        last = dec(raw.get("lastPrice"))
        if bid <= 0 or ask < bid or last <= 0:
            state.fault = "invalid_ticker"
            self._write_live(state)
            return False
        state.bid, state.ask, state.last = bid, ask, last
        state.last_ticker_ms = event_ms
        self._write_live(state)
        return True

    def on_kline(self, symbol: str, raw: dict[str, Any], *, event_ms: int) -> bool:
        state = self.states.get(symbol)
        if state is None:
            return False
        try:
            bar = Kline(
                start_ms=int(raw["start"]),
                open=dec(raw["open"]),
                high=dec(raw["high"]),
                low=dec(raw["low"]),
                close=dec(raw["close"]),
                volume=dec(raw["volume"]),
                turnover=dec(raw["turnover"]),
                confirmed=bool(raw.get("confirm", False)),
            )
            bar.validate()
        except (KeyError, TypeError, ValueError):
            state.fault = "invalid_kline"
            self._write_live(state)
            return False
        prior = state.last_kline
        if event_ms <= state.last_event_ms or (prior and bar.start_ms < prior.start_ms):
            if prior == bar and event_ms == state.last_event_ms:
                state.duplicates_rejected += 1
                state.fault = "duplicate_kline"
            else:
                state.out_of_order_rejected += 1
                state.fault = "out_of_order_kline"
            self._write_live(state)
            return False
        if prior and bar.start_ms > prior.start_ms + 60_000:
            state.out_of_order_rejected += 1
            state.fault = "live_kline_gap"
            self._write_live(state)
            return False
        state.last_kline = bar
        state.last_event_ms = event_ms
        self._write_live(state)
        return True

    def readiness(self, symbol: str, *, now_ms: int | None = None) -> tuple[bool, str]:
        state = self.states.get(symbol)
        if state is None:
            return False, "symbol_not_registered"
        now = self.clock_ms() if now_ms is None else now_ms
        if not state.history_ready:
            return False, "insufficient_history"
        if state.fault:
            return False, state.fault
        if not self.public_connected:
            return False, "public_websocket_disconnected"
        if not self._healthy(state, now):
            return False, "stale_market_data"
        return True, "ok"
