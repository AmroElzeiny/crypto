from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol

from .io import atomic_write_bytes, atomic_write_json
from .models import Instrument, Kline, dec
from .volume import encode_executed_volume_series


LOGGER = logging.getLogger("po3.bybit")

#: Sidecar describing ``<symbol>.history.csv`` so a restart can reuse it.  The
#: CSV stays the one file MQL reads; the sidecar is what makes it trustworthy
#: as a cache (digest, bar count, first/last minute).
HISTORY_CACHE_SCHEMA = "bybit_spot_m1_history_cache_v2"


class HistoryCacheInvalid(ValueError):
    """A cached history cannot be proven equal to the exchange series."""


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


def _level_size(levels: Any, fallback: Decimal) -> Decimal:
    """Size of the top book level, or the previous one on a price-only delta.

    A missing or malformed size is *not* zero: zero would read as "no depth"
    and make the impact model report an unfillable book for a healthy symbol.
    """

    if not isinstance(levels, list) or not levels:
        return fallback
    level = levels[0]
    if not isinstance(level, (list, tuple)) or len(level) < 2:
        return fallback
    size = dec(level[1], "-1")
    return size if size >= 0 else fallback


def parse_rest_kline(raw: list[Any]) -> Kline:
    if len(raw) < 7:
        raise ValueError("kline_field_count")
    bar = Kline(
        start_ms=int(raw[0]),
        open=dec(raw[1]),
        high=dec(raw[2]),
        low=dec(raw[3]),
        close=dec(raw[4]),
        volume=_executed_volume(raw[5]),
        turnover=_executed_volume(raw[6]),
        confirmed=True,
    )
    bar.validate()
    return bar


def _executed_volume(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid_executed_volume") from exc
    if not number.is_finite() or number < 0:
        raise ValueError("invalid_executed_volume")
    return number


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
    if limit <= 0:
        raise ValueError("history_limit_invalid")
    ordered = [by_start[key] for key in sorted(by_start)]
    # Some thin Spot pairs can have very large spans between raw trade bars.
    # A bounded deque preserves exactly the latest requested window while
    # preventing a malformed/sparse response from allocating the whole span.
    output: deque[Kline] = deque((ordered[0],), maxlen=limit)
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
                    volume_observed=False,
                )
            )
        output.append(bar)
    return list(output)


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


def fetch_m1_since(
    source: KlineSource,
    symbol: str,
    *,
    after_ms: int,
    max_pages: int = 200,
) -> list[Kline]:
    """Fetch a bounded, overlapping tail suitable for reconnect recovery."""

    collected: list[Kline] = []
    end_ms: int | None = None
    overlapped = False
    for _ in range(max(1, max_pages)):
        rows = source.klines(symbol, interval="1", limit=1000, end_ms=end_ms)
        if not rows:
            break
        parsed = [parse_rest_kline(row) for row in rows]
        collected.extend(parsed)
        earliest = min(item.start_ms for item in parsed)
        if earliest <= after_ms + 60_000:
            overlapped = True
            break
        next_end = earliest - 1
        if end_ms is not None and next_end >= end_ms:
            raise ValueError("history_pagination_not_progressing")
        end_ms = next_end
    if not overlapped:
        raise ValueError("reconnect_history_overlap_missing")
    return [bar for bar in normalize_contiguous_bars(collected, limit=len(collected)) if bar.start_ms > after_ms]


def fetch_m1_delta(
    source: KlineSource,
    symbol: str,
    *,
    cached: list[Kline],
    bars_required: int,
) -> list[Kline]:
    """Extend a validated cached history with only the minutes it lacks.

    The newest cached bar is dropped first: it may have been the minute still
    forming when the cache was written.  Pages are then fetched backwards from
    now until they reach the retained cache.  The overlap is the proof: every
    REST bar inside it must equal the cached bar of the same minute, and every
    traded cached minute inside it must come back from REST.  Anything else
    raises ``HistoryCacheInvalid`` and the caller fetches the full history.
    """

    anchor = cached[:-1]
    if not anchor:
        raise HistoryCacheInvalid("cache_too_short")
    last_kept = anchor[-1].start_ms
    collected: list[Kline] = []
    end_ms: int | None = None
    overlapped = False
    # The same page bound as a full fetch: a cache too old to reach within it
    # is no cheaper than a full fetch, and must not become an unbounded one.
    max_pages = max(2, (bars_required + 999) // 1000 + 4)
    for _ in range(max_pages):
        rows = source.klines(symbol, interval="1", limit=1000, end_ms=end_ms)
        if not rows:
            break
        parsed = [parse_rest_kline(row) for row in rows]
        collected.extend(parsed)
        earliest = min(item.start_ms for item in parsed)
        if earliest <= last_kept:
            overlapped = True
            break
        next_end = earliest - 1
        if end_ms is not None and next_end >= end_ms:
            raise ValueError("history_pagination_not_progressing")
        end_ms = next_end
    if not overlapped:
        raise HistoryCacheInvalid("cache_overlap_unreachable")
    window_start = max(anchor[0].start_ms, min(bar.start_ms for bar in collected))
    rest_overlap = {
        bar.start_ms: bar for bar in collected if window_start <= bar.start_ms <= last_kept
    }
    if not rest_overlap:
        raise HistoryCacheInvalid("cache_overlap_empty")
    cached_by_start = {bar.start_ms: bar for bar in anchor}
    for start, bar in rest_overlap.items():
        if cached_by_start.get(start) != bar:
            raise HistoryCacheInvalid("cache_overlap_mismatch")
    for bar in anchor:
        if (
            window_start <= bar.start_ms <= last_kept
            and bar.volume > 0
            and bar.start_ms not in rest_overlap
        ):
            raise HistoryCacheInvalid("cache_overlap_mismatch")
    fresh = [bar for bar in collected if bar.start_ms > last_kept]
    merged = normalize_contiguous_bars(anchor + fresh, limit=bars_required)
    if len(merged) < bars_required:
        raise HistoryCacheInvalid(f"cache_insufficient:{len(merged)}<{bars_required}")
    return merged


class _CountingKlineSource:
    """Counts REST pages so a bootstrap can report what it actually cost."""

    def __init__(self, source: KlineSource) -> None:
        self.source = source
        self.pages = 0

    def klines(self, symbol: str, **kwargs: Any) -> list[list[str]]:
        self.pages += 1
        return self.source.klines(symbol, **kwargs)


@dataclass
class FeedState:
    confirmed_volume_tail: deque[Kline] = field(default_factory=lambda: deque(maxlen=1440), init=False)
    instrument: Instrument
    history: list[Kline] = field(default_factory=list)
    history_retrieval_started_ms: int = 0
    history_generation: int = 0
    last_kline: Kline | None = None
    last_event_ms: int = 0
    last_ticker_ms: int = 0
    # Best bid/ask has its own clock: on Spot it arrives on orderbook.1, not on
    # the tickers topic, so a live ticker must never vouch for a dead book.
    last_quote_ms: int = 0
    bid: Decimal = Decimal("0")
    ask: Decimal = Decimal("0")
    # Top-of-book sizes arrive in the same orderbook.1 message as the prices
    # that already gate every entry, so they are exactly as reliable as the
    # quote itself — the condition Part 2 §1 sets for using book size at all.
    # They are the only depth observation this feed carries; anything deeper
    # would need a separate subscription and is therefore not claimed.
    bid_size: Decimal = Decimal("0")
    ask_size: Decimal = Decimal("0")
    last: Decimal = Decimal("0")
    fault: str = "history_not_bootstrapped"
    duplicates_rejected: int = 0
    out_of_order_rejected: int = 0
    # How the current history was obtained: "rest_full" or "cache_delta".
    history_origin: str = ""
    history_rest_pages: int = 0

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
        kline_stale_after_sec: int = 75,
        max_future_skew_ms: int = 2_000,
        max_live_bar_age_ms: int = 120_000,
        clock_ms=lambda: int(time.time() * 1000),
    ) -> None:
        self.market_dir = market_dir
        self.stale_after_ms = max(1, stale_after_sec) * 1000
        # Bybit documents the kline.1 push cadence as 1-60 s, so the kline
        # clock is measured against its own, wider bound; clamped to the
        # provider's maximum interval so the bound can never be tighter than
        # the feed's own cadence.  Ticker and quote freshness is NOT relaxed.
        self.kline_stale_after_ms = max(60_000, kline_stale_after_sec * 1000)
        self.max_future_skew_ms = max(0, max_future_skew_ms)
        self.max_live_bar_age_ms = max(60_000, max_live_bar_age_ms)
        self.clock_ms = clock_ms
        self.public_connected = False
        self.states: dict[str, FeedState] = {}
        self._lock = threading.RLock()

    def register(self, instrument: Instrument) -> FeedState:
        with self._lock:
            state = self.states.get(instrument.symbol)
            if state is None:
                state = FeedState(instrument=instrument)
                self.states[instrument.symbol] = state
            else:
                state.instrument = instrument
            return state

    def bootstrap(self, source: KlineSource, instrument: Instrument, *, bars_required: int) -> FeedState:
        state = self.register(instrument)
        volume_as_of = self.clock_ms()
        counter = _CountingKlineSource(source)
        history: list[Kline] | None = None
        origin = "rest_full"
        try:
            cached = self.load_history_cache(instrument)
        except HistoryCacheInvalid as exc:
            cached = None
            if str(exc) == "cache_absent":
                LOGGER.info("kline_cache_absent symbol=%s action=full_fetch", instrument.symbol)
            else:
                LOGGER.warning(
                    "kline_cache_invalid symbol=%s reason=%s action=full_fetch",
                    instrument.symbol,
                    exc,
                )
        if cached is not None:
            try:
                history = fetch_m1_delta(
                    counter, instrument.symbol, cached=cached, bars_required=bars_required
                )
                origin = "cache_delta"
            except HistoryCacheInvalid as exc:
                LOGGER.warning(
                    "kline_cache_invalid symbol=%s reason=%s cached_bars=%d action=full_fetch",
                    instrument.symbol,
                    exc,
                    len(cached),
                )
        if history is None:
            history = fetch_m1_history(counter, instrument.symbol, bars_required=bars_required)
        with self._lock:
            live = state.last_kline
            state.history = history
            state.history_origin = origin
            state.history_rest_pages = counter.pages
            # A live bar that arrived while the history was loading is newer
            # than, or the same minute as, the REST tail; keep it and its clock.
            if live is None or live.start_ms < history[-1].start_ms:
                state.last_kline = history[-1]
                state.last_event_ms = self.clock_ms()
            # A symbol that joins while the public stream is already up has no
            # connect event ahead of it to clear this, so it would never become
            # ready; readiness still demands fresh ticker, quote and kline.
            state.fault = "" if self.public_connected else "awaiting_live_websocket"
            # The file first, the generation second.  The manifest publishes the
            # generation from another thread and the EA imports whatever file
            # sits under the generation it reads; bumping first let it import
            # the previous file as the new generation and never look again.
            state.history_retrieval_started_ms = volume_as_of
            self._write_history(state)
            state.history_generation += 1
            self._write_live(state)
        return state

    def _history_paths(self, symbol: str) -> tuple[Path, Path]:
        return (
            self.market_dir / f"{symbol}.history.csv",
            self.market_dir / f"{symbol}.history.meta.json",
        )

    def load_history_cache(self, instrument: Instrument) -> list[Kline]:
        """Read ``<symbol>.history.csv`` back, only if its sidecar vouches for it."""

        csv_path, meta_path = self._history_paths(instrument.symbol)
        if not csv_path.exists() or not meta_path.exists():
            raise HistoryCacheInvalid("cache_absent")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            raw = csv_path.read_bytes()
        except (OSError, ValueError) as exc:
            raise HistoryCacheInvalid("cache_unreadable") from exc
        if not isinstance(meta, dict) or meta.get("schema_version") != HISTORY_CACHE_SCHEMA:
            raise HistoryCacheInvalid("cache_schema_mismatch")
        if meta.get("bybit_symbol") != instrument.symbol:
            raise HistoryCacheInvalid("cache_symbol_mismatch")
        if hashlib.sha256(raw).hexdigest() != meta.get("sha256"):
            raise HistoryCacheInvalid("cache_digest_mismatch")
        bars: list[Kline] = []
        missing = meta.get("missing_volume_epochs")
        if not isinstance(missing, list) or not all(type(epoch) is int for epoch in missing):
            raise HistoryCacheInvalid("cache_volume_provenance_missing")
        missing_epochs = set(missing)
        try:
            for row in csv.reader(io.StringIO(raw.decode("ascii"), newline="")):
                if len(row) != 8:
                    raise HistoryCacheInvalid("cache_row_shape")
                # Strict parsing: ``dec`` maps garbage to zero, which would let a
                # damaged volume column pass as a quiet minute.
                values = [Decimal(text) for text in (row[1], row[2], row[3], row[4], row[6], row[7])]
                if not all(value.is_finite() for value in values):
                    raise HistoryCacheInvalid("cache_row_invalid")
                bar = Kline(
                    start_ms=int(row[0]) * 1000,
                    open=values[0],
                    high=values[1],
                    low=values[2],
                    close=values[3],
                    volume=values[4],
                    turnover=values[5],
                    confirmed=True,
                    volume_observed=int(row[0]) not in missing_epochs,
                )
                bar.validate()
                bars.append(bar)
        except HistoryCacheInvalid:
            raise
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise HistoryCacheInvalid("cache_row_invalid") from exc
        if (
            not bars
            or meta.get("bars") != len(bars)
            or meta.get("first_start_ms") != bars[0].start_ms
            or meta.get("last_start_ms") != bars[-1].start_ms
        ):
            raise HistoryCacheInvalid("cache_meta_mismatch")
        for previous, current in zip(bars, bars[1:]):
            if current.start_ms - previous.start_ms != 60_000:
                raise HistoryCacheInvalid("cache_not_contiguous")
        return bars

    def set_fault(self, symbol: str, fault: str) -> None:
        with self._lock:
            state = self.states.get(symbol)
            if state is None:
                return
            state.fault = fault
            self._write_live(state)

    def resync(self, source: KlineSource, instrument: Instrument) -> FeedState:
        state = self.register(instrument)
        volume_as_of = self.clock_ms()
        with self._lock:
            if not state.history:
                raise ValueError("reconnect_history_missing")
            # The newest ``/v5/market/kline`` row is the minute still forming, so
            # fetch back over the previous newest bar and replace it: appending
            # only strictly-newer bars would freeze that partial bar into the
            # interior of the history, where no later fetch revisits it and the
            # restart delta check rejects the whole cache as a mismatch.
            after_ms = state.history[-1].start_ms - 60_000
            limit = len(state.history)
        tail = fetch_m1_since(
            source,
            instrument.symbol,
            after_ms=after_ms,
        )
        with self._lock:
            # Drop the old last bar before merging so the refreshed copy of the
            # same minute cannot raise conflicting_duplicate_history_bar.
            state.history = normalize_contiguous_bars(state.history[:-1] + tail, limit=limit)
            state.last_kline = state.history[-1]
            # REST rebuilt continuity, but executable readiness still requires a
            # fresh ticker and kline from the reconnected public stream.
            state.last_event_ms = 0
            state.last_ticker_ms = 0
            state.last_quote_ms = 0
            state.bid = state.ask = state.last = Decimal("0")
            state.fault = ""
            # File before generation, as in bootstrap.
            state.history_retrieval_started_ms = volume_as_of
            self._write_history(state)
            state.history_generation += 1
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
        payload = buffer.getvalue().encode("ascii")
        csv_path, meta_path = self._history_paths(state.instrument.symbol)
        # CSV first, sidecar second: a crash between the two leaves a digest
        # that no longer matches, which the next start refuses as a cache.
        atomic_write_bytes(csv_path, payload)
        # A REST response can contain the forming bar. Use the clock from
        # before the request, even if file publication crosses a boundary.
        closed = [bar for bar in state.history if bar.start_ms + 60_000 <= state.history_retrieval_started_ms]
        if closed:
            atomic_write_bytes(
                csv_path.with_name(f"{state.instrument.symbol}.volume.bin"),
                encode_executed_volume_series(closed),
            )
        atomic_write_json(
            meta_path,
            {
                "schema_version": HISTORY_CACHE_SCHEMA,
                "bybit_symbol": state.instrument.symbol,
                "bars": len(state.history),
                "first_start_ms": state.history[0].start_ms,
                "last_start_ms": state.history[-1].start_ms,
                "missing_volume_epochs": [bar.start_ms // 1000 for bar in state.history if not bar.volume_observed],
                "sha256": hashlib.sha256(payload).hexdigest(),
                "written_at_ms": self.clock_ms(),
            },
        )

    def _healthy(self, state: FeedState, now_ms: int) -> bool:
        return (
            self.public_connected
            and state.history_ready
            and not state.fault
            and state.last_event_ms > 0
            and state.last_ticker_ms > 0
            # The quote carries its own timestamp because it has its own topic.
            and state.last_quote_ms > 0
            # Each clock is measured against the bound of its own feed: the
            # kline against Bybit's 1-60 s push cadence, ticker and quote
            # against the unchanged price-freshness bound.
            and now_ms - state.last_event_ms <= self.kline_stale_after_ms
            and now_ms - state.last_ticker_ms <= self.stale_after_ms
            and now_ms - state.last_quote_ms <= self.stale_after_ms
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
                "last_quote_ms": state.last_quote_ms,
                "history_generation": state.history_generation,
                "history_ready": state.history_ready,
                "bid": str(state.bid),
                "ask": str(state.ask),
                "bid_size": str(state.bid_size),
                "ask_size": str(state.ask_size),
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
        with self._lock:
            self.public_connected = connected
            if not connected:
                for state in self.states.values():
                    state.fault = "public_websocket_disconnected"
                    self._write_live(state)

    def recover_symbol(self, symbol: str) -> None:
        with self._lock:
            state = self.states[symbol]
            state.fault = ""
            self._write_live(state)

    def on_ticker(self, symbol: str, raw: dict[str, Any], *, event_ms: int) -> bool:
        with self._lock:
            state = self.states.get(symbol)
            if state is None:
                return False
            if event_ms <= 0 or event_ms - self.clock_ms() > self.max_future_skew_ms:
                state.fault = "invalid_ticker_timestamp"
                self._write_live(state)
                return False
            if event_ms <= state.last_ticker_ms:
                state.duplicates_rejected += 1
                state.fault = "duplicate_or_out_of_order_ticker"
                self._write_live(state)
                return False
            quoted = raw.get("bid1Price") not in (None, "") and raw.get("ask1Price") not in (None, "")
            last = dec(raw.get("lastPrice")) if raw.get("lastPrice") not in (None, "") else state.last
            if last <= 0:
                state.fault = "invalid_ticker"
                self._write_live(state)
                return False
            if quoted:
                # The REST ticker row and the non-Spot streams do carry a quote;
                # when one is present it must still be a valid two-sided quote.
                bid, ask = dec(raw["bid1Price"]), dec(raw["ask1Price"])
                if bid <= 0 or ask < bid:
                    state.fault = "invalid_ticker"
                    self._write_live(state)
                    return False
                state.bid, state.ask = bid, ask
                bid_size = dec(raw.get("bid1Size"), "-1")
                ask_size = dec(raw.get("ask1Size"), "-1")
                if bid_size >= 0:
                    state.bid_size = bid_size
                if ask_size >= 0:
                    state.ask_size = ask_size
                state.last_quote_ms = event_ms
            state.last = last
            state.last_ticker_ms = event_ms
            if state.fault in {
                "invalid_ticker",
                "invalid_ticker_timestamp",
                "duplicate_or_out_of_order_ticker",
            }:
                state.fault = ""
            if state.last_quote_ms <= 0:
                # Spot's tickers topic publishes no best bid/ask at all; until
                # orderbook.1 supplies one there is no executable quote, and
                # saying so by name keeps the diagnosis truthful.
                state.fault = "awaiting_orderbook_quote"
            self._write_live(state)
            return True

    def on_orderbook(self, symbol: str, raw: dict[str, Any], *, event_ms: int) -> bool:
        """Best bid/ask from ``orderbook.1``, the only Spot source of a quote.

        Bybit's Spot ``tickers`` topic carries 24h statistics and ``lastPrice``
        but no best bid/ask; those live on ``orderbook.1.{symbol}`` as the
        single top-of-book level.  The same freshness, ordering and validity
        discipline as ``on_ticker`` applies, on the quote's own clock.
        """

        with self._lock:
            state = self.states.get(symbol)
            if state is None:
                return False
            if event_ms <= 0 or event_ms - self.clock_ms() > self.max_future_skew_ms:
                state.fault = "invalid_quote_timestamp"
                self._write_live(state)
                return False
            if event_ms < state.last_quote_ms:
                state.out_of_order_rejected += 1
                state.fault = "duplicate_or_out_of_order_quote"
                self._write_live(state)
                return False
            bids, asks = raw.get("b"), raw.get("a")
            bid = dec(bids[0][0]) if isinstance(bids, list) and bids else state.bid
            ask = dec(asks[0][0]) if isinstance(asks, list) and asks else state.ask
            bid_size = _level_size(bids, state.bid_size)
            ask_size = _level_size(asks, state.ask_size)
            if bid <= 0 or ask < bid:
                # A one-sided delta is normal on the book; it only becomes a
                # fault once no complete quote has ever been established.
                if state.last_quote_ms <= 0:
                    state.fault = "awaiting_orderbook_quote"
                    self._write_live(state)
                return False
            state.bid, state.ask = bid, ask
            state.bid_size, state.ask_size = bid_size, ask_size
            state.last_quote_ms = event_ms
            if state.fault in {
                "awaiting_orderbook_quote",
                "invalid_quote_timestamp",
                "duplicate_or_out_of_order_quote",
            }:
                state.fault = ""
            self._write_live(state)
            return True

    def on_kline(self, symbol: str, raw: dict[str, Any], *, event_ms: int) -> bool:
        with self._lock:
            state = self.states.get(symbol)
            if state is None:
                return False
            if event_ms <= 0 or event_ms - self.clock_ms() > self.max_future_skew_ms:
                state.fault = "invalid_kline_timestamp"
                self._write_live(state)
                return False
            try:
                bar = Kline(
                    start_ms=int(raw["start"]),
                    open=dec(raw["open"]),
                    high=dec(raw["high"]),
                    low=dec(raw["low"]),
                    close=dec(raw["close"]),
                    volume=_executed_volume(raw["volume"]),
                    turnover=_executed_volume(raw["turnover"]),
                    confirmed=raw.get("confirm") is True,
                )
                bar.validate()
            except (KeyError, TypeError, ValueError):
                state.fault = "invalid_kline"
                self._write_live(state)
                return False
            latest_valid_boundary = (
                (self.clock_ms() + self.max_future_skew_ms) // 60_000
            ) * 60_000
            if bar.start_ms > latest_valid_boundary:
                state.fault = "invalid_kline_timestamp"
                self._write_live(state)
                return False
            # Feed-state ordering classification comes before the wall-clock
            # boundary heuristic: when a reported event reorders the stream,
            # that structural defect is the fault to name, and a clock-distance
            # heuristic must never mask it.
            prior = state.last_kline
            same_event_ms = event_ms == state.last_event_ms
            # At a minute rollover Bybit emits the closing bar and then the new
            # bar as two messages that share one ``ts`` (system generation time,
            # pushed every 1-60 s).  An equal event_ms is therefore accepted
            # exactly when it carries that proven shape: a confirmed prior bar
            # followed by its immediate successor minute.  Anything else that
            # reuses the previous event_ms is a replay, not a rollover.
            rollover = (
                prior is not None
                and same_event_ms
                and prior.confirmed
                and bar.start_ms == prior.start_ms + 60_000
            )
            if (
                event_ms < state.last_event_ms
                or (prior and bar.start_ms < prior.start_ms)
                or (same_event_ms and not rollover)
            ):
                if prior == bar and same_event_ms:
                    state.duplicates_rejected += 1
                    state.fault = "duplicate_kline"
                else:
                    state.out_of_order_rejected += 1
                    state.fault = "out_of_order_kline"
                self._write_live(state)
                return False
            if self.clock_ms() - bar.start_ms > self.max_live_bar_age_ms:
                state.fault = "stale_kline_boundary"
                self._write_live(state)
                return False
            if prior and bar.start_ms > prior.start_ms + 60_000:
                state.out_of_order_rejected += 1
                state.fault = "live_kline_gap"
                self._write_live(state)
                return False
            if bar.confirmed:
                previous = state.confirmed_volume_tail[-1] if state.confirmed_volume_tail else None
                if previous and bar.start_ms <= previous.start_ms:
                    if previous != bar:
                        state.fault = "conflicting_confirmed_volume"
                        self._write_live(state)
                        return False
                else:
                    tail = state.confirmed_volume_tail.copy()
                    tail.append(bar)
                    atomic_write_bytes(
                        self.market_dir / f"{symbol}.volume-tail.bin",
                        encode_executed_volume_series(tail),
                    )
                    state.confirmed_volume_tail = tail
            state.last_kline = bar
            state.last_event_ms = event_ms
            if state.fault in {
                "invalid_kline",
                "invalid_kline_timestamp",
                "stale_kline_boundary",
                "duplicate_kline",
                "out_of_order_kline",
                "conflicting_confirmed_volume",
            }:
                state.fault = ""
            self._write_live(state)
            return True

    def readiness(self, symbol: str, *, now_ms: int | None = None) -> tuple[bool, str]:
        with self._lock:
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

    def live_quote(self, symbol: str, *, now_ms: int | None = None) -> tuple[Decimal, Decimal] | None:
        """Best bid/ask only while the feed is fully ready; never a stale quote."""

        with self._lock:
            ready, _ = self.readiness(symbol, now_ms=now_ms)
            if not ready:
                return None
            state = self.states[symbol]
            return state.bid, state.ask
