from __future__ import annotations

import json
import logging
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

from bybit_spot.config import BybitConfig, BybitEnvironment, ExecutionVenue
from bybit_spot.io import atomic_write_json
from bybit_spot.rest import BybitAPIError, BybitDeadlineExceeded
from bybit_spot.service import (
    BybitSpotService,
    KlineRateLimiter,
    RateLimitedKlineSource,
    ServiceStopping,
)
from tests.test_bybit_spot_universe_market import HistorySource, instrument, raw_bar


class EndToEndRest:
    def __init__(self) -> None:
        minute = int(time.time() * 1000) // 60_000 * 60_000
        self.history = [
            [str(minute - offset), "100", "101", "99", "100", "10", "1000"]
            for offset in (180_000, 120_000, 60_000)
        ]
        self.orders: list[dict[str, Any]] = []
        self.execution_rows: list[dict[str, Any]] = []
        self.place_calls: list[dict[str, Any]] = []

    def instruments(self) -> list[dict[str, Any]]:
        return [{
            "symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT", "status": "Trading",
            "priceFilter": {"tickSize": "0.1"},
            "lotSizeFilter": {
                "qtyStep": "0.001", "minOrderQty": "0.001", "maxLimitOrderQty": "10",
                "maxMarketOrderQty": "5", "minOrderAmt": "5",
            },
        }]

    def tickers(self) -> list[dict[str, Any]]:
        return [{
            "symbol": "BTCUSDT", "price24hPcnt": "0.1", "turnover24h": "1000000",
            "volume24h": "10000", "lastPrice": "100", "bid1Price": "99.9", "ask1Price": "100",
        }]

    def klines(self, _symbol: str, **kwargs: Any) -> list[list[str]]:
        end = kwargs.get("end_ms")
        rows = self.history if end is None else [row for row in self.history if int(row[0]) <= int(end)]
        return list(reversed(rows))

    def wallet_balance(self) -> dict[str, Any]:
        return {"coin": [
            {"coin": "USDT", "walletBalance": "1000", "locked": "0", "borrowAmount": "0", "spotBorrow": "0"},
            {"coin": "BTC", "walletBalance": "2", "locked": "0", "borrowAmount": "0", "spotBorrow": "0"},
        ]}

    def open_orders(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return list(self.orders)

    def order_history(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    def executions(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return list(self.execution_rows)

    def place_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        clean = dict(payload)
        self.place_calls.append(clean)
        order_id = f"order-{len(self.place_calls)}"
        self.orders.append({**clean, "orderId": order_id, "orderStatus": "New", "cumExecQty": "0"})
        return {"retCode": 0, "result": {"orderId": order_id, "orderLinkId": clean["orderLinkId"]}}

    def cancel_spot_order(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
        return {"retCode": 0, "result": {}}

    def amend_spot_order(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
        return {"retCode": 0, "result": {}}


def config(tmp_path: Path) -> BybitConfig:
    bus = tmp_path / "PO3_AI_BUS"
    return BybitConfig(
        venue=ExecutionVenue.BYBIT, api_key="test-key", api_secret="test-secret",
        environment=BybitEnvironment.TESTNET,
        scan_enabled=True, quote="USDT", top_gainers=10, top_losers=10, top_volume=10,
        universe_refresh_sec=300, universe_exclude=frozenset(), history_m1_bars=3,
        stale_after_sec=15, rest_timeout_sec=1, rest_retries=0, recv_window_ms=5000,
        poll_ms=50, estimated_taker_fee_rate=Decimal("0.001"),
        estimated_slippage_rate=Decimal("0.001"),
        max_open_trades=55, bus_root=bus, state_db=bus / "bybit" / "state" / "state.sqlite3",
    )


def approved_request(expires_ms: int) -> dict[str, Any]:
    return {
        "schema_version": "bybit_spot_execution_request_v1", "venue": "BYBIT", "category": "spot",
        "request_id": "mql-e2e-request", "system_request_id": "ai-e2e-request",
        "candidate_hash": "candidate-e2e", "execution_fingerprint": "fingerprint-e2e",
        "action": "OPEN", "side": "BUY", "order_type": "LIMIT",
        "bybit_symbol": "BTCUSDT", "mt5_symbol": "BYBIT_BTCUSDT",
        "entry": "100", "stop_loss": "90", "take_profit": "120", "expires_at_ms": expires_ms,
        "risk": {"money": "10", "percent": "1", "max_percent": "2.5",
                 "multipliers": {"strategy": "1", "ai": "0.5"}},
    }


def test_manifest_plan_fill_protection_persistence_and_restart_recovery(tmp_path: Path) -> None:
    rest = EndToEndRest()
    cfg = config(tmp_path)
    first = BybitSpotService(cfg, rest=rest)  # type: ignore[arg-type]
    first.refresh_universe()
    first._on_public_connected(True)
    event_ms = int(time.time() * 1000) + 100
    current_bar = event_ms // 60_000 * 60_000
    # Exactly the shape Bybit's Spot public stream sends: the tickers topic
    # carries 24h statistics and lastPrice but no quote, and the best bid/ask
    # arrives separately on orderbook.1.
    first._on_public_payload({
        "topic": "tickers.BTCUSDT", "ts": event_ms,
        "data": {"symbol": "BTCUSDT", "lastPrice": "100", "highPrice24h": "101",
                 "lowPrice24h": "99", "prevPrice24h": "99.5", "volume24h": "10",
                 "turnover24h": "1000", "price24hPcnt": "0.005"},
    })
    first._on_public_payload({
        "topic": "orderbook.1.BTCUSDT", "ts": event_ms,
        "data": {"s": "BTCUSDT", "b": [["99.9", "1"]], "a": [["100", "1"]], "u": 1, "seq": 1},
    })
    first._on_public_payload({
        "topic": "kline.1.BTCUSDT", "ts": event_ms + 1,
        "data": [{"start": current_bar, "open": "100", "high": "101", "low": "99",
                  "close": "100", "volume": "1", "turnover": "100", "confirm": False}],
    })
    first._on_private_connected(True)
    assert first.reconcile()["complete"] is True
    manifest_path = cfg.bus_root / "bybit" / "active_universe.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["venue"] == "BYBIT" and manifest["category"] == "spot"
    assert manifest["symbols"][0]["allow_new_entries"] is True
    assert manifest["symbols"][0]["mt5_symbol"] == "BYBIT_BTCUSDT"

    request = approved_request(event_ms + 120_000)
    atomic_write_json(first.bus.requests / "mql-e2e-request.json", request)
    assert first.process_one_request() is True
    response = json.loads((first.bus.responses / "mql-e2e-request.json").read_text(encoding="utf-8"))
    assert response["rest_acceptance_is_execution"] is False
    assert len(rest.place_calls) == 1
    placed = rest.orders[0]
    authoritative_order = {**placed, "orderStatus": "PartiallyFilled", "cumExecQty": "0.5"}
    rest.orders[0] = authoritative_order
    execution = {
        "execId": "e2e-fill", "orderId": placed["orderId"], "orderLinkId": placed["orderLinkId"],
        "side": "Buy", "execQty": "0.5", "execPrice": "99.8", "execFee": "0",
        "feeCurrency": "BTC", "execTime": event_ms + 2,
    }
    rest.execution_rows.append(execution)
    first._on_private_payload({"topic": "order", "data": [authoritative_order]})
    first._on_private_payload({"topic": "execution", "data": [execution]})
    trade = first.store.trade(response["execution_id"])
    assert trade is not None
    assert trade["managed_open_qty"] == "0.5"
    assert trade["protected_qty"] == "0.5"
    assert trade["protection_state"] == "VERIFIED_NATIVE_ATTACHED"

    atomic_write_json(first.bus.requests / "mql-e2e-request.json", request)
    first.process_one_request()
    assert len(rest.place_calls) == 1
    first_instance = first.service_instance_id
    first.close()

    recovered = BybitSpotService(cfg, rest=rest)  # type: ignore[arg-type]
    recovered.refresh_universe()
    recovered._on_private_connected(True)
    result = recovered.reconcile()
    assert result["complete"] is True
    assert recovered.store.managed_open_quantity("BTCUSDT") == Decimal("0.5")
    assert recovered.service_instance_id != first_instance
    recovered.close()


def test_failed_universe_refresh_keeps_management_rows_but_blocks_new_entries(tmp_path: Path) -> None:
    rest = EndToEndRest()
    service = BybitSpotService(config(tmp_path), rest=rest)  # type: ignore[arg-type]
    service.refresh_universe()
    service._on_public_connected(True)
    event_ms = int(time.time() * 1000) + 100
    service._on_public_payload({
        "topic": "tickers.BTCUSDT", "ts": event_ms,
        "data": {"bid1Price": "99.9", "ask1Price": "100", "lastPrice": "100"},
    })
    service._on_public_payload({
        "topic": "kline.1.BTCUSDT", "ts": event_ms + 1,
        "data": [{"start": event_ms // 60_000 * 60_000, "open": "100", "high": "101",
                  "low": "99", "close": "100", "volume": "1", "turnover": "100", "confirm": False}],
    })
    service._on_private_connected(True)
    assert service.reconcile()["complete"] is True

    def failed_tickers() -> list[dict[str, Any]]:
        raise TimeoutError("public refresh deadline")

    rest.tickers = failed_tickers  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        service.refresh_universe()
    manifest = json.loads((service.bus.bybit / "active_universe.json").read_text(encoding="utf-8"))
    assert manifest["universe_fresh"] is False
    assert manifest["new_entries_blocked"] is True
    assert manifest["symbols"][0]["allow_new_entries"] is False
    assert manifest["symbols"][0]["mt5_symbol"] == "BYBIT_BTCUSDT"
    service.close()


def test_service_subscribes_to_orderbook_and_only_it_can_quote_a_spot_symbol(tmp_path: Path) -> None:
    rest = EndToEndRest()
    service = BybitSpotService(config(tmp_path), rest=rest)  # type: ignore[arg-type]
    service.refresh_universe()
    topics = service._public_topics()
    assert "orderbook.1.BTCUSDT" in topics
    assert "tickers.BTCUSDT" in topics and "kline.1.BTCUSDT" in topics

    service._on_public_connected(True)
    event_ms = int(time.time() * 1000) + 100
    service._on_public_payload({
        "topic": "kline.1.BTCUSDT", "ts": event_ms,
        "data": [{"start": event_ms // 60_000 * 60_000, "open": "100", "high": "101",
                  "low": "99", "close": "100", "volume": "1", "turnover": "100", "confirm": False}],
    })
    # The Spot tickers topic carries no quote, so it can never make a symbol ready.
    service._on_public_payload({
        "topic": "tickers.BTCUSDT", "ts": event_ms + 1,
        "data": {"symbol": "BTCUSDT", "lastPrice": "100", "highPrice24h": "101",
                 "lowPrice24h": "99", "prevPrice24h": "99.5", "volume24h": "10",
                 "turnover24h": "1000", "price24hPcnt": "0.005"},
    })
    assert service.market.readiness("BTCUSDT") == (False, "awaiting_orderbook_quote")
    assert service.market.live_quote("BTCUSDT") is None

    service._on_public_payload({
        "topic": "orderbook.1.BTCUSDT", "ts": event_ms + 2,
        "data": {"s": "BTCUSDT", "b": [["99.9", "1"]], "a": [["100", "1"]], "u": 2, "seq": 2},
    })
    assert service.market.readiness("BTCUSDT") == (True, "ok")
    assert service.market.live_quote("BTCUSDT") == (Decimal("99.9"), Decimal("100"))
    service.close()


def test_service_reconnect_requires_rest_resync_before_fresh_ws_readiness(tmp_path: Path) -> None:
    rest = EndToEndRest()
    service = BybitSpotService(config(tmp_path), rest=rest)  # type: ignore[arg-type]
    service.refresh_universe()
    service._on_public_connected(True)
    service._on_public_connected(False)
    service._on_public_connected(True)
    assert service.public_resync_requested is True
    service._resync_public_market()
    state = service.market.states["BTCUSDT"]
    assert service.public_resync_requested is False
    assert state.last_event_ms == state.last_ticker_ms == 0
    assert service.market.readiness("BTCUSDT")[0] is False
    service.close()


def test_the_adapter_wake_hint_sets_the_service_wake_event(tmp_path: Path) -> None:
    service = BybitSpotService(config(tmp_path), rest=EndToEndRest())  # type: ignore[arg-type]
    try:
        assert service.wake_event.is_set() is False
        service.adapter._request_wake()
        assert service.wake_event.is_set() is True
    finally:
        service.close()


class RecordingEvent(threading.Event):
    """Records every wait the limiter asks for instead of sleeping."""

    def __init__(self) -> None:
        super().__init__()
        self.waits: list[float] = []
        self._record = threading.Lock()

    def wait(self, timeout: float | None = None) -> bool:
        with self._record:
            self.waits.append(float(timeout or 0))
        return self.is_set()


def test_the_kline_rate_limiter_puts_every_worker_on_one_shared_schedule() -> None:
    limiter = KlineRateLimiter(20, clock=lambda: 100.0)
    stop = RecordingEvent()

    def worker() -> None:
        for _ in range(5):
            limiter.acquire(stop)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    # 20 admissions at 20/s from one instant: the first is immediate, every
    # other one waits for its own 50 ms slot, whichever thread takes it.
    assert sorted(stop.waits) == pytest.approx([0.05 * k for k in range(1, 20)])

    stop.set()
    with pytest.raises(ServiceStopping):
        limiter.acquire(stop)
    with pytest.raises(ServiceStopping):
        KlineRateLimiter(20, clock=lambda: 100.0).acquire(stop)  # even with a free slot


def test_the_rate_limited_kline_source_bounds_each_page_and_stops_with_the_service() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class Rest:
        def klines(self, symbol: str, **kwargs: Any) -> list[list[str]]:
            calls.append((symbol, kwargs))
            return []

    stop = threading.Event()
    source = RateLimitedKlineSource(Rest(), KlineRateLimiter(1_000), timeout_sec=8, stop_event=stop)
    assert source.klines("BTCUSDT", interval="1", limit=1000, end_ms=None) == []
    assert calls == [("BTCUSDT", {"timeout_sec": 8, "interval": "1", "limit": 1000, "end_ms": None})]
    stop.set()
    with pytest.raises(ServiceStopping):
        source.klines("BTCUSDT", interval="1", limit=1000, end_ms=None)
    assert len(calls) == 1


class _FlakyKlineRest:
    """Fails the first ``failures`` kline calls with ``error``, then serves a page."""

    def __init__(self, failures: int, error: BaseException) -> None:
        self.failures = failures
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def klines(self, _symbol: str, **kwargs: Any) -> list[list[str]]:
        self.calls.append(kwargs)
        if len(self.calls) <= self.failures:
            raise self.error
        return [["60000", "100", "101", "99", "100", "10", "1000"]]


class _CountingLimiter(KlineRateLimiter):
    def __init__(self) -> None:
        super().__init__(1_000)
        self.admissions = 0

    def acquire(self, stop_event: threading.Event) -> None:
        self.admissions += 1
        super().acquire(stop_event)


@pytest.mark.parametrize(
    "error",
    [
        BybitDeadlineExceeded("deadline_exceeded:GET:/v5/market/kline"),
        OSError("connection reset"),
        BybitAPIError(503, "http_retryable", retryable=True),
    ],
    ids=["page_deadline", "transport", "venue_retryable"],
)
def test_a_failed_kline_page_is_refetched_with_a_fresh_deadline_and_admission(error: BaseException) -> None:
    rest = _FlakyKlineRest(failures=2, error=error)
    limiter = _CountingLimiter()
    source = RateLimitedKlineSource(rest, limiter, timeout_sec=8, stop_event=threading.Event())
    rows = source.klines("BTCUSDT", interval="1", limit=1000, end_ms=None)
    assert rows == [["60000", "100", "101", "99", "100", "10", "1000"]]
    # Every attempt is the same page with its own full deadline, and each one
    # took its own slot on the process-wide schedule.
    assert rest.calls == [{"timeout_sec": 8, "interval": "1", "limit": 1000, "end_ms": None}] * 3
    assert limiter.admissions == 3


def test_kline_page_retries_are_bounded_and_the_last_failure_propagates() -> None:
    error = BybitDeadlineExceeded("deadline_exceeded:GET:/v5/market/kline")
    rest = _FlakyKlineRest(failures=10, error=error)
    source = RateLimitedKlineSource(rest, _CountingLimiter(), timeout_sec=8, stop_event=threading.Event())
    with pytest.raises(BybitDeadlineExceeded):
        source.klines("BTCUSDT", interval="1", limit=1000, end_ms=None)
    assert len(rest.calls) == RateLimitedKlineSource.PAGE_ATTEMPTS == 3


def test_a_non_retryable_kline_refusal_is_not_repeated() -> None:
    rest = _FlakyKlineRest(failures=10, error=BybitAPIError(10001, "params error", retryable=False))
    source = RateLimitedKlineSource(rest, _CountingLimiter(), timeout_sec=8, stop_event=threading.Event())
    with pytest.raises(BybitAPIError):
        source.klines("BTCUSDT", interval="1", limit=1000, end_ms=None)
    assert len(rest.calls) == 1


def test_a_kline_retry_stops_with_the_service() -> None:
    stop = threading.Event()

    class StoppingRest(_FlakyKlineRest):
        def klines(self, symbol: str, **kwargs: Any) -> list[list[str]]:
            stop.set()  # the service closes while this page is failing
            return super().klines(symbol, **kwargs)

    rest = StoppingRest(failures=10, error=OSError("connection reset"))
    source = RateLimitedKlineSource(rest, _CountingLimiter(), timeout_sec=8, stop_event=stop)
    with pytest.raises(ServiceStopping):
        source.klines("BTCUSDT", interval="1", limit=1000, end_ms=None)
    assert len(rest.calls) == 1


class GatedRest(EndToEndRest):
    """Holds every kline page until the test opens the gate."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = threading.Event()

    def klines(self, _symbol: str, **kwargs: Any) -> list[list[str]]:
        assert self.gate.wait(10)
        return super().klines(_symbol, **kwargs)


def test_a_non_blocking_refresh_loads_history_off_the_main_thread_once(tmp_path: Path) -> None:
    rest = GatedRest()
    service = BybitSpotService(config(tmp_path), rest=rest)  # type: ignore[arg-type]
    try:
        service.refresh_universe(block_on_history=False)
        assert service.market.states["BTCUSDT"].history_ready is False
        assert service.universe[0].history_ready is False
        first = service._bootstrap_inflight["BTCUSDT"]
        service.refresh_universe(block_on_history=False)
        assert service._bootstrap_inflight["BTCUSDT"] is first  # not resubmitted
        rest.gate.set()
        first.result(timeout=10)
        assert service.market.states["BTCUSDT"].history_ready is True
        service.refresh_universe(block_on_history=False)
        assert service.universe[0].history_ready is True
        assert service._bootstrap_inflight == {}
    finally:
        rest.gate.set()
        service.close()


def test_a_failed_history_bootstrap_faults_the_symbol_and_never_escapes(tmp_path: Path) -> None:
    rest = EndToEndRest()

    def deadline(_symbol: str, **_kwargs: Any) -> list[list[str]]:
        raise TimeoutError("kline page deadline")

    rest.klines = deadline  # type: ignore[method-assign]
    service = BybitSpotService(config(tmp_path), rest=rest)  # type: ignore[arg-type]
    try:
        service.refresh_universe()
        state = service.market.states["BTCUSDT"]
        assert state.history_ready is False
        # R4: the fault carries the exception message so the live file alone
        # names why the bootstrap failed, not just the exception class.
        assert state.fault.startswith("history_bootstrap_failed:TimeoutError:")
        assert "kline page deadline" in state.fault
        assert service.market.readiness("BTCUSDT")[0] is False
        assert service._bootstrap_inflight == {}
    finally:
        service.close()


# ---------------------------------------------------------------------------
# R4 (run 20260912T233722Z-ca076524): bootstrap failures must be diagnosable
# from the log line alone, and a deterministic exclusion must not masquerade
# as an infrastructure ERROR.  The 180000-bar requirement itself is untouched.
# ---------------------------------------------------------------------------


def test_an_insufficient_history_bootstrap_is_a_warning_exclusion_not_an_error(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rest = EndToEndRest()
    service = BybitSpotService(config(tmp_path), rest=rest)  # type: ignore[arg-type]
    try:
        # config(tmp_path) pins history_m1_bars=3; this source only ever has
        # two trade minutes, so the exclusion is deterministic, not transport.
        service.kline_source = HistorySource([raw_bar(900_000, "10"), raw_bar(960_000, "11")])
        inst = instrument("BTCUSDT")
        with caplog.at_level(logging.WARNING, logger="po3.bybit"):
            service._bootstrap_symbol(inst)
        state = service.market.states["BTCUSDT"]
        assert state.history_ready is False  # exclusion semantics unchanged
        assert state.fault.startswith("history_bootstrap_excluded:insufficient_history:")
        assert state.fault == "history_bootstrap_excluded:insufficient_history:2<3"
        excluded = [r for r in caplog.records if "history_bootstrap_excluded" in r.getMessage()]
        assert len(excluded) == 1
        assert excluded[0].levelno == logging.WARNING
        assert "reason=insufficient_history:2<3" in excluded[0].getMessage()
        # An operator scanning ERRORs for real faults must not find it there.
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not [r for r in caplog.records if "history_bootstrap_failed" in r.getMessage()]
    finally:
        service.close()


def test_a_transport_history_bootstrap_failure_logs_an_error_that_carries_its_message(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rest = EndToEndRest()
    service = BybitSpotService(config(tmp_path), rest=rest)  # type: ignore[arg-type]

    class DeadlineSource:
        def klines(self, _symbol: str, **_kwargs: Any) -> list[list[str]]:
            raise TimeoutError("kline page deadline")

    try:
        service.kline_source = DeadlineSource()  # type: ignore[assignment]
        inst = instrument("BTCUSDT")
        with caplog.at_level(logging.WARNING, logger="po3.bybit"):
            service._bootstrap_symbol(inst)
        state = service.market.states["BTCUSDT"]
        assert state.history_ready is False
        # R4: the fault carries the message so the live file alone explains it.
        assert state.fault == "history_bootstrap_failed:TimeoutError:kline page deadline"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "history_bootstrap_failed" in errors[0].getMessage()
        assert "message=kline page deadline" in errors[0].getMessage()
        assert not [r for r in caplog.records if "history_bootstrap_excluded" in r.getMessage()]
    finally:
        service.close()


def test_the_180000_bar_history_requirement_is_untouched() -> None:
    # The exclusion above must never become a relaxation of the requirement.
    default = BybitConfig.from_env({"EXECUTION_VENUE": "MT5"}, load_file=False)
    assert default.history_m1_bars == 180_000
    with pytest.raises(ValueError, match="BYBIT_HISTORY_M1_BARS=below_minimum:180000"):
        BybitConfig.from_env(
            {"EXECUTION_VENUE": "MT5", "BYBIT_HISTORY_M1_BARS": "1"}, load_file=False
        )
