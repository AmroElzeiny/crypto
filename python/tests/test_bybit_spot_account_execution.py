from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

from bybit_spot.account import BybitSpotAccount, SpotAccountError
from bybit_spot.execution import BybitSpotExecutionAdapter, ExecutionRejected
from bybit_spot.models import Instrument
from bybit_spot.state import BybitStateStore


def instrument() -> Instrument:
    return Instrument(
        symbol="BTCUSDT",
        base_coin="BTC",
        quote_coin="USDT",
        status="Trading",
        tick_size=Decimal("0.1"),
        qty_step=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        max_limit_qty=Decimal("10"),
        max_market_qty=Decimal("5"),
        min_notional=Decimal("5"),
    )


def wallet(usdt: str = "1000", btc: str = "2", *, locked: str = "0", borrow: str = "0") -> dict[str, Any]:
    return {
        "coin": [
            {"coin": "USDT", "walletBalance": usdt, "locked": locked, "borrowAmount": borrow, "spotBorrow": borrow},
            {"coin": "BTC", "walletBalance": btc, "locked": "0", "borrowAmount": "0", "spotBorrow": "0"},
        ]
    }


class FakeRest:
    def __init__(self) -> None:
        self.orders: list[dict[str, Any]] = []
        self.history: list[dict[str, Any]] = []
        self.exec_rows: list[dict[str, Any]] = []
        self.place_calls: list[dict[str, Any]] = []
        self.cancel_calls: list[dict[str, Any]] = []
        self.amend_calls: list[dict[str, Any]] = []
        self.wallet = wallet()

    def wallet_balance(self) -> dict[str, Any]:
        return self.wallet

    def open_orders(self, **kwargs: object) -> list[dict[str, Any]]:
        return list(self.orders)

    def order_history(self, **kwargs: object) -> list[dict[str, Any]]:
        return list(self.history)

    def executions(self, **kwargs: object) -> list[dict[str, Any]]:
        return list(self.exec_rows)

    def place_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        clean = {key: value for key, value in payload.items() if value is not None}
        self.place_calls.append(clean)
        order_id = f"order-{len(self.place_calls)}"
        self.orders.append(
            {
                **clean,
                "orderId": order_id,
                "orderStatus": "New",
                "cumExecQty": "0",
            }
        )
        return {"retCode": 0, "result": {"orderId": order_id, "orderLinkId": clean["orderLinkId"]}}

    def cancel_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.cancel_calls.append(dict(payload))
        return {"retCode": 0, "result": {}}

    def amend_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.amend_calls.append(dict(payload))
        return {"retCode": 0, "result": {}}


def request(order_type: str = "LIMIT") -> dict[str, Any]:
    return {
        "schema_version": "bybit_spot_execution_request_v1",
        "venue": "BYBIT",
        "category": "spot",
        "request_id": "mt5-request-1",
        "system_request_id": "ai-request-1",
        "candidate_hash": "candidate-hash",
        "execution_fingerprint": "execution-fingerprint",
        "action": "OPEN",
        "side": "BUY",
        "order_type": order_type,
        "bybit_symbol": "BTCUSDT",
        "mt5_symbol": "BYBIT_BTCUSDT",
        "entry": "100",
        "stop_loss": "90",
        "take_profit": "120",
        "expires_at_ms": 2_000_000,
        "risk": {
            "money": "10",
            "percent": "1",
            "max_percent": "2.5",
            "multipliers": {"strategy": "1", "ai": "0.5"},
        },
    }


@pytest.fixture
def stack(tmp_path: Path):
    store = BybitStateStore(tmp_path / "state.sqlite", clock_ms=lambda: 1_000_000)
    account = BybitSpotAccount(store)
    account.update_wallet(wallet())
    rest = FakeRest()
    adapter = BybitSpotExecutionAdapter(
        rest,  # type: ignore[arg-type]
        store,
        account,
        {"BTCUSDT": instrument()},
        clock_ms=lambda: 1_000_000,
    )
    adapter.set_private_connected(True)
    assert adapter.reconcile()["complete"] is True
    yield store, account, rest, adapter
    store.close()


def test_spot_account_balance_inventory_and_sizing_are_bybit_owned(stack) -> None:
    store, account, _, _ = stack
    assert account.available_quote_balance() == Decimal("1000")
    assert account.base_inventory(instrument()) == Decimal("2")  # unrelated wallet holding
    assert account.strategy_managed_quantity(instrument()) == 0
    qty = account.size_buy(
        instrument(),
        entry=Decimal("100"),
        stop=Decimal("90"),
        risk_money=Decimal("10"),
        risk_pct=Decimal("1"),
        max_risk_pct=Decimal("2.5"),
        risk_multiplier=Decimal("1"),
        fee_rate=Decimal("0.001"),
        slippage_rate=Decimal("0.001"),
        market=False,
    )
    assert qty == Decimal("0.980")
    assert store.managed_open_quantity("BTCUSDT") == 0


def test_insufficient_funds_minimums_and_borrowing_fail_closed(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite")
    account = BybitSpotAccount(store)
    account.update_wallet(wallet(usdt="1"))
    with pytest.raises(SpotAccountError, match="quantity_below|notional_below"):
        account.size_buy(
            instrument(), entry=Decimal("100"), stop=Decimal("90"), risk_money=Decimal("10"),
            risk_pct=Decimal("1"), max_risk_pct=Decimal("2"), risk_multiplier=Decimal("1"),
            fee_rate=Decimal("0.001"), slippage_rate=Decimal("0.001"), market=False,
        )
    account.update_wallet(wallet(borrow="1"))
    assert account.reconciled is False
    assert account.block_reason.startswith("borrowed_assets_present")
    store.close()


def test_limit_buy_attaches_native_spot_protection_and_is_idempotent(stack) -> None:
    store, _, rest, adapter = stack
    first = adapter.submit_approved_plan(request())
    second = adapter.submit_approved_plan(request())
    assert len(rest.place_calls) == 1
    payload = rest.place_calls[0]
    assert payload["category"] == "spot" and payload["side"] == "Buy"
    assert payload["takeProfit"] == "120" and payload["stopLoss"] == "90"
    assert payload["tpOrderType"] == payload["slOrderType"] == "Market"
    assert not ({"positionIdx", "reduceOnly", "leverage", "isLeverage"} & payload.keys())
    assert len(payload["orderLinkId"]) <= 36
    assert first["execution_id"] == second["execution_id"]
    assert second["idempotent_replay"] is True
    assert store.trade(first["execution_id"])["status"] == "REST_ACK"


def test_market_buy_is_rejected_before_exposure_when_native_oco_is_unavailable(stack) -> None:
    store, _, rest, adapter = stack
    with pytest.raises(ExecutionRejected, match="fail_closed_before_exposure"):
        adapter.submit_approved_plan(request("MARKET"))
    assert rest.place_calls == []
    assert store.open_trades() == []


def _fill_entry(rest: FakeRest, adapter: BybitSpotExecutionAdapter, response: Mapping[str, Any], qty: str, exec_id: str) -> None:
    link = str(response["order_link_id"])
    order_id = str(response["order_id"])
    order = next(row for row in rest.orders if row["orderId"] == order_id)
    adapter.on_order({**order, "orderStatus": "PartiallyFilled", "cumExecQty": qty})
    adapter.on_execution(
        {
            "execId": exec_id,
            "orderId": order_id,
            "orderLinkId": link,
            "side": "Buy",
            "execQty": qty,
            "execPrice": "99",
            "execFee": "0.0001",
            "feeCurrency": "BTC",
            "execTime": 1_000_100,
        }
    )


def test_partial_fills_are_incremental_fee_tracked_protected_and_deduplicated(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.2", "exec-1")
    trade = store.trade(response["execution_id"])
    assert trade["managed_open_qty"] == "0.1999"
    assert trade["protected_qty"] == "0.1999"
    assert trade["protection_state"] == "VERIFIED_NATIVE_ATTACHED"
    assert "BTC" in trade["total_fees_json"]
    duplicate = {
        "execId": "exec-1", "orderId": response["order_id"], "orderLinkId": response["order_link_id"],
        "side": "Buy", "execQty": "0.2", "execPrice": "99", "execFee": "0.0001", "feeCurrency": "BTC",
    }
    assert adapter.on_execution(duplicate) is False
    _fill_entry(rest, adapter, response, "0.3", "exec-2")
    trade = store.trade(response["execution_id"])
    assert trade["managed_open_qty"] == "0.4998"
    assert trade["protected_qty"] == "0.4998"


@pytest.mark.parametrize("filled_role,sibling_role", [("tp", "sl"), ("sl", "tp")])
def test_tp_or_sl_fill_cancels_sibling_without_oversell(stack, filled_role: str, sibling_role: str) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.5", "entry-fill")
    trade = store.trade(response["execution_id"])
    for role, kind in (("tp", "TakeProfit"), ("sl", "StopLoss")):
        adapter.on_order(
            {
                "orderId": f"{role}-id",
                "orderLinkId": trade[f"{role}_order_link"],
                "parentOrderLinkId": trade["entry_order_link"],
                "stopOrderType": kind,
                "side": "Sell",
                "orderStatus": "New",
                "qty": "0.4999",
                "cumExecQty": "0",
            }
        )
    filled_link = trade[f"{filled_role}_order_link"]
    adapter.on_execution(
        {
            "execId": f"{filled_role}-fill",
            "orderId": f"{filled_role}-id",
            "orderLinkId": filled_link,
            "side": "Sell",
            "execQty": "0.4999",
            "execPrice": "120" if filled_role == "tp" else "90",
            "execFee": "0.05",
            "feeCurrency": "USDT",
        }
    )
    assert store.managed_open_quantity("BTCUSDT") == 0
    assert any(call.get("orderId") == f"{sibling_role}-id" for call in rest.cancel_calls)
    with pytest.raises(ExecutionRejected, match="sell_exceeds_strategy_inventory"):
        adapter.sell_exit(response["execution_id"], Decimal("0.001"))


def test_sell_exit_uses_only_strategy_owned_inventory(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.2", "entry-fill")
    trade = store.trade(response["execution_id"])
    for role, kind in (("tp", "TakeProfit"), ("sl", "StopLoss")):
        event = {
            "orderId": f"{role}-manual-id", "orderLinkId": trade[f"{role}_order_link"],
            "parentOrderLinkId": trade["entry_order_link"], "stopOrderType": kind,
            "side": "Sell", "orderStatus": "New", "qty": "0.199", "cumExecQty": "0",
        }
        adapter.on_order(event)
    assert adapter.cancel_protection(response["execution_id"]) == 2
    for role, kind in (("tp", "TakeProfit"), ("sl", "StopLoss")):
        adapter.on_order({
            "orderId": f"{role}-manual-id", "orderLinkId": trade[f"{role}_order_link"],
            "parentOrderLinkId": trade["entry_order_link"], "stopOrderType": kind,
            "side": "Sell", "orderStatus": "Cancelled", "qty": "0.199", "cumExecQty": "0",
        })
    adapter.cancel(response["execution_id"])
    entry = next(row for row in rest.orders if row["orderId"] == response["order_id"])
    adapter.on_order({**entry, "orderStatus": "Cancelled", "cumExecQty": "0.2"})
    adapter.sell_exit(response["execution_id"], Decimal("1"))
    assert rest.place_calls[-1]["side"] == "Sell"
    assert rest.place_calls[-1]["qty"] == "0.199"
    assert "reduceOnly" not in rest.place_calls[-1]
    assert store.managed_open_quantity("BTCUSDT") == Decimal("0.1999")  # REST ACK is not a fill


def test_restart_reconciliation_uses_identities_and_recovers_protection(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    rest = FakeRest()
    store1 = BybitStateStore(path, clock_ms=lambda: 1_000_000)
    account1 = BybitSpotAccount(store1)
    account1.update_wallet(wallet())
    adapter1 = BybitSpotExecutionAdapter(rest, store1, account1, {"BTCUSDT": instrument()}, clock_ms=lambda: 1_000_000)  # type: ignore[arg-type]
    adapter1.set_private_connected(True)
    adapter1.reconcile()
    response = adapter1.submit_approved_plan(request())
    _fill_entry(rest, adapter1, response, "0.2", "restart-fill")
    rest.exec_rows.append(
        {
            "execId": "restart-fill", "orderId": response["order_id"], "orderLinkId": response["order_link_id"],
            "side": "Buy", "execQty": "0.2", "execPrice": "99", "execFee": "0", "feeCurrency": "BTC",
        }
    )
    store1.close()

    store2 = BybitStateStore(path, clock_ms=lambda: 1_001_000)
    account2 = BybitSpotAccount(store2)
    adapter2 = BybitSpotExecutionAdapter(rest, store2, account2, {"BTCUSDT": instrument()}, clock_ms=lambda: 1_001_000)  # type: ignore[arg-type]
    adapter2.set_private_connected(True)
    result = adapter2.reconcile()
    assert result["complete"] is True
    assert store2.managed_open_quantity("BTCUSDT") == Decimal("0.1999")
    assert store2.trade(response["execution_id"])["protection_state"] == "VERIFIED_NATIVE_ATTACHED"
    store2.close()


def test_long_only_derivative_fields_and_unprotected_recovery_fail_closed(stack) -> None:
    store, _, rest, adapter = stack
    bad = request()
    bad["side"] = "SELL"
    with pytest.raises(ExecutionRejected, match="long_buy"):
        adapter.submit_approved_plan(bad)
    bad = request()
    bad["leverage"] = 1
    with pytest.raises(ExecutionRejected, match="forbidden"):
        adapter.submit_approved_plan(bad)

    response = adapter.submit_approved_plan(request())
    # Remove the attached fields before the authoritative fill to simulate a
    # protection contract failure returned by the venue.
    order = rest.orders[0]
    order.pop("takeProfit")
    order.pop("stopLoss")
    adapter.on_order(order)
    _fill_entry(rest, adapter, response, "0.1", "unprotected-fill")
    assert store.trade(response["execution_id"])["protection_state"] == "UNPROTECTED"
    assert adapter.reconciliation_complete is False


def test_missing_native_protection_on_active_entry_blocks_reconciliation(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    raw = next(row for row in rest.orders if row["orderId"] == response["order_id"])
    assert adapter.on_order({
        "orderId": raw["orderId"], "orderLinkId": raw["orderLinkId"], "side": "Buy",
        "orderStatus": "New", "qty": raw["qty"], "cumExecQty": "0",
    }) is False
    assert store.has_ambiguity() is True
    assert adapter.reconciliation_reason == "active_entry_missing_native_protection"


def test_oversell_execution_is_persisted_and_blocks_new_entries(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.2", "safe-entry")
    trade = store.trade(response["execution_id"])
    adapter.on_order({
        "orderId": "tp-over-id", "orderLinkId": trade["tp_order_link"],
        "parentOrderLinkId": trade["entry_order_link"], "stopOrderType": "TakeProfit",
        "side": "Sell", "orderStatus": "New", "qty": "0.2", "cumExecQty": "0",
    })
    assert adapter.on_execution({
        "execId": "oversell-fill", "orderId": "tp-over-id", "orderLinkId": trade["tp_order_link"],
        "side": "Sell", "execQty": "0.2", "execPrice": "120", "execFee": "0",
        "feeCurrency": "USDT",
    }) is True
    updated = store.trade(response["execution_id"])
    assert updated["status"] == "OVERSELL_AMBIGUOUS"
    assert updated["ambiguity_reason"] == "exit_exceeds_managed_inventory"
    assert store.has_ambiguity() is True
    assert adapter.reconciliation_complete is False
