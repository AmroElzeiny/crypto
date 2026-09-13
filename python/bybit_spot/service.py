from __future__ import annotations

import argparse
import importlib.util
import logging
import math
import os
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Mapping

from .account import BybitSpotAccount
from .config import (
    BybitConfig,
    ExecutionVenue,
    startup_banner,
    universe_refresh_lead_effective,
)
from .connectivity import ResilientWebSocket
from .correlation import (
    CORRELATION_SCHEMA_VERSION,
    CorrelationMatrix,
    build_matrix,
    returns_from_histories,
)
from .cost import FeeRateBook, TRADE_COST_MODEL_VERSION
from .execution import BybitSpotExecutionAdapter, ExecutionRejected
from .io import atomic_write_json, read_json
from .market_data import MarketDataBridge
from .models import Instrument, Ticker, UniverseSymbol
from .rest import BybitAPIError, BybitRestClient
from .state import BybitStateStore, managed_exposure_state
from .universe import UniverseBuilder
from .volume import (
    VOLUME_FEATURE_SCHEMA_VERSION,
    VolumeFeatures,
    assign_universe_ranks,
    compute_volume_features,
)


LOGGER = logging.getLogger("po3.bybit")

# Freshness allowance beyond ``universe_refresh_sec`` between two successful
# universe refreshes.  Refreshes start on the wall clock, but each finishes when
# its REST calls finish, so the gap between two completions moves by the
# difference of two durations.  Without an allowance that jitter alone could
# flip the manifest to ``universe_refresh_stale`` and block every new entry.
UNIVERSE_STALE_GRACE_SEC = 120
# A failed refresh leaves ``universe_fault`` set, which blocks new entries until
# a refresh succeeds; it is retried this soon rather than a whole interval later.
UNIVERSE_REFRESH_RETRY_SEC = 60


def next_universe_refresh_epoch(now_epoch: float, interval_sec: int, lead_sec: int) -> float:
    """The first scheduled universe refresh strictly after ``now_epoch``.

    Refreshes sit ``lead_sec`` before every ``interval_sec`` boundary of the UTC
    epoch.  With 900/300 they run at hh:10, hh:25, hh:40 and hh:55, so a coin
    that enters the ranking has five minutes to have its history fetched and
    imported into MT5 before the EA's scan at hh:00/15/30/45 reads it.  The lead
    is clamped by ``universe_refresh_lead_effective``.
    """

    interval = max(1, int(interval_sec))
    lead = universe_refresh_lead_effective(interval, lead_sec)
    return float((math.floor((now_epoch + lead) / interval) + 1) * interval - lead)


class ServiceStopping(RuntimeError):
    """The service is closing; outstanding market-data work is abandoned."""


class KlineRateLimiter:
    """Evenly spaced admission shared by every kline fetch in the process.

    Each caller reserves the next free slot under the lock and waits for it
    outside the lock, so concurrent bootstrap workers and a main-thread resync
    together never exceed ``rate_per_sec``.
    """

    def __init__(self, rate_per_sec: int, *, clock: Any = time.monotonic) -> None:
        self.interval = 1.0 / max(1, int(rate_per_sec))
        self._clock = clock
        self._next = 0.0
        self._lock = threading.Lock()

    def acquire(self, stop_event: threading.Event) -> None:
        with self._lock:
            now = self._clock()
            slot = max(now, self._next)
            self._next = slot + self.interval
        wait = slot - now
        if (wait > 0 and stop_event.wait(wait)) or stop_event.is_set():
            raise ServiceStopping("service_stopping")


class RateLimitedKlineSource:
    """Kline source with shared admission and a deadline on every page.

    A cold bootstrap is ~184 pages, and ``rest.klines`` turns ``timeout_sec``
    into the page's whole absolute deadline, so its first attempt's socket
    timeout spends all of it and the client's own retry budget can never run
    for a page.  Without a retry here one slow page anywhere in the sequence
    discards every page already fetched for that symbol and leaves it
    history-less until the next universe refresh starts again from zero.  A
    kline read is an idempotent public GET, so a page that failed on transport
    or with a venue-declared retryable error is re-requested -- each attempt
    re-admitted by the shared limiter and given a fresh deadline -- a bounded
    number of times.  Anything else, and the last failure, still raises.
    """

    PAGE_ATTEMPTS = 3

    def __init__(
        self,
        rest: Any,
        limiter: KlineRateLimiter,
        *,
        timeout_sec: float,
        stop_event: threading.Event,
    ) -> None:
        self.rest = rest
        self.limiter = limiter
        self.timeout_sec = timeout_sec
        self.stop_event = stop_event

    def klines(self, symbol: str, **kwargs: Any) -> list[list[str]]:
        attempt = 1
        while True:
            self.limiter.acquire(self.stop_event)
            try:
                return self.rest.klines(symbol, timeout_sec=self.timeout_sec, **kwargs)
            except (BybitAPIError, OSError) as exc:
                retryable = not isinstance(exc, BybitAPIError) or bool(exc.retryable)
                if not retryable or attempt >= self.PAGE_ATTEMPTS:
                    raise
                LOGGER.warning(
                    "[kline_page_retry] symbol=%s end_ms=%s attempt=%d/%d error=%s action=refetch_page",
                    symbol,
                    kwargs.get("end_ms"),
                    attempt,
                    self.PAGE_ATTEMPTS,
                    type(exc).__name__,
                )
                attempt += 1


class BybitBus:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bybit = root / "bybit"
        self.market = self.bybit / "market"
        self.requests = self.bybit / "execution_requests"
        self.processing = self.bybit / "execution_processing"
        self.responses = self.bybit / "execution_responses"
        self.rejected = self.bybit / "execution_rejected"
        self.config = root / "config"
        self.logs = root / "logs"

    def ensure(self) -> None:
        for path in (
            self.market,
            self.requests,
            self.processing,
            self.responses,
            self.rejected,
            self.config,
            self.logs,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def publish_venue(self, config: BybitConfig) -> None:
        atomic_write_json(
            self.config / "execution_venue.json",
            {
                "schema_version": "execution_venue_v1",
                "execution_venue": config.venue.value,
                "category": "spot" if config.enabled else "",
                "margin": False if config.enabled else None,
                "borrowing": False if config.enabled else None,
                "leverage": False if config.enabled else None,
                "generated_at_ms": int(time.time() * 1000),
            },
        )

    def claim_next(self) -> Path | None:
        for source in sorted(self.requests.glob("*.json"), key=lambda item: item.name):
            target = self.processing / source.name
            try:
                os.replace(source, target)
                return target
            except (FileNotFoundError, PermissionError, OSError):
                continue
        return None

    def recover_processing(self) -> None:
        for source in self.processing.glob("*.json"):
            target = self.requests / source.name
            if not target.exists():
                try:
                    os.replace(source, target)
                except OSError:
                    LOGGER.error("execution_request_recovery_failed file=%s", source.name)

    def finish(self, claimed: Path, payload: Mapping[str, Any], *, rejected: bool = False) -> Path:
        request_id = str(payload.get("request_id", claimed.stem))
        safe = "".join(ch for ch in request_id if ch.isalnum() or ch in "-_")[:160] or claimed.stem
        target = (self.rejected if rejected else self.responses) / f"{safe}.json"
        atomic_write_json(target, payload)
        claimed.unlink(missing_ok=True)
        return target


class BybitSpotService:
    # v2 adds the Part 2 manifest surface the EA now reads as authority: the
    # per-symbol fee rate and its provenance, the volume feature block, the
    # correlation policy and matrix, and the managed-exposure flags.  The bump
    # is what makes an EA built against v1 refuse this manifest outright instead
    # of parsing it for fields that were not there.
    UNIVERSE_SCHEMA = "bybit_spot_active_universe_v2"

    def __init__(self, config: BybitConfig, *, rest: BybitRestClient | None = None) -> None:
        self.config = config
        for line in startup_banner(config).splitlines():
            if line.startswith(("bybit_degraded_", "bybit_mainnet_")):
                LOGGER.warning(line)
            else:
                LOGGER.info(line)
        self.bus = BybitBus(config.bus_root)
        self.bus.ensure()
        self.bus.publish_venue(config)
        self.store = BybitStateStore(config.state_db)
        self.rest = rest or BybitRestClient(
            base_url=config.rest_url,
            api_key=config.api_key,
            api_secret=config.api_secret,
            timeout_sec=config.rest_timeout_sec,
            retries=config.rest_retries,
            recv_window_ms=config.recv_window_ms,
        )
        self.account = BybitSpotAccount(self.store, quote=config.quote)
        self.market = MarketDataBridge(
            self.bus.market,
            stale_after_sec=config.stale_after_sec,
            kline_stale_after_sec=config.kline_stale_after_sec,
        )
        # Real account fee rates (§3).  The configured estimates are only the
        # fallback until the first successful read, and every published cost
        # says which of the two it used.
        self.fees = FeeRateBook(
            self.rest,
            fallback_taker=config.estimated_taker_fee_rate,
            refresh_sec=config.fee_rate_refresh_sec,
        )
        self.volume_features: dict[str, VolumeFeatures] = {}
        self.correlation_matrix: CorrelationMatrix | None = None
        self.correlation_fault = "correlation_not_computed"
        self.instruments: dict[str, Instrument] = {}
        self.universe: list[UniverseSymbol] = []
        # Symbols the 24h turnover floor removed in the last refresh (R4).
        self.universe_excluded_low_turnover: tuple[str, ...] = ()
        self.universe_generation = 0
        self.service_instance_id = uuid.uuid4().hex
        self.last_universe_refresh_ms = 0
        self.universe_fault = "startup_universe_refresh_required"
        self.stop_event = threading.Event()
        # Set by the adapter when a websocket thread observes something only
        # the main loop may act on (a protection went terminal mid-exit), so
        # that action does not wait out a full poll interval.
        self.wake_event = threading.Event()
        self.adapter = BybitSpotExecutionAdapter(
            self.rest,
            self.store,
            self.account,
            self.instruments,
            fee_rate=config.estimated_taker_fee_rate,
            slippage_rate=config.estimated_slippage_rate,
            fee_book=self.fees,
            exit_slippage_multiplier=config.cost_slippage_exit_multiplier,
            max_total_cost_r=config.max_total_cost_r,
            balance_fallback_enabled=config.use_max_balance_on_risk_shortfall,
            balance_fallback_pct=config.max_balance_fallback_pct,
            order_split_enabled=config.order_split_enabled,
            max_child_order_notional=config.max_child_order_notional,
            max_child_orders=config.max_child_orders,
            max_open_trades=config.max_open_trades,
            price_provider=self.market.live_quote,
            market_protection_mode=config.market_protection_mode,
            protection_deadline_ms=config.protection_deadline_sec * 1000,
            unprotected_max_ms=config.unprotected_max_sec * 1000,
            reconcile_min_lookback_ms=config.reconcile_min_lookback_sec * 1000,
            wake=self.wake_event.set,
            penalty_enabled=config.penalty_enabled,
            outcome_dir=self.bus.bybit / "trade_outcomes",
        )
        self.kline_source = RateLimitedKlineSource(
            self.rest,
            KlineRateLimiter(config.kline_rate_limit_per_sec),
            timeout_sec=config.kline_rest_timeout_sec,
            stop_event=self.stop_event,
        )
        self._bootstrap_lock = threading.Lock()
        self._bootstrap_pool: ThreadPoolExecutor | None = None
        self._bootstrap_inflight: dict[str, Future[None]] = {}
        self.reconcile_requested = True
        self.public_resync_requested = False
        self.public_resync_attempt = 0
        self.next_public_resync_monotonic = 0.0
        self.public_ws: ResilientWebSocket | None = None
        self.private_ws: ResilientWebSocket | None = None
        self._threads: list[threading.Thread] = []

    def close(self) -> None:
        self.stop_event.set()
        self.wake_event.set()
        for connection in (self.public_ws, self.private_ws):
            if connection:
                connection.close()
        with self._bootstrap_lock:
            pool, self._bootstrap_pool = self._bootstrap_pool, None
        if pool is not None:
            # Workers stop at their next rate-limiter admission; at most one
            # page per worker is still in flight, bounded by its own deadline.
            pool.shutdown(wait=True, cancel_futures=True)
        for thread in self._threads:
            thread.join(timeout=5)
        self.store.close()

    def _bootstrap_symbol(self, instrument: Instrument) -> None:
        started = time.monotonic()
        try:
            state = self.market.bootstrap(
                self.kline_source,
                instrument,
                bars_required=self.config.history_m1_bars,
            )
            LOGGER.info(
                "history_bootstrap_complete symbol=%s origin=%s bars=%d rest_pages=%d elapsed_ms=%d",
                instrument.symbol,
                state.history_origin,
                len(state.history),
                state.history_rest_pages,
                int((time.monotonic() - started) * 1000),
            )
        except ServiceStopping:
            return
        except Exception as exc:
            # ``insufficient_history`` is a deterministic exclusion, not a
            # transport failure: a coin listed after the M1 window can never
            # satisfy it, so an operator scanning ERRORs for real faults must
            # not find it there.  The message carries the counts, so it is the
            # diagnosis; the bare exception name was not.
            message = str(exc) or type(exc).__name__
            if str(exc).startswith("insufficient_history:"):
                self.market.set_fault(instrument.symbol, f"history_bootstrap_excluded:{message}")
                LOGGER.warning(
                    "history_bootstrap_excluded symbol=%s reason=%s",
                    instrument.symbol,
                    message,
                )
            else:
                self.market.set_fault(
                    instrument.symbol,
                    f"history_bootstrap_failed:{type(exc).__name__}:{message}",
                )
                LOGGER.error(
                    "history_bootstrap_failed symbol=%s error=%s message=%s",
                    instrument.symbol,
                    type(exc).__name__,
                    message,
                )
        finally:
            with self._bootstrap_lock:
                self._bootstrap_inflight.pop(instrument.symbol, None)

    def _submit_history_bootstrap(self, instruments: list[Instrument]) -> list[Future[None]]:
        """Bootstrap on a bounded pool; a symbol already loading is not resubmitted."""

        futures: list[Future[None]] = []
        # Submission and registration happen under the same lock the worker
        # takes to deregister, so a fast worker can never deregister first.
        with self._bootstrap_lock:
            if self.stop_event.is_set():
                return futures
            if self._bootstrap_pool is None:
                self._bootstrap_pool = ThreadPoolExecutor(
                    max_workers=self.config.kline_bootstrap_concurrency,
                    thread_name_prefix="bybit-kline-bootstrap",
                )
            for instrument in instruments:
                future = self._bootstrap_inflight.get(instrument.symbol)
                if future is None:
                    future = self._bootstrap_pool.submit(self._bootstrap_symbol, instrument)
                    self._bootstrap_inflight[instrument.symbol] = future
                futures.append(future)
        return futures

    def refresh_universe(self, *, block_on_history: bool = True) -> list[UniverseSymbol]:
        """Rebuild the universe; history for new symbols loads concurrently.

        ``block_on_history=False`` is the running service's mode: the main
        loop owns protection maintenance and must not stall behind market-data
        bootstrap, so a new symbol simply stays not-ready until it finishes.
        """

        managed_symbols = self.store.managed_symbols()
        previous_instruments = dict(self.instruments)
        try:
            instruments = [Instrument.from_api(row) for row in self.rest.instruments()]
            tickers = [Ticker.from_api(row) for row in self.rest.tickers()]
        except Exception as exc:
            self.universe_fault = f"universe_refresh_failed:{type(exc).__name__}"
            if self.universe:
                self.publish_manifest()
            raise
        returned_symbols = {item.symbol for item in instruments}
        for symbol in sorted(managed_symbols - returned_symbols):
            prior = previous_instruments.get(symbol)
            if prior is not None and prior.metadata_complete:
                instruments.append(replace(prior, status="ManagedOnlyMissingFromCatalog"))
        self.instruments.clear()
        self.instruments.update({item.symbol: item for item in instruments})
        builder = UniverseBuilder(
            quote=self.config.quote,
            top_gainers=self.config.top_gainers if self.config.scan_enabled else 0,
            top_losers=self.config.top_losers if self.config.scan_enabled else 0,
            top_volume=self.config.top_volume if self.config.scan_enabled else 0,
            excluded=self.config.universe_exclude,
            min_turnover_24h=self.config.universe_min_turnover_24h,
        )
        universe = builder.build(
            instruments,
            tickers,
            managed_symbols=managed_symbols,
        )
        self.universe_excluded_low_turnover = builder.excluded_low_turnover
        LOGGER.info(
            "[universe_turnover_filter] min=%s excluded=%d sample=%s",
            self.config.universe_min_turnover_24h,
            len(builder.excluded_low_turnover),
            ",".join(builder.excluded_low_turnover[:10]) or "none",
        )
        previous = {row.instrument.symbol: row for row in self.universe}
        pending: list[Instrument] = []
        for row in universe:
            state = self.market.register(row.instrument)
            old = previous.get(row.instrument.symbol)
            if old:
                row.history_ready = old.history_ready
                row.feed_healthy = old.feed_healthy
                row.last_market_ms = old.last_market_ms
            if not state.history_ready:
                pending.append(row.instrument)
        futures = self._submit_history_bootstrap(pending)
        if block_on_history:
            for future in futures:
                future.result()
        for row in universe:
            row.history_ready = self.market.states[row.instrument.symbol].history_ready
        self.universe = universe
        self.universe_generation += 1
        self.last_universe_refresh_ms = int(time.time() * 1000)
        self.universe_fault = ""
        self.refresh_fee_rates()
        self.recompute_volume_features()
        self.recompute_correlation()
        if self.public_ws:
            self.public_ws.update_topics(self._public_topics())
        self.publish_manifest()
        return universe

    def refresh_fee_rates(self) -> bool:
        """Read the account fee table; a failure degrades, it does not raise.

        The universe must keep publishing when the fee endpoint is unavailable,
        because blocking every symbol on a fee read would turn a cost-model
        outage into a market-data outage.  What the manifest does instead is
        say ``fee_rate_source=configured_fallback`` plus the fault, and §9
        classifies that as ``fee_rate_unavailable`` rather than folding it into
        any other failure.
        """

        try:
            updated = self.fees.refresh()
        except Exception as exc:  # defensive: FeeRateBook already traps REST
            self.fees.fault = f"fee_rate_unavailable:{type(exc).__name__}"
            return False
        if updated:
            LOGGER.info(
                "bybit_fee_rates_refreshed symbols=%d fetched_at_ms=%d source=%s",
                self.fees.symbol_count,
                self.fees.fetched_at_ms,
                "v5_account_fee_rate",
            )
        elif self.fees.fault:
            LOGGER.warning("bybit_fee_rate_unavailable reason=%s", self.fees.fault)
        return updated

    def recompute_volume_features(self) -> dict[str, VolumeFeatures]:
        """Derive every symbol's volume evidence and rank it universe-wide."""

        computed = []
        for row in self.universe:
            symbol = row.instrument.symbol
            state = self.market.states.get(symbol)
            computed.append(
                compute_volume_features(
                    symbol,
                    state.history if state else (),
                    row.ticker,
                )
            )
        active = [
            row.instrument.symbol
            for row in self.universe
            if row.active_universe and not row.managed_only
        ]
        self.volume_features = assign_universe_ranks(computed, active_symbols=active)
        return self.volume_features

    def recompute_correlation(self) -> CorrelationMatrix | None:
        """Build the pairwise return-correlation matrix for the active set.

        Disabled by configuration is *not* the same as unmeasurable: the first
        publishes no matrix and says the filter is off, the second publishes a
        matrix whose unmeasurable pairs are simply absent.  The EA distinguishes
        them, because "the operator turned this off" and "we do not know" must
        not produce the same trading behaviour.
        """

        if not self.config.correlation_enabled:
            self.correlation_matrix = None
            self.correlation_fault = "correlation_disabled_by_configuration"
            return None
        histories = {}
        for row in self.universe:
            state = self.market.states.get(row.instrument.symbol)
            if state is not None and state.history_ready:
                histories[row.instrument.symbol] = state.history
        if not histories:
            self.correlation_matrix = None
            self.correlation_fault = "correlation_data_insufficient:no_history_ready"
            return None
        try:
            returns = returns_from_histories(histories, timeframe=self.config.correlation_tf)
            self.correlation_matrix = build_matrix(
                returns,
                timeframe=self.config.correlation_tf,
                lookback_bars=self.config.correlation_lookback,
                min_samples=self.config.correlation_min_samples,
                threshold=self.config.correlation_threshold,
                generated_at_ms=int(time.time() * 1000),
            )
        except Exception as exc:
            self.correlation_matrix = None
            self.correlation_fault = f"correlation_compute_failed:{type(exc).__name__}"
            LOGGER.error("correlation_compute_failed error=%s", type(exc).__name__)
            return None
        self.correlation_fault = ""
        matrix = self.correlation_matrix
        LOGGER.info(
            "correlation_matrix_built symbols=%d measurable_pairs=%d unavailable_symbols=%d"
            " tf=%s lookback=%d min_samples=%d threshold=%s",
            len(matrix.symbols),
            sum(1 for pair in matrix.pairs if pair.state == "OK"),
            len(matrix.unavailable_symbols),
            matrix.timeframe,
            matrix.lookback_bars,
            matrix.min_samples,
            matrix.threshold,
        )
        return matrix

    def _public_topics(self) -> tuple[str, ...]:
        topics: list[str] = []
        for row in self.universe:
            # orderbook.1 is the only Spot public source of best bid/ask; the
            # tickers topic carries 24h statistics and lastPrice but no quote.
            topics.extend((
                f"tickers.{row.instrument.symbol}",
                f"orderbook.1.{row.instrument.symbol}",
                f"kline.1.{row.instrument.symbol}",
            ))
        return tuple(topics)

    def publish_manifest(self) -> Path:
        now_ms = int(time.time() * 1000)
        # Keep the cross-process venue contract fresh.  MQL refuses a conflicting
        # fresh selection, eliminating two independent execution authorities.
        self.bus.publish_venue(self.config)
        universe_fresh = (
            not self.universe_fault
            and self.last_universe_refresh_ms > 0
            and now_ms - self.last_universe_refresh_ms
            <= (self.config.universe_refresh_sec + UNIVERSE_STALE_GRACE_SEC) * 1000
        )
        protection_pending = bool(self.store.open_protection_obligations())
        execution_ready = (
            universe_fresh
            and self.adapter.private_connected
            and self.adapter.reconciliation_complete
            and not self.store.has_ambiguity()
            and self.account.reconciled
            and not protection_pending
        )
        exposure = self.store.exposure_by_symbol()
        rows = []
        for row in self.universe:
            symbol = row.instrument.symbol
            ready, _ = self.market.readiness(symbol, now_ms=now_ms)
            state = self.market.states[symbol]
            row.history_ready = state.history_ready
            row.feed_healthy = ready
            row.last_market_ms = min(state.last_event_ms, state.last_ticker_ms)
            row.allow_new_entries = bool(row.active_universe and ready and execution_ready)
            item = row.manifest_row()
            item["history_file"] = f"{symbol}.history.csv"
            item["live_file"] = f"{symbol}.live.json"
            item["history_generation"] = state.history_generation
            item["estimated_taker_fee_rate"] = str(self.config.estimated_taker_fee_rate)
            item["estimated_slippage_rate"] = str(self.config.estimated_slippage_rate)
            # §3: the account's real rates, with their provenance beside them.
            # The EA prices its cost gate from these and never from a constant.
            item.update(self.fees.rates(symbol).manifest_fields())
            # §1: deterministic, code-owned volume evidence.
            features = self.volume_features.get(symbol)
            if features is not None:
                item.update(features.manifest_fields())
            else:
                item["volume_feature_schema_version"] = VOLUME_FEATURE_SCHEMA_VERSION
                item["volume_feature_state"] = "UNAVAILABLE"
            # §2/§7: what the strategy already owns on this symbol.
            state_row = exposure.get(symbol, {})
            item["strategy_managed_qty"] = str(state_row.get("managed_qty", "0"))
            item["has_managed_exposure"] = bool(state_row.get("has_managed_exposure", False))
            item["has_active_entry_order"] = bool(state_row.get("has_active_entry_order", False))
            item["managed_exposure_state"] = managed_exposure_state(
                item["has_managed_exposure"], item["has_active_entry_order"]
            )
            # Top-of-book depth, for the EA's market-impact term.  Published as
            # measured or as zero-with-a-state; never inferred from the price.
            item["bid_size"] = str(state.bid_size)
            item["ask_size"] = str(state.ask_size)
            item["quote_depth_state"] = (
                "OK" if state.bid_size > 0 and state.ask_size > 0 else "UNAVAILABLE"
            )
            rows.append(item)
        correlation = (
            self.correlation_matrix.as_payload()
            if self.correlation_matrix is not None
            else {
                "schema_version": CORRELATION_SCHEMA_VERSION,
                "timeframe": self.config.correlation_tf,
                "lookback_bars": self.config.correlation_lookback,
                "min_samples": self.config.correlation_min_samples,
                "threshold": str(self.config.correlation_threshold),
                "generated_at_ms": 0,
                "basis": "log_returns",
                "symbols": [],
                "unavailable_symbols": [],
                "pairs": [],
            }
        )
        correlation["fault"] = self.correlation_fault
        payload = {
            "schema_version": self.UNIVERSE_SCHEMA,
            "venue": "BYBIT",
            "category": "spot",
            "quote": self.config.quote,
            "generation": self.universe_generation,
            "service_instance_id": self.service_instance_id,
            "generated_at_ms": now_ms,
            "refresh_sec": self.config.universe_refresh_sec,
            "last_universe_refresh_ms": self.last_universe_refresh_ms,
            "universe_fresh": universe_fresh,
            "universe_fault": self.universe_fault,
            "public_connected": self.market.public_connected,
            "private_connected": self.adapter.private_connected,
            "account_reconciled": self.account.reconciled,
            "reconciliation_complete": self.adapter.reconciliation_complete,
            "new_entries_blocked": not execution_ready,
            "block_reason": (
                self.universe_fault
                or ("universe_refresh_stale" if not universe_fresh else "")
                or (
                    self.adapter.reconciliation_reason
                    if not execution_ready and self.adapter.reconciliation_reason
                    else ""
                )
                or ("native_protection_pending_blocks_new_exposure" if protection_pending else "")
            ),
            # --- Part 2 additions, all deterministic and code-owned ---------
            "volume_feature_schema_version": VOLUME_FEATURE_SCHEMA_VERSION,
            "cost_model_version": TRADE_COST_MODEL_VERSION,
            "fee_rate_available": self.fees.available,
            "fee_rate_fault": self.fees.fault,
            "fee_rate_fetched_at_ms": self.fees.fetched_at_ms,
            "max_total_cost_r": str(self.config.max_total_cost_r),
            "exit_slippage_multiplier": str(self.config.cost_slippage_exit_multiplier),
            # R4: the liquidity floor applied before every ranking (0 = off).
            "min_turnover_24h": str(self.config.universe_min_turnover_24h),
            "excluded_low_turnover_count": len(self.universe_excluded_low_turnover),
            "correlation_policy": self.config.correlation_policy(),
            "correlation": correlation,
            "symbols": rows,
        }
        target = self.bus.bybit / "active_universe.json"
        atomic_write_json(target, payload)
        return target

    def _on_public_connected(self, connected: bool) -> None:
        reconnecting = connected and any(
            state.fault == "public_websocket_disconnected"
            for state in self.market.states.values()
        )
        self.market.set_connected(connected)
        if connected:
            if reconnecting:
                # A disconnect can span one or more bars. Keep every symbol
                # blocked until REST closes the gap and fresh WS events arrive.
                self.public_resync_requested = True
                self.public_resync_attempt = 0
                self.next_public_resync_monotonic = 0.0
            else:
                for symbol in self.market.states:
                    self.market.recover_symbol(symbol)
        self.publish_manifest()

    def _resync_public_market(self) -> None:
        self.public_resync_requested = False
        failed = False
        for row in self.universe:
            state = self.market.states[row.instrument.symbol]
            if state.fault not in {"public_websocket_disconnected", "live_kline_gap"} and not state.fault.startswith(
                "reconnect_resync_failed:"
            ):
                continue
            if not state.history_ready:
                # Its bootstrap is pending or failed; a bootstrap produces a
                # complete fresh history, so there is no tail to stitch.
                continue
            try:
                self.market.resync(self.kline_source, row.instrument)
            except Exception as exc:
                failed = True
                state.fault = f"reconnect_resync_failed:{type(exc).__name__}"
                LOGGER.error(
                    "market_reconnect_resync_failed symbol=%s error=%s",
                    row.instrument.symbol,
                    type(exc).__name__,
                )
        if failed:
            self.public_resync_attempt += 1
            self.next_public_resync_monotonic = time.monotonic() + min(
                30.0, 0.5 * (2 ** min(self.public_resync_attempt, 6))
            )
            self.public_resync_requested = True
        else:
            self.public_resync_attempt = 0
            self.next_public_resync_monotonic = 0.0
        self.publish_manifest()

    def _on_private_connected(self, connected: bool) -> None:
        self.adapter.set_private_connected(connected)
        if connected:
            self.reconcile_requested = True
        self.publish_manifest()

    def _on_public_payload(self, payload: dict[str, Any]) -> None:
        topic = str(payload.get("topic", ""))
        data = payload.get("data")
        try:
            event_ms = int(payload.get("ts", int(time.time() * 1000)))
        except (TypeError, ValueError):
            event_ms = 0
        rows = data if isinstance(data, list) else [data]
        if topic.startswith("tickers."):
            symbol = topic.split(".", 1)[1]
            for row in rows:
                if isinstance(row, dict):
                    self.market.on_ticker(symbol, row, event_ms=event_ms)
        elif topic.startswith("orderbook.1."):
            symbol = topic.split(".", 2)[2]
            for row in rows:
                if isinstance(row, dict):
                    self.market.on_orderbook(symbol, row, event_ms=event_ms)
        elif topic.startswith("kline.1."):
            symbol = topic.split(".", 2)[2]
            for row in rows:
                if isinstance(row, dict):
                    self.market.on_kline(symbol, row, event_ms=event_ms)
            state = self.market.states.get(symbol)
            if state is not None and state.fault == "live_kline_gap":
                self.public_resync_requested = True
                self.public_resync_attempt = 0
                self.next_public_resync_monotonic = 0.0

    def _on_private_payload(self, payload: dict[str, Any]) -> None:
        topic = str(payload.get("topic", ""))
        data = payload.get("data")
        rows = data if isinstance(data, list) else [data]
        if topic in {"order", "order.spot"}:
            for row in rows:
                if isinstance(row, dict):
                    try:
                        self.adapter.on_order(row)
                    except Exception as exc:
                        self.adapter.reconciliation_complete = False
                        self.adapter.reconciliation_reason = (
                            f"invalid_private_order_event:{type(exc).__name__}"
                        )
        elif topic in {"execution", "execution.spot"}:
            for row in rows:
                if isinstance(row, dict):
                    try:
                        self.adapter.on_execution(row)
                    except Exception as exc:
                        self.adapter.reconciliation_complete = False
                        self.adapter.reconciliation_reason = (
                            f"invalid_private_execution_event:{type(exc).__name__}"
                        )
        elif topic == "wallet":
            for row in rows:
                if isinstance(row, Mapping):
                    try:
                        self.account.update_wallet(row)
                    except Exception:
                        self.adapter.reconciliation_complete = False
                        self.adapter.reconciliation_reason = "wallet_event_invalid"
        if self.adapter.private_connected and not self.adapter.reconciliation_complete:
            # A later child-order/execution event can resolve a short-lived
            # protection ambiguity. Reconcile once from REST before reopening
            # entries; do not trust event ordering alone.
            self.reconcile_requested = True
        self.publish_manifest()

    def start_websockets(self) -> None:
        self.public_ws = ResilientWebSocket(
            url=self.config.public_ws_url,
            topics=self._public_topics(),
            on_payload=self._on_public_payload,
            on_connected=self._on_public_connected,
            on_reconnect=lambda: setattr(self, "public_resync_requested", True),
        )
        self.private_ws = ResilientWebSocket(
            url=self.config.private_ws_url,
            topics=("order.spot", "execution.spot", "wallet"),
            on_payload=self._on_private_payload,
            on_connected=self._on_private_connected,
            api_key=self.config.api_key,
            api_secret=self.config.api_secret,
            private=True,
            on_reconnect=lambda: setattr(self, "reconcile_requested", True),
        )
        for name, connection in (("public", self.public_ws), ("private", self.private_ws)):
            thread = threading.Thread(
                target=connection.run,
                args=(self.stop_event,),
                name=f"bybit-{name}-ws",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

    def reconcile(self) -> dict[str, Any]:
        result = self.adapter.reconcile()
        self.reconcile_requested = False
        self.publish_manifest()
        return result

    def process_one_request(self) -> bool:
        claimed = self.bus.claim_next()
        if claimed is None:
            return False
        try:
            request = read_json(claimed)
            response = self.adapter.submit_approved_plan(request)
            self.bus.finish(claimed, response, rejected=response.get("state") == "REJECTED")
            LOGGER.info(
                "execution_request_processed request_id=%s execution_id=%s state=%s",
                response.get("request_id", ""),
                response.get("execution_id", ""),
                response.get("state", ""),
            )
        except Exception as exc:
            try:
                raw = read_json(claimed)
            except Exception:
                raw = {}
            broker_attempted = bool(getattr(exc, "broker_submission_attempted", False))
            rejection = {
                "schema_version": BybitSpotExecutionAdapter.RESPONSE_SCHEMA_VERSION,
                "venue": "BYBIT",
                "category": "spot",
                "request_id": str(raw.get("request_id", claimed.stem)),
                "state": "AMBIGUOUS" if broker_attempted else "REJECTED",
                "reason": str(exc),
                "broker_submission_attempted": broker_attempted,
                "reconciliation_required": broker_attempted,
            }
            self.bus.finish(claimed, rejection, rejected=True)
            LOGGER.error(
                "execution_request_rejected request_id=%s reason=%s",
                rejection["request_id"],
                type(exc).__name__,
            )
        return True

    def _schedule_universe_refresh(self) -> float:
        """Monotonic deadline of the next wall-clock-aligned universe refresh.

        The deadline is recomputed from the wall clock after every refresh, so
        the cadence never drifts by the length of the refreshes themselves.
        """

        wall_now = time.time()
        due_epoch = next_universe_refresh_epoch(
            wall_now,
            self.config.universe_refresh_sec,
            self.config.universe_refresh_lead_sec,
        )
        LOGGER.info(
            "universe_refresh_scheduled next_utc=%s in_sec=%.1f interval_sec=%d lead_sec=%d"
            " stale_grace_sec=%d",
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(due_epoch)),
            due_epoch - wall_now,
            self.config.universe_refresh_sec,
            universe_refresh_lead_effective(
                self.config.universe_refresh_sec, self.config.universe_refresh_lead_sec
            ),
            UNIVERSE_STALE_GRACE_SEC,
        )
        return time.monotonic() + (due_epoch - wall_now)

    def _schedule_universe_retry(self) -> float:
        """A failed refresh is retried soon, and never later than its next slot."""

        wall_now = time.time()
        due_epoch = next_universe_refresh_epoch(
            wall_now,
            self.config.universe_refresh_sec,
            self.config.universe_refresh_lead_sec,
        )
        delay = min(float(UNIVERSE_REFRESH_RETRY_SEC), due_epoch - wall_now)
        LOGGER.warning(
            "universe_refresh_retry_scheduled in_sec=%.1f fault=%s", delay, self.universe_fault
        )
        return time.monotonic() + delay

    def run(self) -> None:
        if self.config.venue is ExecutionVenue.MT5:
            LOGGER.info("bybit_service_disabled execution_venue=MT5")
            return
        self.bus.recover_processing()
        # Non-blocking even at startup: a restart with open positions must
        # reach reconciliation and protection maintenance without first
        # waiting for every symbol's history.  Symbols stay not-ready until
        # their bootstrap completes.
        self.refresh_universe(block_on_history=False)
        self.start_websockets()
        next_refresh = self._schedule_universe_refresh()
        next_manifest = 0.0
        while not self.stop_event.is_set():
            if (
                self.public_resync_requested
                and self.market.public_connected
                and time.monotonic() >= self.next_public_resync_monotonic
            ):
                self._resync_public_market()
            if self.reconcile_requested and self.adapter.private_connected:
                try:
                    self.reconcile()
                except Exception as exc:
                    self.adapter.reconciliation_complete = False
                    self.adapter.reconciliation_reason = f"reconciliation_failed:{type(exc).__name__}"
            if self.adapter.private_connected:
                # Degraded market positions need a main-thread owner: arming
                # and reading back native stops, deadline enforcement and the
                # strategy-managed take profit.  Placement never runs on a
                # websocket thread.
                try:
                    maintenance = self.adapter.maintain()
                    if maintenance.get("reconcile_requested"):
                        self.reconcile_requested = True
                except Exception as exc:
                    LOGGER.error("protection_maintenance_failed error=%s", type(exc).__name__)
                    self.adapter.reconciliation_complete = False
                    self.adapter.reconciliation_reason = (
                        f"protection_maintenance_failed:{type(exc).__name__}"
                    )
            now = time.monotonic()
            if now >= next_refresh:
                try:
                    self.refresh_universe(block_on_history=False)
                except Exception as exc:
                    LOGGER.error("universe_refresh_failed error=%s", type(exc).__name__)
                    next_refresh = self._schedule_universe_retry()
                else:
                    next_refresh = self._schedule_universe_refresh()
            if now >= next_manifest:
                self.publish_manifest()
                next_manifest = now + 1.0
            if not self.process_one_request():
                # A wake raised while this iteration ran stays set, so the
                # next wait returns at once instead of losing it.
                if self.wake_event.wait(self.config.poll_ms / 1000):
                    self.wake_event.clear()


def configure_logging(bus: BybitBus) -> None:
    bus.ensure()
    handler = RotatingFileHandler(
        bus.logs / "bybit_spot.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.handlers.clear()
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


REQUIREMENTS_FILE = Path(__file__).resolve().parents[1] / "requirements.txt"
# Third-party modules the service cannot run without, with the distribution that
# provides each.  tests/test_dependency_declarations.py keeps this list, the
# imports under bybit_spot/, and python/requirements.txt in agreement.
RUNTIME_DEPENDENCIES: tuple[tuple[str, str], ...] = (("websocket", "websocket-client"),)


class MissingRuntimeDependency(RuntimeError):
    """A declared runtime dependency is not importable by this interpreter."""


def check_runtime_dependencies(find_spec: Any = None) -> None:
    """Fail before any exchange or bus activity when a dependency is missing.

    Without this the service started, published a manifest, and only failed
    inside the private-stream thread (``websocket_client_dependency_missing``),
    after the operator had been told it was running.
    """

    lookup = find_spec or importlib.util.find_spec
    missing = [dist for module, dist in RUNTIME_DEPENDENCIES if lookup(module) is None]
    if missing:
        raise MissingRuntimeDependency(
            "bybit_spot_runtime_dependency_missing: "
            + ", ".join(missing)
            + f" is not installed for {sys.executable}; install the declared dependencies with: "
            + f'"{sys.executable}" -m pip install -r "{REQUIREMENTS_FILE}"'
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="PO3 Bybit Spot authority service")
    parser.add_argument("--once", action="store_true", help="Refresh, reconcile, process at most one request, then exit")
    args = parser.parse_args()
    try:
        check_runtime_dependencies()
    except MissingRuntimeDependency as exc:
        print(str(exc), file=sys.stderr)
        return 2
    config = BybitConfig.from_env()
    # Configure the file log first so the startup banner (environment URLs and
    # the degraded-protection notice) is recorded, not dropped.
    configure_logging(BybitBus(config.bus_root))
    service = BybitSpotService(config)
    try:
        if args.once:
            if config.enabled:
                service.bus.recover_processing()
                service.refresh_universe()
                # Private websocket is authoritative; one-shot mode can only
                # publish market metadata and intentionally cannot trade.
                service.process_one_request()
            return 0
        service.run()
        return 0
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
