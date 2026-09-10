from __future__ import annotations

import argparse
import logging
import os
import threading
import time
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Mapping

from .account import BybitSpotAccount
from .config import BybitConfig, ExecutionVenue
from .connectivity import ResilientWebSocket
from .execution import BybitSpotExecutionAdapter, ExecutionRejected
from .io import atomic_write_json, read_json
from .market_data import MarketDataBridge
from .models import Instrument, Ticker, UniverseSymbol
from .rest import BybitRestClient
from .state import BybitStateStore
from .universe import UniverseBuilder


LOGGER = logging.getLogger("po3.bybit")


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
    UNIVERSE_SCHEMA = "bybit_spot_active_universe_v1"

    def __init__(self, config: BybitConfig, *, rest: BybitRestClient | None = None) -> None:
        self.config = config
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
        self.market = MarketDataBridge(self.bus.market, stale_after_sec=config.stale_after_sec)
        self.instruments: dict[str, Instrument] = {}
        self.universe: list[UniverseSymbol] = []
        self.universe_generation = 0
        self.service_instance_id = uuid.uuid4().hex
        self.last_universe_refresh_ms = 0
        self.adapter = BybitSpotExecutionAdapter(
            self.rest,
            self.store,
            self.account,
            self.instruments,
            fee_rate=config.estimated_taker_fee_rate,
            slippage_rate=config.estimated_slippage_rate,
            max_open_trades=config.max_open_trades,
        )
        self.stop_event = threading.Event()
        self.reconcile_requested = True
        self.public_ws: ResilientWebSocket | None = None
        self.private_ws: ResilientWebSocket | None = None
        self._threads: list[threading.Thread] = []

    def close(self) -> None:
        self.stop_event.set()
        for connection in (self.public_ws, self.private_ws):
            if connection:
                connection.close()
        for thread in self._threads:
            thread.join(timeout=5)
        self.store.close()

    def refresh_universe(self) -> list[UniverseSymbol]:
        instruments = [Instrument.from_api(row) for row in self.rest.instruments()]
        tickers = [Ticker.from_api(row) for row in self.rest.tickers()]
        self.instruments.clear()
        self.instruments.update({item.symbol: item for item in instruments})
        builder = UniverseBuilder(
            quote=self.config.quote,
            top_gainers=self.config.top_gainers if self.config.scan_enabled else 0,
            top_losers=self.config.top_losers if self.config.scan_enabled else 0,
            top_volume=self.config.top_volume if self.config.scan_enabled else 0,
            excluded=self.config.universe_exclude,
        )
        universe = builder.build(
            instruments,
            tickers,
            managed_symbols=self.store.managed_symbols(),
        )
        previous = {row.instrument.symbol: row for row in self.universe}
        for row in universe:
            state = self.market.register(row.instrument)
            old = previous.get(row.instrument.symbol)
            if old:
                row.history_ready = old.history_ready
                row.feed_healthy = old.feed_healthy
                row.last_market_ms = old.last_market_ms
            if not state.history_ready:
                try:
                    self.market.bootstrap(
                        self.rest,
                        row.instrument,
                        bars_required=self.config.history_m1_bars,
                    )
                except Exception as exc:
                    state.fault = f"history_bootstrap_failed:{type(exc).__name__}"
                    LOGGER.error("history_bootstrap_failed symbol=%s error=%s", row.instrument.symbol, type(exc).__name__)
            row.history_ready = state.history_ready
        self.universe = universe
        self.universe_generation += 1
        self.last_universe_refresh_ms = int(time.time() * 1000)
        if self.public_ws:
            self.public_ws.update_topics(self._public_topics())
        self.publish_manifest()
        return universe

    def _public_topics(self) -> tuple[str, ...]:
        topics: list[str] = []
        for row in self.universe:
            topics.extend((f"tickers.{row.instrument.symbol}", f"kline.1.{row.instrument.symbol}"))
        return tuple(topics)

    def publish_manifest(self) -> Path:
        now_ms = int(time.time() * 1000)
        # Keep the cross-process venue contract fresh.  MQL refuses a conflicting
        # fresh selection, eliminating two independent execution authorities.
        self.bus.publish_venue(self.config)
        execution_ready = (
            self.adapter.private_connected
            and self.adapter.reconciliation_complete
            and not self.store.has_ambiguity()
            and self.account.reconciled
        )
        rows = []
        for row in self.universe:
            ready, _ = self.market.readiness(row.instrument.symbol, now_ms=now_ms)
            state = self.market.states[row.instrument.symbol]
            row.history_ready = state.history_ready
            row.feed_healthy = ready
            row.last_market_ms = min(state.last_event_ms, state.last_ticker_ms)
            row.allow_new_entries = bool(row.active_universe and ready and execution_ready)
            item = row.manifest_row()
            item["history_file"] = f"{row.instrument.symbol}.history.csv"
            item["live_file"] = f"{row.instrument.symbol}.live.json"
            item["history_generation"] = state.history_generation
            item["estimated_taker_fee_rate"] = str(self.config.estimated_taker_fee_rate)
            item["estimated_slippage_rate"] = str(self.config.estimated_slippage_rate)
            rows.append(item)
        payload = {
            "schema_version": self.UNIVERSE_SCHEMA,
            "venue": "BYBIT",
            "category": "spot",
            "quote": self.config.quote,
            "generation": self.universe_generation,
            "service_instance_id": self.service_instance_id,
            "generated_at_ms": now_ms,
            "refresh_sec": self.config.universe_refresh_sec,
            "public_connected": self.market.public_connected,
            "private_connected": self.adapter.private_connected,
            "account_reconciled": self.account.reconciled,
            "reconciliation_complete": self.adapter.reconciliation_complete,
            "new_entries_blocked": not execution_ready,
            "block_reason": self.adapter.reconciliation_reason if not execution_ready else "",
            "symbols": rows,
        }
        target = self.bus.bybit / "active_universe.json"
        atomic_write_json(target, payload)
        return target

    def _on_public_connected(self, connected: bool) -> None:
        self.market.set_connected(connected)
        if connected:
            # A fresh event is required after reconnect. This clears a transport
            # fault but readiness remains stale until both ticker and kline move.
            for symbol in self.market.states:
                self.market.recover_symbol(symbol)
        self.publish_manifest()

    def _on_private_connected(self, connected: bool) -> None:
        self.adapter.set_private_connected(connected)
        if connected:
            self.reconcile_requested = True
        self.publish_manifest()

    def _on_public_payload(self, payload: dict[str, Any]) -> None:
        topic = str(payload.get("topic", ""))
        data = payload.get("data")
        event_ms = int(payload.get("ts", int(time.time() * 1000)))
        rows = data if isinstance(data, list) else [data]
        if topic.startswith("tickers."):
            symbol = topic.split(".", 1)[1]
            for row in rows:
                if isinstance(row, dict):
                    self.market.on_ticker(symbol, row, event_ms=event_ms)
        elif topic.startswith("kline.1."):
            symbol = topic.split(".", 2)[2]
            for row in rows:
                if isinstance(row, dict):
                    self.market.on_kline(symbol, row, event_ms=event_ms)

    def _on_private_payload(self, payload: dict[str, Any]) -> None:
        topic = str(payload.get("topic", ""))
        data = payload.get("data")
        rows = data if isinstance(data, list) else [data]
        if topic == "order":
            for row in rows:
                if isinstance(row, dict):
                    self.adapter.on_order(row)
        elif topic == "execution":
            for row in rows:
                if isinstance(row, dict):
                    self.adapter.on_execution(row)
        elif topic == "wallet":
            for row in rows:
                if isinstance(row, Mapping):
                    try:
                        self.account.update_wallet(row)
                    except Exception:
                        self.adapter.reconciliation_complete = False
                        self.adapter.reconciliation_reason = "wallet_event_invalid"
        self.publish_manifest()

    def start_websockets(self) -> None:
        self.public_ws = ResilientWebSocket(
            url=self.config.public_ws_url,
            topics=self._public_topics(),
            on_payload=self._on_public_payload,
            on_connected=self._on_public_connected,
            on_reconnect=lambda: setattr(self, "reconcile_requested", True),
        )
        self.private_ws = ResilientWebSocket(
            url=self.config.private_ws_url,
            topics=("order", "execution", "wallet"),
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
            rejection = {
                "schema_version": BybitSpotExecutionAdapter.RESPONSE_SCHEMA_VERSION,
                "venue": "BYBIT",
                "category": "spot",
                "request_id": str(raw.get("request_id", claimed.stem)),
                "state": "REJECTED",
                "reason": str(exc),
                "broker_submission_attempted": bool(
                    getattr(exc, "broker_submission_attempted", False)
                ),
                "reconciliation_required": bool(
                    getattr(exc, "broker_submission_attempted", False)
                ),
            }
            self.bus.finish(claimed, rejection, rejected=True)
            LOGGER.error(
                "execution_request_rejected request_id=%s reason=%s",
                rejection["request_id"],
                type(exc).__name__,
            )
        return True

    def run(self) -> None:
        if self.config.venue is ExecutionVenue.MT5:
            LOGGER.info("bybit_service_disabled execution_venue=MT5")
            return
        self.bus.recover_processing()
        self.refresh_universe()
        self.start_websockets()
        next_refresh = time.monotonic() + self.config.universe_refresh_sec
        next_manifest = 0.0
        while not self.stop_event.is_set():
            if self.reconcile_requested and self.adapter.private_connected:
                try:
                    self.reconcile()
                except Exception as exc:
                    self.adapter.reconciliation_complete = False
                    self.adapter.reconciliation_reason = f"reconciliation_failed:{type(exc).__name__}"
            now = time.monotonic()
            if now >= next_refresh:
                try:
                    self.refresh_universe()
                except Exception as exc:
                    LOGGER.error("universe_refresh_failed error=%s", type(exc).__name__)
                next_refresh = now + self.config.universe_refresh_sec
            if now >= next_manifest:
                self.publish_manifest()
                next_manifest = now + 1.0
            if not self.process_one_request():
                self.stop_event.wait(self.config.poll_ms / 1000)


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


def main() -> int:
    parser = argparse.ArgumentParser(description="PO3 Bybit Spot authority service")
    parser.add_argument("--once", action="store_true", help="Refresh, reconcile, process at most one request, then exit")
    args = parser.parse_args()
    config = BybitConfig.from_env()
    service = BybitSpotService(config)
    configure_logging(service.bus)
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
