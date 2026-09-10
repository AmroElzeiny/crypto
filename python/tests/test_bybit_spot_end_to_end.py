from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from bybit_spot.config import BybitConfig, ExecutionVenue
from bybit_spot.io import atomic_write_json
from bybit_spot.service import BybitSpotService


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
        venue=ExecutionVenue.BYBIT, api_key="test-key", api_secret="test-secret", testnet=True,
        scan_enabled=True, quote="USDT", top_gainers=10, top_losers=10, top_volume=10,
        universe_refresh_sec=300, universe_exclude=frozenset(), history_m1_bars=3,
        stale_after_sec=15, rest_timeout_sec=1, rest_retries=0, recv_window_ms=5000,
        poll_ms=50, estimated_taker_fee_rate=Decimal("0.001"),
        estimated_slippage_rate=Decimal("0.001"), protection_verify_timeout_sec=10,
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
    first._on_public_payload({
        "topic": "tickers.BTCUSDT", "ts": event_ms,
        "data": {"bid1Price": "99.9", "ask1Price": "100", "lastPrice": "100"},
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
