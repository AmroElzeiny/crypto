from __future__ import annotations

import logging
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

import pytest

from bybit_spot.account import BybitSpotAccount, SpotAccountError
from bybit_spot.cost import FEE_SOURCE_ACCOUNT, FeeRates
from bybit_spot.execution import BybitSpotExecutionAdapter, ExecutionAmbiguous, ExecutionRejected
from bybit_spot.models import Instrument
from bybit_spot.rest import BybitAPIError, BybitDeadlineExceeded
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


def _matches(row: Mapping[str, Any], symbol: str | None, order_filter: str | None) -> bool:
    if symbol and str(row.get("symbol", symbol)) != symbol:
        return False
    if order_filter and str(row.get("orderFilter", "Order")) != order_filter:
        return False
    return True


class FakeRest:
    def __init__(self) -> None:
        self.orders: list[dict[str, Any]] = []
        self.history: list[dict[str, Any]] = []
        self.exec_rows: list[dict[str, Any]] = []
        self.place_calls: list[dict[str, Any]] = []
        self.cancel_calls: list[dict[str, Any]] = []
        self.amend_calls: list[dict[str, Any]] = []
        self.wallet = wallet()
        # Raised (once, by the test's own hook) to model a venue refusal or a
        # transport timeout on one specific submission.
        self.place_hook: Callable[[Mapping[str, Any]], None] | None = None
        self.ticker_row: dict[str, Any] = {"bid1Price": "99.5", "ask1Price": "99.6"}
        # The book is stamped with the adapter's clock unless a test makes it
        # stale on purpose; build_market_stack binds its mutable clock here.
        self.clock_ms: Callable[[], int] = lambda: 1_000_000
        self.orderbook_calls: list[dict[str, Any]] = []
        self.orderbook_hook: Callable[[str], None] | None = None
        # (endpoint, start_ms) of every history read, to prove the window.
        self.history_windows: list[tuple[str, Any]] = []

    def wallet_balance(self) -> dict[str, Any]:
        return self.wallet

    def ticker(self, symbol: str) -> dict[str, Any]:
        return dict(self.ticker_row)

    def orderbook(
        self, symbol: str, *, limit: int = 1, timeout_sec: float | None = None
    ) -> dict[str, Any]:
        self.orderbook_calls.append({"symbol": symbol, "limit": limit, "timeout_sec": timeout_sec})
        if self.orderbook_hook is not None:
            self.orderbook_hook(symbol)
        return {
            "s": symbol,
            "b": [[str(self.ticker_row.get("bid1Price", "0")), "1"]],
            "a": [[str(self.ticker_row.get("ask1Price", "0")), "1"]],
            "ts": self.clock_ms(),
        }

    def open_orders(
        self, *, symbol: str | None = None, order_filter: str | None = None, **kwargs: object
    ) -> list[dict[str, Any]]:
        return [row for row in self.orders if _matches(row, symbol, order_filter)]

    def order_history(
        self, *, symbol: str | None = None, order_filter: str | None = None, **kwargs: object
    ) -> list[dict[str, Any]]:
        self.history_windows.append(("order_history", kwargs.get("start_ms")))
        return [row for row in self.history if _matches(row, symbol, order_filter)]

    def executions(self, **kwargs: object) -> list[dict[str, Any]]:
        self.history_windows.append(("executions", kwargs.get("start_ms")))
        return list(self.exec_rows)

    def place_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        clean = {key: value for key, value in payload.items() if value is not None}
        self.place_calls.append(clean)
        if self.place_hook is not None:
            self.place_hook(clean)
        order_id = f"order-{len(self.place_calls)}"
        row = {**clean, "orderId": order_id, "cumExecQty": "0"}
        if str(clean.get("orderFilter", "")) == "tpslOrder":
            # Bybit reports an accepted Spot stop as an untriggered tpslOrder
            # row: Market on trigger, zero price, whole quantity locked.
            row.update(
                {
                    "orderStatus": "Untriggered",
                    "stopOrderType": "tpslOrder",
                    "orderType": str(clean.get("orderType", "Market")),
                    "price": "0",
                    "leavesQty": str(clean.get("qty", "0")),
                }
            )
        else:
            row["orderStatus"] = "New"
        self.orders.append(row)
        return {"retCode": 0, "result": {"orderId": order_id, "orderLinkId": clean["orderLinkId"]}}

    def cancel_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.cancel_calls.append(dict(payload))
        for row in list(self.orders):
            same_id = payload.get("orderId") and str(row.get("orderId")) == str(payload["orderId"])
            same_link = payload.get("orderLinkId") and str(row.get("orderLinkId")) == str(
                payload["orderLinkId"]
            )
            if same_id or same_link:
                self.orders.remove(row)
                self.history.append({**row, "orderStatus": "Cancelled"})
        return {"retCode": 0, "result": {}}

    def amend_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.amend_calls.append(dict(payload))
        for row in self.orders:
            same_id = payload.get("orderId") and str(row.get("orderId")) == str(payload["orderId"])
            same_link = payload.get("orderLinkId") and str(row.get("orderLinkId")) == str(
                payload["orderLinkId"]
            )
            if not (same_id or same_link):
                continue
            # An accepted amend is visible on the next read-back, which is the
            # only thing the adapter ever treats as authority.
            for field in ("qty", "price"):
                if payload.get(field) is not None:
                    row[field] = str(payload[field])
            if payload.get("qty") is not None:
                row["leavesQty"] = str(payload["qty"])
        return {"retCode": 0, "result": {}}


class Clock:
    """Mutable millisecond clock so deadline behaviour is testable."""

    def __init__(self, now_ms: int = 1_000_000) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, ms: int) -> None:
        self.now_ms += ms


class Quote:
    """Stand-in for BybitMarketData.live_quote (best bid/ask, or None)."""

    def __init__(self, bid: str = "99.5", ask: str = "99.6") -> None:
        self.value: tuple[Decimal, Decimal] | None = (Decimal(bid), Decimal(ask))

    def __call__(self, symbol: str) -> tuple[Decimal, Decimal] | None:
        return self.value

    def set(self, bid: str, ask: str) -> None:
        self.value = (Decimal(bid), Decimal(ask))

    def clear(self) -> None:
        self.value = None


def request(
    order_type: str = "LIMIT",
    *,
    suffix: str = "1",
    max_entry_price: str = "100.5",
    risk_money: str = "10",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "bybit_spot_execution_request_v1",
        "venue": "BYBIT",
        "category": "spot",
        "request_id": f"mt5-request-{suffix}",
        "system_request_id": f"ai-request-{suffix}",
        "candidate_hash": f"candidate-hash-{suffix}",
        "execution_fingerprint": f"execution-fingerprint-{suffix}",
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
            "money": risk_money,
            "percent": "1",
            "max_percent": "2.5",
            "multipliers": {"strategy": "1", "ai": "0.5"},
        },
    }
    if order_type == "MARKET":
        # The MT5 market_ok rule's worst tolerated price travels with the plan.
        payload["max_entry_price"] = max_entry_price
    return payload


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


def build_market_stack(
    tmp_path: Path,
    *,
    clock: Clock,
    quote: Quote,
    rest: FakeRest | None = None,
    mode: str = "DEGRADED_SL_ONLY",
    unprotected_max_ms: int = 300_000,
    wake: Callable[[], None] | None = None,
):
    store = BybitStateStore(tmp_path / "state.sqlite", clock_ms=clock)
    account = BybitSpotAccount(store)
    account.update_wallet(wallet())
    rest = rest or FakeRest()
    rest.clock_ms = clock
    adapter = BybitSpotExecutionAdapter(
        rest,  # type: ignore[arg-type]
        store,
        account,
        {"BTCUSDT": instrument()},
        clock_ms=clock,
        price_provider=quote,
        market_protection_mode=mode,
        protection_deadline_ms=15_000,
        unprotected_max_ms=unprotected_max_ms,
        wake=wake,
    )
    adapter.set_private_connected(True)
    assert adapter.reconcile()["complete"] is True
    return store, account, rest, adapter


@pytest.fixture
def market_stack(tmp_path: Path):
    clock, quote = Clock(), Quote()
    store, account, rest, adapter = build_market_stack(tmp_path, clock=clock, quote=quote)
    yield store, account, rest, adapter, clock, quote
    store.close()


def fill_market_entry(
    rest: FakeRest,
    adapter: BybitSpotExecutionAdapter,
    response: Mapping[str, Any],
    *,
    qty: str,
    fee: str = "0.0005",
    exec_id: str = "market-entry-fill",
    status: str = "Filled",
) -> None:
    """Report the authoritative IOC outcome: order state first, then the fill."""

    order_id = str(response["order_id"])
    row = next(item for item in rest.orders if item["orderId"] == order_id)
    row["orderStatus"] = status
    row["cumExecQty"] = qty
    adapter.on_order(dict(row))
    adapter.on_execution(
        {
            "execId": exec_id,
            "orderId": order_id,
            "orderLinkId": str(response["order_link_id"]),
            "symbol": "BTCUSDT",
            "side": "Buy",
            "execQty": qty,
            "execPrice": "99.6",
            "execFee": fee,
            "feeCurrency": "BTC",
            "execTime": 1_000_100,
        }
    )


def stop_payloads(rest: FakeRest) -> list[dict[str, Any]]:
    return [call for call in rest.place_calls if call.get("orderFilter") == "tpslOrder"]


def test_spot_account_balance_inventory_and_sizing_are_bybit_owned(stack) -> None:
    store, account, _, _ = stack
    assert account.available_quote_balance() == Decimal("1000")
    assert account.base_inventory(instrument()) == Decimal("2")  # unrelated wallet holding
    assert account.strategy_managed_quantity(instrument()) == 0
    sizing = account.size_buy(
        instrument(),
        entry=Decimal("100"),
        stop=Decimal("90"),
        risk_money=Decimal("10"),
        risk_pct=Decimal("1"),
        max_risk_pct=Decimal("2.5"),
        risk_multiplier=Decimal("1"),
        rates=FeeRates("BTCUSDT", Decimal("0.001"), Decimal("0.001"), FEE_SOURCE_ACCOUNT),
        slippage_rate=Decimal("0.001"),
        exit_slippage_multiplier=Decimal("1.5"),
        max_total_cost_r=Decimal("0.24"),
        balance_fallback_enabled=True,
        balance_fallback_pct=Decimal("0.99"),
        market=False,
    )
    # worst loss per base = (100 - 90) + 100*(0.001+0.001) + 90*(0.001+0.001*1.5)
    #                     = 10.425, so 10 / 10.425 = 0.9592... floors to 0.959.
    # The stop leg's slippage at 1.5x is why this is below the old 0.963.
    assert sizing.quantity == Decimal("0.959")
    assert sizing.sizing_mode == "risk"
    assert sizing.actual_risk_quote <= sizing.requested_risk_quote
    assert store.managed_open_quantity("BTCUSDT") == 0


def test_insufficient_funds_minimums_and_borrowing_fail_closed(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite")
    account = BybitSpotAccount(store)
    account.update_wallet(wallet(usdt="1"))
    rates = FeeRates("BTCUSDT", Decimal("0.001"), Decimal("0.001"), FEE_SOURCE_ACCOUNT)
    # With the balance fallback the 1 USDT wallet buys 0.009 BTC (0.9 USDT),
    # under the 5 USDT minimum notional; without it the shortfall is refused.
    with pytest.raises(SpotAccountError, match="quantity_below|notional_below"):
        account.size_buy(
            instrument(), entry=Decimal("100"), stop=Decimal("90"), risk_money=Decimal("10"),
            risk_pct=Decimal("1"), max_risk_pct=Decimal("2"), risk_multiplier=Decimal("1"),
            rates=rates, slippage_rate=Decimal("0.001"), exit_slippage_multiplier=Decimal("1.5"),
            max_total_cost_r=Decimal("0.24"), balance_fallback_enabled=True,
            balance_fallback_pct=Decimal("0.99"), market=False,
        )
    with pytest.raises(SpotAccountError, match="risk_budget_exceeds_available_balance"):
        account.size_buy(
            instrument(), entry=Decimal("100"), stop=Decimal("90"), risk_money=Decimal("10"),
            risk_pct=Decimal("1"), max_risk_pct=Decimal("2"), risk_multiplier=Decimal("1"),
            rates=rates, slippage_rate=Decimal("0.001"), exit_slippage_multiplier=Decimal("1.5"),
            max_total_cost_r=Decimal("0.24"), balance_fallback_enabled=False,
            balance_fallback_pct=Decimal("0.99"), market=False,
        )
    account.update_wallet(wallet(borrow="1"))
    assert account.reconciled is False
    assert account.block_reason.startswith("borrowed_assets_present")
    store.close()


def test_wallet_reconciliation_uses_persisted_base_identity_and_aggregate_quantity(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite")
    for index, managed in enumerate((Decimal("0.4"), Decimal("0.7"))):
        store.create_trade(
            execution_id=f"identity-{index}", request_id=f"request-{index}",
            request={"identity": index}, symbol="ODDUSDT", base_coin="REALBASE",
            quote_coin="USDT", order_type="LIMIT", entry_order_link=f"entry-{index}",
            tp_order_link=f"tp-{index}", sl_order_link=f"sl-{index}",
            requested_qty=managed, protection_mode="ATTACHED_SPOT_TPSL",
        )
        store.update_trade(f"identity-{index}", managed_open_qty=managed)
    account = BybitSpotAccount(store)
    account.update_wallet({"coin": [
        {"coin": "USDT", "walletBalance": "1000", "locked": "0"},
        {"coin": "REALBASE", "walletBalance": "1", "locked": "0"},
    ]})
    assert not account.reconciled
    assert account.block_reason == "wallet_below_managed_inventory:ODDUSDT"
    account.update_wallet({"coin": [
        {"coin": "USDT", "walletBalance": "1000", "locked": "0"},
        {"coin": "REALBASE", "walletBalance": "1.1", "locked": "0"},
    ]})
    assert account.reconciled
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
    # Explicit isLeverage: 0 on every spot payload is the correct contract
    # (operator ruling 2026-09-10).  It must be present and zero; the remaining
    # derivative fields must be absent.
    assert payload.get("isLeverage", None) == 0
    assert not ({"positionIdx", "reduceOnly", "leverage"} & payload.keys())
    assert len(payload["orderLinkId"]) <= 36
    assert first["execution_id"] == second["execution_id"]
    assert second["idempotent_replay"] is True
    assert store.trade(first["execution_id"])["status"] == "REST_ACK"


def test_market_buy_without_a_live_price_is_refused_before_any_exposure(stack) -> None:
    """No feed, no market entry: the worst fill could not be bounded."""

    store, _, rest, adapter = stack  # this stack has no price provider at all
    with pytest.raises(ExecutionRejected, match="market_entry_live_price_unavailable"):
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


def test_duplicate_native_protection_is_cancelled_and_blocks_entries(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.5", "entry-fill-duplicate")
    trade = store.trade(response["execution_id"])
    common = {
        "parentOrderLinkId": trade["entry_order_link"], "stopOrderType": "TakeProfit",
        "side": "Sell", "orderStatus": "New", "qty": "0.4999", "cumExecQty": "0",
    }
    adapter.on_order({**common, "orderId": "tp-one", "orderLinkId": trade["tp_order_link"]})
    adapter.on_order({**common, "orderId": "tp-two", "orderLinkId": "exchange-duplicate-tp"})
    updated = store.trade(response["execution_id"])
    assert updated["ambiguity_reason"] == "duplicate_active_protection:tp"
    assert adapter.reconciliation_complete is False
    assert len(rest.cancel_calls) >= 1


def test_single_native_oco_row_can_verify_a_fully_filled_entry(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.5", "full-entry-fill")
    entry = rest.orders[0]
    adapter.on_order({**entry, "orderStatus": "Filled", "cumExecQty": "0.5"})
    trade = store.trade(response["execution_id"])
    adapter.on_order({
        "orderId": "native-oco", "orderLinkId": "native-oco-link",
        "parentOrderLinkId": trade["entry_order_link"], "orderFilter": "OcoOrder",
        "stopOrderType": "OcoOrder", "side": "Sell", "orderStatus": "New",
        "qty": "0.4999", "cumExecQty": "0", "takeProfit": "120", "stopLoss": "90",
    })
    updated = store.trade(response["execution_id"])
    assert updated["protected_qty"] == "0.4999"
    assert updated["protection_state"] == "VERIFIED_NATIVE_OCO"


def test_exchange_child_reusing_parent_link_is_stored_separately_and_execution_uses_order_id(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.2", "shared-link-entry")
    trade = store.trade(response["execution_id"])
    adapter.on_order({
        "orderId": "shared-link-oco", "orderLinkId": trade["entry_order_link"],
        "orderFilter": "OcoOrder", "stopOrderType": "OcoOrder", "side": "Sell",
        "orderStatus": "New", "qty": "0.1999", "cumExecQty": "0",
        "takeProfit": "120", "stopLoss": "90",
    })
    rows = store.order_rows(response["execution_id"])
    assert len(rows) == 2
    assert {row["role"] for row in rows} == {"entry", "protective"}
    assert adapter.on_execution({
        "execId": "shared-link-exit", "orderId": "shared-link-oco",
        "orderLinkId": trade["entry_order_link"], "side": "Sell", "execQty": "0.1999",
        "execPrice": "120", "execFee": "0", "feeCurrency": "USDT",
    }) is True
    assert store.managed_open_quantity("BTCUSDT") == 0


def test_partial_tp_fill_does_not_cancel_sl_until_managed_inventory_closes(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.5", "entry-fill-partial-exit")
    trade = store.trade(response["execution_id"])
    for role, kind in (("tp", "TakeProfit"), ("sl", "StopLoss")):
        adapter.on_order({
            "orderId": f"{role}-partial-id", "orderLinkId": trade[f"{role}_order_link"],
            "parentOrderLinkId": trade["entry_order_link"], "stopOrderType": kind,
            "side": "Sell", "orderStatus": "New", "qty": "0.4999", "cumExecQty": "0",
        })
    adapter.on_execution({
        "execId": "tp-partial", "orderId": "tp-partial-id", "orderLinkId": trade["tp_order_link"],
        "side": "Sell", "execQty": "0.1", "execPrice": "120", "execFee": "0", "feeCurrency": "USDT",
    })
    assert not any(call.get("orderId") == "sl-partial-id" for call in rest.cancel_calls)
    assert store.managed_open_quantity("BTCUSDT") == Decimal("0.3999")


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
    # The cancelled entry has left the open listing and is now history.
    entry = next(row for row in rest.history if row["orderId"] == response["order_id"])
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


def test_reconciliation_recognizes_closed_trade_history_without_resurrecting_it(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    trade = store.trade(response["execution_id"])
    store.update_trade(response["execution_id"], status="CLOSED", managed_open_qty=Decimal("0"))
    rest.orders = []
    rest.history = [{
        "orderId": response["order_id"], "orderLinkId": response["order_link_id"],
        "side": "Buy", "orderStatus": "Filled", "qty": trade["requested_qty"],
        "cumExecQty": trade["requested_qty"], "takeProfit": "120", "stopLoss": "90",
    }]
    result = adapter.reconcile()
    assert result["complete"] is True
    assert result.get("orphaned", []) == []
    assert store.trade(response["execution_id"])["status"] == "CLOSED"


def test_reconciliation_replays_offline_exit_before_final_wallet_inventory_check(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    rest = FakeRest()
    store1 = BybitStateStore(path, clock_ms=lambda: 1_000_000)
    account1 = BybitSpotAccount(store1)
    account1.update_wallet(wallet(btc="0"))
    adapter1 = BybitSpotExecutionAdapter(
        rest, store1, account1, {"BTCUSDT": instrument()}, clock_ms=lambda: 1_000_000
    )  # type: ignore[arg-type]
    adapter1.set_private_connected(True)
    assert adapter1.reconcile()["complete"] is True
    response = adapter1.submit_approved_plan(request())
    _fill_entry(rest, adapter1, response, "0.2", "offline-entry")
    trade = store1.trade(response["execution_id"])
    tp = {
        "orderId": "offline-tp", "orderLinkId": trade["tp_order_link"],
        "parentOrderLinkId": trade["entry_order_link"], "stopOrderType": "TakeProfit",
        "side": "Sell", "orderStatus": "Filled", "qty": "0.1999", "cumExecQty": "0.1999",
    }
    adapter1.on_order(tp)
    store1.close()

    rest.orders = []
    rest.history = [
        {
            "orderId": response["order_id"], "orderLinkId": response["order_link_id"],
            "side": "Buy", "orderStatus": "Filled", "qty": trade["requested_qty"],
            "cumExecQty": "0.2", "takeProfit": "120", "stopLoss": "90",
        },
        tp,
    ]
    rest.exec_rows = [
        {
            "execId": "offline-entry", "orderId": response["order_id"],
            "orderLinkId": response["order_link_id"], "side": "Buy", "execQty": "0.2",
            "execPrice": "99", "execFee": "0.0001", "feeCurrency": "BTC",
        },
        {
            "execId": "offline-exit", "orderId": "offline-tp",
            "orderLinkId": trade["tp_order_link"], "side": "Sell", "execQty": "0.1999",
            "execPrice": "120", "execFee": "0", "feeCurrency": "USDT",
        },
    ]
    rest.wallet = wallet(btc="0")
    store2 = BybitStateStore(path, clock_ms=lambda: 1_001_000)
    account2 = BybitSpotAccount(store2)
    adapter2 = BybitSpotExecutionAdapter(
        rest, store2, account2, {"BTCUSDT": instrument()}, clock_ms=lambda: 1_001_000
    )  # type: ignore[arg-type]
    adapter2.set_private_connected(True)
    result = adapter2.reconcile()
    assert result["complete"] is True
    assert store2.managed_open_quantity("BTCUSDT") == 0
    assert account2.reconciled is True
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
    bad = request()
    bad["risk"]["margin_mode"] = "cross"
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


def test_create_timeout_plus_lookup_timeout_stays_ambiguous_and_never_retries_blindly(stack, monkeypatch) -> None:
    store, _, rest, adapter = stack

    def timeout(*_args: object, **_kwargs: object):
        raise BybitDeadlineExceeded("deadline")

    monkeypatch.setattr(rest, "place_spot_order", timeout)
    monkeypatch.setattr(rest, "open_orders", timeout)
    with pytest.raises(ExecutionAmbiguous, match="reconciliation_required"):
        adapter.submit_approved_plan(request())
    trades = store.open_trades()
    assert len(trades) == 1
    assert trades[0]["status"] == "AMBIGUOUS_SUBMISSION"
    assert store.has_ambiguity()
    assert adapter.reconciliation_complete is False


# ----------------------------------------------------------------------
# The attached-TP/SL protection row, exactly as live Bybit Demo reports it.
#
# WP2-attach (2026-09-12) dumped every key of the row an accepted Spot Limit
# BUY carrying takeProfit + stopLoss + tpOrderType/slOrderType=Market creates.
# It names no parent: the orderLinkId is exchange-generated and numeric, and
# neither parentOrderLinkId nor orderFilter is present at all.  Nothing but the
# approved TP/SL pair identifies its owner.
# ----------------------------------------------------------------------

def attached_protection_row(
    *, order_id: str = "2302186006629321986", qty: str = "0.4999", status: str = "Untriggered"
) -> dict[str, Any]:
    return {
        "symbol": "BTCUSDT",
        "orderId": order_id,
        "orderLinkId": "2302186006629321987",
        "side": "Sell",
        "orderType": "",
        "orderStatus": status,
        "stopOrderType": "BidirectionalTpslOrder",
        "triggerDirection": 0,
        "qty": qty,
        "leavesQty": qty,
        "cumExecQty": "0",
        "price": "0.0",
        "triggerPrice": "0.0",
        "takeProfit": "120",
        "stopLoss": "90",
        "tpLimitPrice": "0",
        "slLimitPrice": "0",
        "isLeverage": "0",
        "reduceOnly": False,
        "closeOnTrigger": False,
    }


def test_exchange_generated_attached_protection_row_is_adopted_and_verifies(stack) -> None:
    """The row that protects our fill must be bound to our trade, not disowned.

    It arrives with an exchange-generated identity and no parent field, so the
    only honest binding is the approved pair it was built from.  Left unbound it
    reads as somebody else's live Sell locking our base.
    """

    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.5", "attached-entry-fill")
    adapter.on_order({**rest.orders[0], "orderStatus": "Filled", "cumExecQty": "0.5"})
    observed = adapter.foreign_activity_observed

    assert adapter.on_order(attached_protection_row()) is True

    rows = store.order_rows(response["execution_id"])
    protective = [row for row in rows if row["role"] == "protective"]
    assert len(protective) == 1
    assert protective[0]["order_id"] == "2302186006629321986"
    trade = store.trade(response["execution_id"])
    assert trade["protected_qty"] == "0.4999"
    assert trade["protection_state"] == "VERIFIED_NATIVE_OCO"
    # Never foreign, and therefore never an encroachment on our own inventory.
    assert adapter.foreign_activity_observed == observed
    # The window between the entry going Filled and the protective row arriving
    # is genuinely unprotected; adopting the row is what closes it again.
    assert trade["reconciliation_state"] == "RECONCILED"
    assert trade["ambiguity_reason"] == ""
    assert store.has_ambiguity() is False


def test_attached_protection_row_is_adopted_through_reconciliation_too(stack) -> None:
    """Restart path: the row is discovered by listing, not by a live event."""

    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.5", "attached-reconcile-fill")
    rest.orders.append(attached_protection_row())

    result = adapter.reconcile()

    assert result["complete"] is True
    assert result["foreign_activity"]["orders"] == 0
    protective = [
        row for row in store.order_rows(response["execution_id"]) if row["role"] == "protective"
    ]
    assert [row["order_id"] for row in protective] == ["2302186006629321986"]
    trade = store.trade(response["execution_id"])
    assert trade["protection_state"] in BybitSpotExecutionAdapter.PROTECTED_STATES


def test_attached_protection_adoption_refuses_to_guess_between_two_owners(stack) -> None:
    """Two candidate trades: adoption blocks rather than picking one."""

    store, _, rest, adapter = stack
    first = adapter.submit_approved_plan(request(suffix="1"))
    second = adapter.submit_approved_plan(request(suffix="2"))
    _fill_entry(rest, adapter, first, "0.5", "ambiguous-fill-1")
    _fill_entry(rest, adapter, second, "0.5", "ambiguous-fill-2")

    assert adapter.on_order(attached_protection_row()) is False

    assert adapter.reconciliation_complete is False
    assert adapter.reconciliation_reason == "attached_protection_adoption_ambiguous"
    for response in (first, second):
        trade = store.trade(response["execution_id"])
        assert trade["ambiguity_reason"] == "attached_protection_adoption_ambiguous"
    assert not [
        row
        for response in (first, second)
        for row in store.order_rows(response["execution_id"])
        if row["role"] == "protective"
    ]


def test_attached_protection_is_cancelled_under_its_own_order_filter(stack) -> None:
    """A wrong filter answers 170213 -- which the adapter reads as proof of absence."""

    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.5", "attached-cancel-fill")
    adapter.on_order(attached_protection_row())

    assert adapter.cancel_protection(response["execution_id"]) == 1

    cancel = rest.cancel_calls[-1]
    assert cancel["orderId"] == "2302186006629321986"
    assert cancel["orderFilter"] == "BidirectionalTpslOrder"


def test_attached_protection_arriving_before_its_entry_execution_is_kept(stack) -> None:
    """The order event can beat the execution event; managed then still reads zero.

    Cancelling the protection the exchange attached to that very fill, because a
    number known to be stale says nothing is held, would strip held inventory.
    """

    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    # Entry reports its fill; its execution event has not arrived.
    adapter.on_order({**rest.orders[0], "orderStatus": "Filled", "cumExecQty": "0.5"})
    assert store.trade(response["execution_id"])["managed_open_qty"] == "0"

    assert adapter.on_order(attached_protection_row()) is True

    assert rest.cancel_calls == []
    rows = store.order_rows(response["execution_id"])
    assert [row["role"] for row in rows if row["role"] == "protective"] == ["protective"]
    trade = store.trade(response["execution_id"])
    assert trade["ambiguity_reason"] != "protective_orders_without_managed_inventory"


def test_foreign_fill_on_a_managed_symbol_is_never_claimed_and_does_not_block(stack) -> None:
    """Finding 5: foreign activity is recorded, never adopted, and not a blocker.

    Before, any unbound fill on a managed symbol stopped every new entry until
    it aged out of Bybit's 7-day history.  Ownership is decided by identity,
    and the wallet authority decides whether foreign activity touched it.
    """

    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.2", "known-entry")
    unrelated = {
        "execId": "unknown-sell", "orderId": "unknown-order", "orderLinkId": "external-link",
        "symbol": "BTCUSDT", "side": "Sell", "execQty": "0.1", "execPrice": "110",
        "execFee": "0", "feeCurrency": "USDT",
    }
    observed = adapter.foreign_activity_observed
    assert adapter.on_execution(unrelated) is False
    assert store.managed_open_quantity("BTCUSDT") == Decimal("0.1999")
    assert adapter.foreign_activity_observed == observed + 1
    assert adapter.reconciliation_complete is True
    rest.exec_rows.append(unrelated)
    result = adapter.reconcile()
    assert result["complete"] is True
    assert result["foreign_activity"]["executions"] == 1
    assert store.managed_open_quantity("BTCUSDT") == Decimal("0.1999")
    assert not store.execution_exists("unknown-sell")


def test_unbound_fill_carrying_a_strategy_identity_blocks_until_reconciled(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.2", "known-entry")
    ours_but_unbound = {
        "execId": "lost-strategy-fill", "orderId": "lost-order", "orderLinkId": "p3-lost-link",
        "symbol": "BTCUSDT", "side": "Sell", "execQty": "0.1", "execPrice": "110",
        "execFee": "0", "feeCurrency": "USDT",
    }
    assert adapter.on_execution(ours_but_unbound) is False
    assert store.managed_open_quantity("BTCUSDT") == Decimal("0.1999")
    assert adapter.reconciliation_complete is False
    assert adapter.reconciliation_reason == "unbound_strategy_execution"
    rest.exec_rows.append(ours_but_unbound)
    result = adapter.reconcile()
    assert result["complete"] is False
    assert "execution:lost-strategy-fill" in result["orphaned"]


def test_foreign_sell_locking_owned_inventory_blocks_as_encroachment(stack) -> None:
    store, _, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.2", "known-entry")
    assert adapter.reconcile()["complete"] is True
    # 2 BTC in the wallet, 0.1999 owned: a foreign SELL locking 1.9 leaves 0.1,
    # so honouring it would sell inventory the strategy owns.
    rest.orders.append({
        "orderId": "foreign-sell", "orderLinkId": "manual", "symbol": "BTCUSDT",
        "side": "Sell", "orderType": "Limit", "orderStatus": "New",
        "qty": "1.9", "cumExecQty": "0", "price": "150",
    })
    result = adapter.reconcile()
    assert result["complete"] is False
    assert result["encroachment"] == ["BTC"]
    assert "foreign_inventory_encroachment" in result["reason"]
    # A foreign sell that leaves owned inventory intact is only observed.
    rest.orders[-1]["qty"] = "1.5"
    result = adapter.reconcile()
    assert result["complete"] is True
    assert result["foreign_activity"]["active_foreign_sells"] == 1


# ---------------------------------------------------------------------------
# Spot MARKET intent under MARKETABLE_LIMIT_ATTACHED, the default posture.
#
# WP2-Limit (live demo, 2026-09-12) proved an IOC Limit BUY carrying takeProfit
# + stopLoss with tpOrderType/slOrderType=Market is accepted and creates its
# protection atomically with the fill.  The market entry therefore has no
# unprotected window and no post-fill stop to install.
# ---------------------------------------------------------------------------


@pytest.fixture
def marketable_stack(tmp_path: Path):
    clock, quote = Clock(), Quote()
    store, account, rest, adapter = build_market_stack(
        tmp_path, clock=clock, quote=quote, mode="MARKETABLE_LIMIT_ATTACHED"
    )
    yield store, account, rest, adapter, clock, quote
    store.close()


def test_market_intent_is_sent_as_an_ioc_limit_at_the_worst_tolerated_price(
    marketable_stack,
) -> None:
    store, _, rest, adapter, _, _ = marketable_stack
    response = adapter.submit_approved_plan(request("MARKET"))

    payload = rest.place_calls[0]
    assert payload["orderType"] == "Limit" and payload["timeInForce"] == "IOC"
    # Priced at the plan's own max_entry_price: it fills at that price or better
    # and IOC cancels the remainder, so nothing rests above the market.
    assert payload["price"] == "100.5"
    assert payload["takeProfit"] == "120" and payload["stopLoss"] == "90"
    assert payload["tpOrderType"] == payload["slOrderType"] == "Market"
    assert payload["orderFilter"] == "Order" and payload["isLeverage"] == 0
    # The degraded market shape is gone: no marketUnit, no slippage bound.
    assert not ({"marketUnit", "slippageTolerance", "slippageToleranceType"} & payload.keys())
    # Sized at the live ask exactly as the degraded market entry sizes it, so
    # the risk semantics of a market entry do not move with the protection mode.
    assert payload["qty"] == "0.501"
    assert response["protection_mode"] == "ATTACHED_SPOT_TPSL"
    assert response["take_profit_mode"] == "NATIVE_ATTACHED"
    assert "protection_notice" not in response
    trade = store.trade(response["execution_id"])
    assert trade["protection_state"] == "PENDING"
    # Nothing to wait for after the fill, so there is no protection deadline.
    assert int(trade["protection_deadline_ms"]) == 0


def test_marketable_fill_is_protected_by_the_exchange_with_no_post_fill_stop(
    marketable_stack,
) -> None:
    store, _, rest, adapter, clock, _ = marketable_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")
    adapter.on_order(attached_protection_row(qty="0.5005"))
    clock.advance(1_500)
    adapter.maintain()

    trade = store.trade(response["execution_id"])
    assert trade["protection_state"] in BybitSpotExecutionAdapter.PROTECTED_STATES
    # The whole point of the mode: no stop is installed after the fill, because
    # the exchange already holds one that arrived with the fill itself.
    assert stop_payloads(rest) == []
    assert trade["ambiguity_reason"] == ""


def test_the_170003_entry_shape_can_never_be_sent(marketable_stack) -> None:
    """Attached TP/SL without its order-type fields is refused 170003 by Bybit."""

    _, _, _, adapter, _, _ = marketable_stack
    proven = {
        "category": "spot", "symbol": "BTCUSDT", "isLeverage": 0, "side": "Buy",
        "orderType": "Limit", "qty": "0.5", "price": "100.5", "timeInForce": "IOC",
        "orderLinkId": "e-1", "orderFilter": "Order", "takeProfit": "120",
        "stopLoss": "90", "tpOrderType": "Market", "slOrderType": "Market",
    }
    adapter._assert_payload_shape(proven)  # the proven shape passes

    refused = dict(proven)
    refused.pop("tpOrderType")
    refused.pop("slOrderType")
    with pytest.raises(ExecutionRejected, match="attached_entry_payload"):
        adapter._assert_payload_shape(refused)


def test_a_take_profit_at_or_below_the_order_price_can_never_be_sent(marketable_stack) -> None:
    """170332: the attached take profit must exceed the ORDER price, not the market."""

    _, _, _, adapter, _, _ = marketable_stack
    payload = {
        "category": "spot", "symbol": "BTCUSDT", "isLeverage": 0, "side": "Buy",
        "orderType": "Limit", "qty": "0.5", "price": "100.5", "timeInForce": "IOC",
        "orderLinkId": "e-1", "orderFilter": "Order", "takeProfit": "100.4",
        "stopLoss": "90", "tpOrderType": "Market", "slOrderType": "Market",
    }
    with pytest.raises(ExecutionRejected, match="attached_entry_payload"):
        adapter._assert_payload_shape(payload)


def test_a_disabled_market_mode_still_refuses_before_any_exposure(tmp_path: Path) -> None:
    clock, quote = Clock(), Quote()
    store, _, rest, adapter = build_market_stack(
        tmp_path, clock=clock, quote=quote, mode="DISABLED"
    )
    try:
        with pytest.raises(ExecutionRejected, match="market_entry_disabled_by_protection_mode"):
            adapter.submit_approved_plan(request("MARKET"))
        assert rest.place_calls == []
        assert store.open_trades() == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Spot MARKET entries under the WP2-proved degraded protection contract:
# a native SELL tpslOrder stop for the whole filled quantity, take profit
# strategy-managed, fail closed before and after exposure.  Still selectable
# by an operator; no longer the default.
# ---------------------------------------------------------------------------


def _arm(market_stack, *, qty: str = "0.501") -> Mapping[str, Any]:
    _, _, rest, adapter, clock, _ = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty=qty)
    clock.advance(1_500)
    adapter.maintain()
    return response


def test_market_entry_is_bounded_at_the_exchange_and_sized_at_the_live_ask(market_stack) -> None:
    store, _, rest, adapter, _, _ = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    payload = rest.place_calls[0]
    assert payload["orderType"] == "Market" and payload["marketUnit"] == "baseCoin"
    assert payload["timeInForce"] == "IOC" and payload["orderFilter"] == "Order"
    # ask 99.6, tolerance 100.5, tick 0.1 -> the worst fill Bybit may give is
    # exactly the strategy's own tolerated price, enforced exchange-side.
    assert payload["slippageToleranceType"] == "TickSize"
    assert payload["slippageTolerance"] == "9"
    assert payload["isLeverage"] == 0
    assert not ({"positionIdx", "reduceOnly", "leverage", "triggerDirection"} & payload.keys())
    # Sized at the live ask (MT5 market parity), not at the planned entry.
    assert payload["qty"] == "0.501"
    assert response["protection_mode"] == "DEGRADED_SL_ONLY_NATIVE"
    assert response["take_profit_mode"] == "STRATEGY_MANAGED"
    assert response["protection_notice"] == (
        "degraded_native_stop_loss_only_take_profit_strategy_managed"
    )
    assert response["rest_acceptance_is_execution"] is False
    trade = store.trade(response["execution_id"])
    assert trade["protection_state"] == "PENDING_ENTRY_FILL"
    assert int(trade["protection_deadline_ms"]) == 1_015_000


def test_market_fill_installs_a_native_stop_and_verifies_it_from_bybits_own_report(
    market_stack,
) -> None:
    store, _, rest, adapter, _, _ = market_stack
    response = _arm(market_stack)
    stops = stop_payloads(rest)
    assert len(stops) == 1
    stop = stops[0]
    # Exactly the P3M shape WP2 proved on the live demo account.
    assert stop["side"] == "Sell" and stop["orderType"] == "Market"
    assert stop["marketUnit"] == "baseCoin" and stop["orderFilter"] == "tpslOrder"
    assert stop["triggerPrice"] == "90" and stop["qty"] == "0.500"
    assert stop["isLeverage"] == 0
    # Spot has no triggerDirection and a tpslOrder carries no timeInForce.
    assert "triggerDirection" not in stop and "timeInForce" not in stop
    assert not ({"reduceOnly", "positionIdx", "takeProfit", "stopLoss"} & stop.keys())
    trade = store.trade(response["execution_id"])
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    assert trade["protected_qty"] == "0.500"
    assert trade["managed_open_qty"] == "0.5005"  # fee dust inside one qty_step
    assert trade["take_profit_mode"] == "STRATEGY_MANAGED"
    assert trade["reconciliation_state"] == "RECONCILED"
    assert int(trade["protection_deadline_ms"]) == 0
    assert store.open_protection_obligations() == []
    assert adapter.reconciliation_complete is True


def test_partial_market_fill_is_protected_once_for_the_final_acquired_quantity(
    market_stack,
) -> None:
    store, _, rest, adapter, clock, _ = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    order_id = str(response["order_id"])
    row = next(item for item in rest.orders if item["orderId"] == order_id)
    fill_market_entry(rest, adapter, response, qty="0.2", exec_id="partial-1", status="PartiallyFilled")
    clock.advance(1_500)
    adapter.maintain()
    # While the entry is still live the stop is deliberately not raced.
    assert stop_payloads(rest) == []
    assert store.trade(response["execution_id"])["protection_state"] == "PROTECTION_PENDING"

    row["orderStatus"] = "Filled"
    row["cumExecQty"] = "0.4"
    adapter.on_order(dict(row))
    adapter.on_execution(
        {
            "execId": "partial-2", "orderId": order_id, "symbol": "BTCUSDT",
            "orderLinkId": str(response["order_link_id"]), "side": "Buy", "execQty": "0.2",
            "execPrice": "99.6", "execFee": "0.0005", "feeCurrency": "BTC", "execTime": 1_000_200,
        }
    )
    clock.advance(1_500)
    adapter.maintain()
    stops = stop_payloads(rest)
    assert len(stops) == 1  # raised to the full inventory, never duplicated
    assert stops[0]["qty"] == "0.399"
    trade = store.trade(response["execution_id"])
    assert Decimal(trade["managed_open_qty"]) == Decimal("0.399")
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"


def test_native_stop_rejection_stays_unprotected_and_blocks_further_exposure(
    market_stack,
) -> None:
    store, _, rest, adapter, clock, _ = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")

    def refuse(payload: Mapping[str, Any]) -> None:
        if payload.get("orderFilter") == "tpslOrder":
            raise BybitAPIError(170131, "Balance insufficient", retryable=False)

    rest.place_hook = refuse
    clock.advance(1_500)
    adapter.maintain()
    trade = store.trade(response["execution_id"])
    assert trade["protection_state"] == "UNPROTECTED"
    assert trade["ambiguity_reason"] == "native_stop_install_rejected:170131"
    assert trade["reconciliation_state"] == "AMBIGUOUS"
    assert adapter.reconciliation_complete is False
    # An unexpired deadline must not relabel an outright refusal as pending.
    clock.advance(1_000)
    adapter.maintain()
    assert store.trade(response["execution_id"])["protection_state"] == "UNPROTECTED"
    with pytest.raises(ExecutionRejected, match="execution_reconciliation_incomplete"):
        adapter.submit_approved_plan(request("MARKET", suffix="2"))


def test_protection_deadline_without_an_executable_stop_declares_unprotected(
    market_stack,
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")
    quote.clear()
    rest.ticker_row = {"bid1Price": "0"}  # no executable bid: never place blind
    clock.advance(1_500)
    adapter.maintain()
    assert stop_payloads(rest) == []
    clock.advance(20_000)
    adapter.maintain()
    trade = store.trade(response["execution_id"])
    assert trade["protection_state"] == "UNPROTECTED"
    assert trade["ambiguity_reason"] == "native_stop_protection_deadline_exceeded"
    assert adapter.reconciliation_complete is False


def test_stop_quantity_above_managed_inventory_is_cancelled_and_blocked(market_stack) -> None:
    store, _, rest, adapter, _, _ = market_stack
    response = _arm(market_stack)
    trade = store.trade(response["execution_id"])
    stop_row = next(row for row in rest.orders if row.get("orderFilter") == "tpslOrder")
    # The exchange reports a stop that would sell unrelated wallet holdings.
    adapter.on_order({**stop_row, "qty": "0.9", "leavesQty": "0.9"})
    updated = store.trade(response["execution_id"])
    assert updated["ambiguity_reason"] == "native_stop_quantity_exceeds_managed_inventory"
    assert updated["reconciliation_state"] == "AMBIGUOUS"
    assert any(call.get("orderFilter") == "tpslOrder" for call in rest.cancel_calls)
    assert adapter.reconciliation_complete is False


def test_unexpected_native_take_profit_on_a_degraded_trade_is_cancelled_and_blocked(
    market_stack,
) -> None:
    store, _, rest, adapter, _, _ = market_stack
    response = _arm(market_stack)
    trade = store.trade(response["execution_id"])
    adapter.on_order(
        {
            "orderId": "foreign-tp", "orderLinkId": trade["tp_order_link"], "symbol": "BTCUSDT",
            "stopOrderType": "TakeProfit", "side": "Sell", "orderStatus": "New",
            "qty": "0.5", "cumExecQty": "0", "orderFilter": "tpslOrder",
        }
    )
    updated = store.trade(response["execution_id"])
    assert updated["ambiguity_reason"] == "unexpected_native_protection_on_degraded_trade"
    assert any(call.get("orderId") == "foreign-tp" for call in rest.cancel_calls)


def test_native_stop_with_a_foreign_trigger_price_is_cancelled_and_blocked(market_stack) -> None:
    store, _, rest, adapter, _, _ = market_stack
    response = _arm(market_stack)
    stop_row = next(row for row in rest.orders if row.get("orderFilter") == "tpslOrder")
    adapter.on_order({**stop_row, "triggerPrice": "95"})
    updated = store.trade(response["execution_id"])
    assert updated["ambiguity_reason"] == "native_stop_contents_mismatch"
    assert updated["reconciliation_state"] == "AMBIGUOUS"
    assert any(call.get("orderFilter") == "tpslOrder" for call in rest.cancel_calls)


def test_stop_install_timeout_is_resent_under_the_same_deterministic_identity(
    market_stack,
) -> None:
    store, _, rest, adapter, clock, _ = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")

    def timeout(payload: Mapping[str, Any]) -> None:
        if payload.get("orderFilter") == "tpslOrder":
            rest.place_hook = None
            raise BybitDeadlineExceeded("deadline")

    rest.place_hook = timeout
    clock.advance(1_500)
    adapter.maintain()
    assert len(stop_payloads(rest)) == 1
    trade = store.trade(response["execution_id"])
    assert trade["protection_state"] == "PROTECTION_PENDING"  # a timeout is not a rejection

    clock.advance(2_000)
    adapter.maintain()
    stops = stop_payloads(rest)
    assert len(stops) == 2
    assert stops[0]["orderLinkId"] == stops[1]["orderLinkId"]  # idempotent resend
    assert stops[0]["qty"] == stops[1]["qty"]
    assert store.trade(response["execution_id"])["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"


def test_restart_reinstalls_the_missing_native_stop_from_persisted_identity(
    tmp_path: Path,
) -> None:
    clock, quote, rest = Clock(), Quote(), FakeRest()
    store1, _, _, adapter1 = build_market_stack(tmp_path, clock=clock, quote=quote, rest=rest)
    response = adapter1.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter1, response, qty="0.501")
    assert stop_payloads(rest) == []  # process died between the fill and the stop
    store1.close()

    clock.advance(5_000)
    store2, account2, _, adapter2 = build_market_stack(tmp_path, clock=clock, quote=quote, rest=rest)
    trade = store2.trade(response["execution_id"])
    assert trade["managed_open_qty"] == "0.5005"
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    assert len(stop_payloads(rest)) == 1
    assert account2.reconciled is True
    store2.close()


def test_strategy_take_profit_cancels_the_stop_then_sells_and_closes(market_stack) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = _arm(market_stack)
    execution_id = str(response["execution_id"])
    quote.set("121", "121.1")
    clock.advance(2_000)
    adapter.maintain()

    assert any(call.get("orderFilter") == "tpslOrder" for call in rest.cancel_calls)
    sell = rest.place_calls[-1]
    assert sell["side"] == "Sell" and sell["orderType"] == "Market"
    assert sell["qty"] == "0.500" and sell["timeInForce"] == "IOC"
    assert "reduceOnly" not in sell
    trade = store.trade(execution_id)
    assert trade["exit_state"] == "TAKE_PROFIT:SELL_PENDING"
    assert trade["protection_state"] == "STRATEGY_TAKE_PROFIT_EXIT_IN_PROGRESS"
    assert store.open_protection_obligations()  # blocks new exposure while exiting

    exit_row = next(row for row in rest.orders if row["orderLinkId"] == sell["orderLinkId"])
    exit_row.update({"orderStatus": "Filled", "cumExecQty": "0.500"})
    adapter.on_order(dict(exit_row))
    adapter.on_execution(
        {
            "execId": "tp-exit", "orderId": exit_row["orderId"], "symbol": "BTCUSDT",
            "orderLinkId": sell["orderLinkId"], "side": "Sell", "execQty": "0.500",
            "execPrice": "121", "execFee": "0.06", "feeCurrency": "USDT", "execTime": 1_005_000,
        }
    )
    clock.advance(2_000)
    adapter.maintain()
    trade = store.trade(execution_id)
    assert trade["exit_state"] == ""
    assert trade["protection_state"] == "DUST_BELOW_QTY_STEP"
    assert trade["reconciliation_state"] == "RECONCILED"
    assert store.open_protection_obligations() == []

    # Settled dust is retired from the open set: the venue will not let anyone
    # sell or protect it, so keeping the row open would pin BTCUSDT in the
    # managed universe for ever and make every later foreign order on it an
    # unresolvable reconciliation orphan.
    assert trade["managed_open_qty"] == "0.0005"
    assert store.open_trades() == []
    assert store.managed_symbols() == set()
    # It is retired, not forgotten: the residue is still owned, still reported,
    # and still caps anything a later sell may claim.
    assert store.managed_open_quantity("BTCUSDT") == Decimal("0.0005")
    assert [row["symbol"] for row in store.managed_inventory_rows()] == ["BTCUSDT"]


def test_only_settled_dust_is_retired_from_the_open_set(market_stack) -> None:
    """Dust retires only once the exchange has settled every claim on it."""

    store, _, rest, adapter, clock, quote = market_stack
    response = _arm(market_stack)
    execution_id = str(response["execution_id"])
    quote.set("121", "121.1")
    clock.advance(2_000)
    adapter.maintain()
    sell = rest.place_calls[-1]
    exit_row = next(row for row in rest.orders if row["orderLinkId"] == sell["orderLinkId"])
    exit_row.update({"orderStatus": "Filled", "cumExecQty": "0.500"})
    adapter.on_order(dict(exit_row))
    adapter.on_execution(
        {
            "execId": "tp-exit", "orderId": exit_row["orderId"], "symbol": "BTCUSDT",
            "orderLinkId": sell["orderLinkId"], "side": "Sell", "execQty": "0.500",
            "execPrice": "121", "execFee": "0.06", "feeCurrency": "USDT", "execTime": 1_005_000,
        }
    )
    clock.advance(2_000)
    adapter.maintain()
    assert store.trade(execution_id)["protection_state"] == "DUST_BELOW_QTY_STEP"
    assert store.open_trades() == []

    # An unresolved identity keeps the trade open even at dust size.
    store.update_trade(execution_id, reconciliation_state="AMBIGUOUS")
    assert [row["execution_id"] for row in store.open_trades()] == [execution_id]
    store.update_trade(execution_id, reconciliation_state="RECONCILED")
    assert store.open_trades() == []

    # So does an exit still in flight.
    store.update_trade(execution_id, exit_state="TAKE_PROFIT:SELL_PENDING")
    assert [row["execution_id"] for row in store.open_trades()] == [execution_id]
    store.update_trade(execution_id, exit_state="")
    assert store.open_trades() == []

    # And so does any order the exchange still reports as live.
    store.upsert_order(
        execution_id,
        "sl",
        {"orderLinkId": "still-live-stop", "orderId": "live-1", "orderStatus": "Untriggered",
         "side": "Sell", "qty": "0.0005", "cumExecQty": "0"},
    )
    assert [row["execution_id"] for row in store.open_trades()] == [execution_id]
    assert store.managed_symbols() == {"BTCUSDT"}


def test_bid_through_the_stop_exits_at_market_instead_of_placing_a_late_stop(
    market_stack,
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")
    # Spot has no triggerDirection: a SELL trigger above the market would wait
    # for a recovery instead of limiting the loss, so it must never be placed.
    quote.set("89", "89.1")
    clock.advance(1_500)
    adapter.maintain()
    assert stop_payloads(rest) == []
    sell = rest.place_calls[-1]
    assert sell["side"] == "Sell" and sell["orderType"] == "Market"
    trade = store.trade(response["execution_id"])
    assert trade["exit_state"] == "STOP_BREACH:SELL_PENDING"


def test_a_refused_strategy_exit_sell_falls_back_to_reinstalling_the_native_stop(
    market_stack,
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")

    def refuse_sell(payload: Mapping[str, Any]) -> None:
        if payload.get("side") == "Sell" and payload.get("orderFilter") == "Order":
            rest.place_hook = None
            raise BybitAPIError(170193, "Buy order price cannot be higher", retryable=False)

    rest.place_hook = refuse_sell
    quote.set("89", "89.1")
    clock.advance(1_500)
    adapter.maintain()
    trade = store.trade(response["execution_id"])
    assert trade["exit_state"] == ""  # abandoned, inventory handed back to the stop

    quote.set("99.5", "99.6")
    clock.advance(2_000)
    adapter.maintain()
    assert len(stop_payloads(rest)) == 1
    assert store.trade(response["execution_id"])["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"


@pytest.mark.parametrize(
    "bid,ask,reason",
    [
        ("120.4", "121", "market_entry_price_outside_protection_geometry"),
        ("100.6", "100.7", "market_entry_adverse_drift_exceeds_strategy_tolerance"),
        ("100.4", "100.5", "market_entry_adverse_drift_exceeds_strategy_tolerance"),
    ],
)
def test_market_entry_price_outside_the_strategy_contract_is_refused(
    market_stack, bid: str, ask: str, reason: str
) -> None:
    store, _, rest, adapter, _, quote = market_stack
    quote.set(bid, ask)
    with pytest.raises(ExecutionRejected, match=reason):
        adapter.submit_approved_plan(request("MARKET"))
    assert rest.place_calls == []
    assert store.open_trades() == []


def test_a_market_stop_below_the_exchange_minimum_is_refused_before_exposure(
    market_stack,
) -> None:
    store, _, rest, adapter, _, _ = market_stack
    # Sizing clears the entry minimums, but the base-denominated entry fee
    # leaves a net quantity whose stop notional would be refused by Bybit.
    with pytest.raises(ExecutionRejected, match="protectable_quantity_below_exchange_minimum"):
        adapter.submit_approved_plan(request("MARKET", risk_money="1.018"))
    assert rest.place_calls == []
    assert store.open_trades() == []


def test_disabled_protection_mode_refuses_market_entries_and_keeps_limit_entries(
    tmp_path: Path,
) -> None:
    clock, quote = Clock(), Quote()
    store, _, rest, adapter = build_market_stack(
        tmp_path, clock=clock, quote=quote, mode="DISABLED"
    )
    with pytest.raises(ExecutionRejected, match="market_entry_disabled_by_protection_mode"):
        adapter.submit_approved_plan(request("MARKET"))
    assert rest.place_calls == []
    limit = adapter.submit_approved_plan(request("LIMIT", suffix="limit"))
    assert limit["protection_mode"] == "ATTACHED_SPOT_TPSL"
    assert limit["take_profit_mode"] == "NATIVE_ATTACHED"
    assert "protection_notice" not in limit
    store.close()


def test_pending_native_protection_blocks_every_new_entry(market_stack) -> None:
    _, _, _, adapter, _, _ = market_stack
    adapter.submit_approved_plan(request("MARKET"))
    with pytest.raises(ExecutionRejected, match="native_protection_pending_blocks_new_exposure"):
        adapter.submit_approved_plan(request("LIMIT", suffix="2"))


# ---------------------------------------------------------------------------
# Unprotected inventory is bounded: software stop, dwell flatten, restore.
# ---------------------------------------------------------------------------


def _refuse_native_stops(payload: Mapping[str, Any]) -> None:
    if payload.get("orderFilter") == "tpslOrder":
        raise BybitAPIError(170131, "Balance insufficient", retryable=False)


def _plain_sells(rest: FakeRest) -> list[dict[str, Any]]:
    return [
        call for call in rest.place_calls
        if call.get("side") == "Sell" and call.get("orderFilter") == "Order"
    ]


def _unprotected_market_trade(market_stack_parts) -> str:
    """A filled market entry whose native stop Bybit refused outright."""

    store, _, rest, adapter, clock, _ = market_stack_parts
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")
    rest.place_hook = _refuse_native_stops
    clock.advance(1_500)
    adapter.maintain()
    execution_id = str(response["execution_id"])
    trade = store.trade(execution_id)
    assert trade["protection_state"] == "UNPROTECTED"
    assert trade["ambiguity_reason"] == "native_stop_install_rejected:170131"
    return execution_id


def test_unprotected_inventory_is_flattened_once_the_dwell_limit_passes(
    tmp_path: Path, caplog
) -> None:
    clock, quote = Clock(), Quote()
    store, account, rest, adapter = build_market_stack(
        tmp_path, clock=clock, quote=quote, unprotected_max_ms=60_000
    )
    execution_id = _unprotected_market_trade((store, account, rest, adapter, clock, quote))
    # The exposure clock starts the first time the guard sees the inventory
    # without an exchange-verified stop.
    assert int(store.trade(execution_id)["unprotected_since_ms"]) == 1_001_500

    clock.advance(59_000)
    adapter.maintain()
    assert _plain_sells(rest) == []  # within the limit: held, stop retried
    assert store.trade(execution_id)["exit_state"] == ""

    with caplog.at_level(logging.WARNING, logger="po3.bybit"):
        clock.advance(1_001)
        adapter.maintain()
    sells = _plain_sells(rest)
    assert len(sells) == 1
    assert sells[0]["orderType"] == "Market" and sells[0]["marketUnit"] == "baseCoin"
    assert sells[0]["qty"] == "0.500" and sells[0]["timeInForce"] == "IOC"
    trade = store.trade(execution_id)
    assert trade["exit_state"] == "UNPROTECTED_DWELL:SELL_PENDING"
    assert int(trade["unprotected_window_ms"]) == 60_001
    assert "bybit_unprotected_dwell_exceeded" in caplog.text
    assert store.open_protection_obligations()
    with pytest.raises(ExecutionRejected, match="execution_reconciliation_incomplete"):
        adapter.submit_approved_plan(
            {**request("LIMIT", suffix="2"), "expires_at_ms": clock() + 60_000}
        )

    exit_row = next(row for row in rest.orders if row["orderLinkId"] == sells[0]["orderLinkId"])
    exit_row.update({"orderStatus": "Filled", "cumExecQty": "0.500"})
    adapter.on_order(dict(exit_row))
    adapter.on_execution(
        {
            "execId": "dwell-exit", "orderId": exit_row["orderId"], "symbol": "BTCUSDT",
            "orderLinkId": sells[0]["orderLinkId"], "side": "Sell", "execQty": "0.500",
            "execPrice": "99.5", "execFee": "0.05", "feeCurrency": "USDT", "execTime": 1_061_600,
        }
    )
    trade = store.trade(execution_id)
    assert trade["exit_state"] == ""
    assert trade["protection_state"] == "DUST_BELOW_QTY_STEP"
    assert trade["reconciliation_state"] == "RECONCILED"
    # The trade retires from the open set on this event, so the guard never
    # sees it again: the exposure clock must already read "not exposed" while
    # the recorded window survives for the ledger.
    assert int(trade["unprotected_since_ms"]) == 0
    assert int(trade["unprotected_window_ms"]) == 60_001
    assert store.open_trades() == []
    assert store.open_protection_obligations() == []


def test_a_disabled_dwell_flatten_holds_unprotected_inventory_and_keeps_entries_blocked(
    tmp_path: Path,
) -> None:
    clock, quote = Clock(), Quote()
    store, account, rest, adapter = build_market_stack(
        tmp_path, clock=clock, quote=quote, unprotected_max_ms=0
    )
    execution_id = _unprotected_market_trade((store, account, rest, adapter, clock, quote))
    clock.advance(3_600_000)
    adapter.maintain()
    trade = store.trade(execution_id)
    assert _plain_sells(rest) == []
    assert trade["protection_state"] == "UNPROTECTED"
    assert trade["exit_state"] == ""
    assert int(trade["unprotected_since_ms"]) == 1_001_500  # still reported as exposed
    with pytest.raises(ExecutionRejected, match="execution_reconciliation_incomplete"):
        adapter.submit_approved_plan(
            {**request("LIMIT", suffix="2"), "expires_at_ms": clock() + 60_000}
        )


def test_software_stop_reads_the_rest_book_when_the_public_feed_is_down(
    market_stack, caplog
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    execution_id = _unprotected_market_trade(market_stack)
    # Still inside the stop-install backoff, with no public quote at all.
    quote.clear()
    rest.ticker_row = {"bid1Price": "89", "ask1Price": "89.1"}
    with caplog.at_level(logging.WARNING, logger="po3.bybit"):
        clock.advance(1_000)
        adapter.maintain()
    assert rest.orderbook_calls == [{"symbol": "BTCUSDT", "limit": 1, "timeout_sec": 2.0}]
    sells = _plain_sells(rest)
    assert len(sells) == 1 and sells[0]["qty"] == "0.500"
    assert store.trade(execution_id)["exit_state"] == "SOFTWARE_STOP:SELL_PENDING"
    assert "bybit_software_stop_triggered" in caplog.text
    assert "quote_source=rest_orderbook" in caplog.text


def test_a_restored_native_stop_clears_the_exposure_clock(market_stack) -> None:
    store, _, rest, adapter, clock, _ = market_stack
    execution_id = _unprotected_market_trade(market_stack)
    rest.place_hook = None
    clock.advance(15_001)  # the install backoff has passed
    adapter.maintain()
    trade = store.trade(execution_id)
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    assert trade["ambiguity_reason"] == ""
    assert int(trade["unprotected_since_ms"]) == 0
    stops = stop_payloads(rest)
    assert len(stops) == 2  # the refused send, then a fresh tranche identity
    assert stops[0]["orderLinkId"] != stops[1]["orderLinkId"]
    assert _plain_sells(rest) == []
    assert adapter.reconcile()["complete"] is True


def test_attached_limit_inventory_losing_its_protection_is_guarded_by_the_software_stop(
    market_stack,
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = adapter.submit_approved_plan(request("LIMIT"))
    execution_id = str(response["execution_id"])
    _fill_entry(rest, adapter, response, "0.2", "limit-fill-1")
    assert store.trade(execution_id)["protection_state"] == "VERIFIED_NATIVE_ATTACHED"
    summary = adapter.maintain()
    # Exchange-protected attached inventory costs the main thread nothing.
    assert summary["guarded_trades"] == 0 and summary["degraded_trades"] == 0
    assert rest.orderbook_calls == []

    # The entry stops working with no TP/SL child reported for its fill.
    order = next(row for row in rest.orders if row["orderId"] == str(response["order_id"]))
    adapter.on_order({**order, "orderStatus": "PartiallyFilledCanceled", "cumExecQty": "0.2"})
    trade = store.trade(execution_id)
    assert trade["protection_state"] == "UNPROTECTED"
    assert trade["ambiguity_reason"] == "protection_quantity_below_managed_inventory"

    clock.advance(1_000)
    assert adapter.maintain()["guarded_trades"] == 1
    assert int(store.trade(execution_id)["unprotected_since_ms"]) == 1_001_000
    assert _plain_sells(rest) == []

    quote.set("89", "89.1")
    clock.advance(1_000)
    adapter.maintain()
    sells = _plain_sells(rest)
    assert len(sells) == 1 and sells[0]["qty"] == "0.199"
    assert store.trade(execution_id)["exit_state"] == "SOFTWARE_STOP:SELL_PENDING"


# ---------------------------------------------------------------------------
# A strategy exit's sell is due the moment its protection goes terminal.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wake_raises", [False, True])
def test_a_stop_going_terminal_mid_exit_wakes_the_main_loop(tmp_path: Path, wake_raises: bool) -> None:
    wakes: list[int] = []

    def wake() -> None:
        wakes.append(1)
        if wake_raises:
            raise RuntimeError("wake target gone")

    clock, quote = Clock(), Quote()
    store, account, rest, adapter = build_market_stack(tmp_path, clock=clock, quote=quote, wake=wake)
    response = _arm((store, account, rest, adapter, clock, quote))
    execution_id = str(response["execution_id"])
    assert store.trade(execution_id)["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    acknowledged: list[dict[str, Any]] = []

    def acknowledge_only(payload: Mapping[str, Any]) -> dict[str, Any]:
        # A cancel request is only a request: the stop stays live on the book.
        acknowledged.append(dict(payload))
        return {"retCode": 0, "result": {}}

    rest.cancel_spot_order = acknowledge_only  # type: ignore[method-assign]
    quote.set("121", "121.1")
    clock.advance(2_000)
    adapter.maintain()
    assert store.trade(execution_id)["exit_state"] == "TAKE_PROFIT:CANCEL_PENDING"
    assert len(acknowledged) == 1
    assert wakes == []  # a live stop makes nothing due yet
    assert _plain_sells(rest) == []

    stop_row = next(row for row in rest.orders if row.get("orderFilter") == "tpslOrder")
    assert adapter.on_order({**stop_row, "orderStatus": "Cancelled"}) is True
    assert wakes == [1]  # a failing wake target never fails the event

    clock.advance(100)
    adapter.maintain()
    sells = _plain_sells(rest)
    assert len(sells) == 1 and sells[0]["qty"] == "0.500"
    trade = store.trade(execution_id)
    assert trade["exit_state"] == "TAKE_PROFIT:SELL_PENDING"
    # Never exposed while the stop was live; exposed only from its terminal
    # report to the sell.
    assert int(trade["unprotected_window_ms"]) == 100


# ---------------------------------------------------------------------------
# Held inventory is managed from the REST book when the public feed is down.
# ---------------------------------------------------------------------------


def test_strategy_take_profit_uses_the_rest_book_when_the_public_feed_is_down(
    market_stack,
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = _arm(market_stack)
    quote.clear()
    rest.ticker_row = {"bid1Price": "121", "ask1Price": "121.1"}
    clock.advance(2_000)
    adapter.maintain()
    assert len(rest.orderbook_calls) == 1
    sells = _plain_sells(rest)
    assert len(sells) == 1 and sells[0]["qty"] == "0.500"
    assert store.trade(str(response["execution_id"]))["exit_state"] == "TAKE_PROFIT:SELL_PENDING"


@pytest.mark.parametrize("skew_ms", [-6_000, 6_000])
def test_a_stale_or_future_rest_book_never_triggers_a_take_profit(
    market_stack, caplog, skew_ms: int
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = _arm(market_stack)
    quote.clear()
    rest.ticker_row = {"bid1Price": "121", "ask1Price": "121.1"}
    rest.clock_ms = lambda: clock() + skew_ms
    cancels = len(rest.cancel_calls)
    with caplog.at_level(logging.WARNING, logger="po3.bybit"):
        clock.advance(2_000)
        adapter.maintain()
    assert len(rest.orderbook_calls) == 1
    assert store.trade(str(response["execution_id"]))["exit_state"] == ""
    assert len(rest.cancel_calls) == cancels and _plain_sells(rest) == []
    assert "bybit_take_profit_quote_unavailable" in caplog.text


def test_the_rest_management_quote_is_cached_and_refreshed_on_its_own_clock(
    market_stack,
) -> None:
    _, _, rest, adapter, clock, quote = market_stack
    _arm(market_stack)
    quote.clear()
    rest.ticker_row = {"bid1Price": "100", "ask1Price": "100.1"}  # below the target
    clock.advance(2_000)
    adapter.maintain()
    assert len(rest.orderbook_calls) == 1
    clock.advance(1_000)  # 1.0 s old: still inside the 2 s freshness limit
    adapter.maintain()
    assert len(rest.orderbook_calls) == 1
    clock.advance(1_500)  # 2.5 s old: re-read
    adapter.maintain()
    assert len(rest.orderbook_calls) == 2

    # Entry admission never reads the REST book, however fresh a cached one is.
    with pytest.raises(ExecutionRejected, match="market_entry_live_price_unavailable"):
        adapter.submit_approved_plan(request("MARKET", suffix="2"))
    assert len(rest.orderbook_calls) == 2


def test_a_refused_rest_book_is_not_re_read_faster_than_its_refresh_interval(
    market_stack,
) -> None:
    _, _, rest, adapter, clock, quote = market_stack
    _arm(market_stack)
    quote.clear()
    rest.clock_ms = lambda: clock() - 6_000  # every snapshot is stale
    clock.advance(2_000)
    adapter.maintain()
    assert len(rest.orderbook_calls) == 1
    clock.advance(200)
    adapter.maintain()
    assert len(rest.orderbook_calls) == 1
    clock.advance(400)
    adapter.maintain()
    assert len(rest.orderbook_calls) == 2


# ---------------------------------------------------------------------------
# Reconciliation reads history from the earliest open trade.
# ---------------------------------------------------------------------------


def test_reconciliation_history_window_starts_at_the_earliest_open_trade(tmp_path: Path) -> None:
    day = 86_400_000
    clock, quote = Clock(now_ms=10 * day), Quote()
    store, _, rest, adapter = build_market_stack(tmp_path, clock=clock, quote=quote)
    # No open trade: the last 24 h, never less.
    assert set(rest.history_windows) == {
        ("order_history", 10 * day - day),
        ("executions", 10 * day - day),
    }
    assert adapter._reconcile_history_start_ms(clock()) == clock() - day

    response = adapter.submit_approved_plan(
        {**request("LIMIT"), "expires_at_ms": clock() + 60_000}
    )
    created = int(store.trade(str(response["execution_id"]))["created_ms"])
    assert created == 10 * day

    clock.advance(3 * day)
    rest.history_windows.clear()
    adapter.reconcile()
    assert ("order_history", created - 60_000) in rest.history_windows
    assert ("executions", created - 60_000) in rest.history_windows

    # Bybit keeps seven days of order history: never ask for more.
    assert adapter._reconcile_history_start_ms(30 * day) == 30 * day - 7 * day


# ---------------------------------------------------------------------------
# Only the shapes WP2 proved can reach the exchange, and a re-typed stop is
# recognised for what it is.
# ---------------------------------------------------------------------------


PROVEN_STOP: dict[str, Any] = {
    "category": "spot", "symbol": "BTCUSDT", "isLeverage": 0, "side": "Sell",
    "orderType": "Market", "marketUnit": "baseCoin", "qty": "0.5", "triggerPrice": "90",
    "orderFilter": "tpslOrder", "orderLinkId": "p3sshapegate",
}
PLAIN_MARKET_SELL: dict[str, Any] = {
    "category": "spot", "symbol": "BTCUSDT", "isLeverage": 0, "side": "Sell",
    "orderType": "Market", "qty": "0.5", "marketUnit": "baseCoin", "timeInForce": "IOC",
    "orderLinkId": "p3xshapegate", "orderFilter": "Order",
}


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({**PROVEN_STOP, "orderFilter": "OcoOrder"}, "order_filter:OcoOrder"),
        ({**PROVEN_STOP, "orderFilter": "BidirectionalTpslOrder"}, "order_filter:BidirectionalTpslOrder"),
        ({**PLAIN_MARKET_SELL, "triggerPrice": "90"}, "plain_order_trigger"),
        ({**PLAIN_MARKET_SELL, "tpslMode": "Full"}, "plain_order_trigger"),
        ({**PROVEN_STOP, "timeInForce": "GTC"}, "native_stop_payload"),
        ({**PROVEN_STOP, "side": "Buy"}, "native_stop_payload"),
        ({**PROVEN_STOP, "orderType": "Limit"}, "native_stop_payload"),
        ({**PROVEN_STOP, "marketUnit": "quoteCoin"}, "native_stop_payload"),
        ({key: value for key, value in PROVEN_STOP.items() if key != "triggerPrice"}, "native_stop_payload"),
        ({**PROVEN_STOP, "triggerPrice": "0"}, "native_stop_payload"),
    ],
)
def test_an_unproven_order_shape_never_reaches_the_exchange(
    market_stack, payload: dict[str, Any], reason: str
) -> None:
    _, _, rest, adapter, _, _ = market_stack
    with pytest.raises(ExecutionRejected, match=f"protection_shape_mismatch:{reason}"):
        adapter._place_order(payload)
    assert rest.place_calls == []


def test_the_proven_order_shapes_pass_the_shape_gate(market_stack) -> None:
    _, _, rest, adapter, _, _ = market_stack
    adapter._place_order(dict(PROVEN_STOP))
    adapter._place_order(dict(PLAIN_MARKET_SELL))
    assert [call["orderLinkId"] for call in rest.place_calls] == ["p3sshapegate", "p3xshapegate"]


def test_a_stop_the_exchange_reports_as_a_plain_limit_order_is_cancelled_and_blocked(
    market_stack, caplog
) -> None:
    store, _, rest, adapter, _, _ = market_stack
    response = _arm(market_stack)
    stop_row = next(row for row in rest.orders if row.get("orderFilter") == "tpslOrder")
    with caplog.at_level(logging.WARNING, logger="po3.bybit"):
        adapter.on_order(
            {
                **stop_row, "orderFilter": "Order", "orderType": "Limit", "price": "90",
                "stopOrderType": "", "orderStatus": "New",
            }
        )
    trade = store.trade(str(response["execution_id"]))
    assert trade["ambiguity_reason"] == "protection_shape_mismatch:native_stop"
    assert trade["reconciliation_state"] == "AMBIGUOUS"
    # Cancelled as the plain order the exchange says it is.
    assert any(
        call.get("orderId") == stop_row["orderId"] and call.get("orderFilter") == "Order"
        for call in rest.cancel_calls
    )
    assert "bybit_protection_shape_mismatch" in caplog.text
    assert adapter.reconciliation_complete is False


def test_a_silently_retyped_stop_is_found_by_the_default_listing_read_back(market_stack) -> None:
    store, _, rest, adapter, clock, _ = market_stack
    create = rest.place_spot_order

    def retype_stops(payload: Mapping[str, Any]) -> dict[str, Any]:
        # WP2: the exchange accepts the stop but lists it as a plain limit
        # SELL, which the tpslOrder listing never returns.
        result = create(payload)
        if payload.get("orderFilter") == "tpslOrder":
            row = rest.orders[-1]
            row.update({"orderFilter": "Order", "orderType": "Limit", "price": "90", "orderStatus": "New"})
            row.pop("stopOrderType", None)
            row.pop("triggerPrice", None)
        return result

    rest.place_spot_order = retype_stops  # type: ignore[method-assign]
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")
    clock.advance(1_500)
    adapter.maintain()
    trade = store.trade(str(response["execution_id"]))
    assert len(stop_payloads(rest)) == 1
    assert trade["protection_state"] != "VERIFIED_NATIVE_SL_ONLY"
    assert trade["ambiguity_reason"] == "protection_shape_mismatch:native_stop"
    assert any(call.get("orderFilter") == "Order" for call in rest.cancel_calls)


# ---------------------------------------------------------------------------
# Quantities the exchange will not protect.
# ---------------------------------------------------------------------------


def test_a_limit_whose_net_inventory_could_never_carry_a_stop_is_refused(market_stack) -> None:
    store, _, rest, adapter, _, _ = market_stack
    # 0.052 BTC clears the entry minimums; less the base-denominated fee the
    # stop would carry 0.051 x 90 = 4.59 USDT, below the 5 USDT minimum.
    with pytest.raises(ExecutionRejected, match="protectable_quantity_below_exchange_minimum"):
        adapter.submit_approved_plan(request("LIMIT", risk_money="1.1"))
    assert rest.place_calls == []
    assert store.open_trades() == []


def test_an_unprotectable_residual_is_held_without_blocking_and_keeps_its_take_profit(
    market_stack, caplog
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    execution_id = str(response["execution_id"])
    # The IOC fills only 0.05; net 0.0495 would carry a 0.049 x 90 = 4.41 stop.
    fill_market_entry(rest, adapter, response, qty="0.05", status="PartiallyFilledCanceled")
    clock.advance(1_500)
    adapter.maintain()
    trade = store.trade(execution_id)
    assert trade["managed_open_qty"] == "0.0495"
    assert trade["protection_state"] == "UNPROTECTABLE_RESIDUAL"
    assert trade["reconciliation_state"] == "RECONCILED"
    assert stop_payloads(rest) == []
    # There is no live stop to grow either, so the residual is genuinely
    # unprotectable rather than merely un-placeable as a separate order.
    assert rest.amend_calls == []
    assert store.open_protection_obligations() == []
    assert adapter.reconciliation_complete is True
    limit = adapter.submit_approved_plan(request("LIMIT", suffix="2"))
    assert limit["protection_mode"] == "ATTACHED_SPOT_TPSL"

    # At the stop the same minimums refuse the sell: reported, not attempted.
    quote.set("89", "89.1")
    with caplog.at_level(logging.WARNING, logger="po3.bybit"):
        clock.advance(1_000)
        adapter.maintain()
    assert _plain_sells(rest) == []
    assert "bybit_protective_exit_unsellable" in caplog.text

    # At the target it is sellable, and the strategy take profit sells it.
    quote.set("121", "121.1")
    clock.advance(1_000)
    adapter.maintain()
    sells = _plain_sells(rest)
    assert len(sells) == 1 and sells[0]["qty"] == "0.049"
    assert store.trade(execution_id)["exit_state"] == "TAKE_PROFIT:SELL_PENDING"


def test_a_remainder_above_the_minimum_gets_its_own_tranche_stop(market_stack) -> None:
    store, _, rest, adapter, clock, _ = market_stack
    response = _arm(market_stack)
    execution_id = str(response["execution_id"])
    # 0.100 uncovered: 9 USDT at the trigger, so a second stop is placeable.
    store.update_trade(execution_id, managed_open_qty=Decimal("0.6"))
    clock.advance(2_000)
    adapter.maintain()
    trade = store.trade(execution_id)
    assert len(stop_payloads(rest)) == 2
    assert rest.amend_calls == []  # a placeable tranche is never an amend
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    assert trade["protected_qty"] == "0.600"
    assert store.open_protection_obligations() == []


def test_a_remainder_too_small_for_its_own_stop_grows_the_live_stop(
    market_stack, caplog
) -> None:
    """The remainder below the exchange minimum is covered, not abandoned.

    0.030 BTC triggering at 90 is 2.70 USDT, under the 5 USDT minimum notional,
    so Bybit refuses a *new* stop for it.  WP2-A1 proved on live demo, twice,
    that amending a live stop raises its quantity -- which is the only way that
    remainder can ever be protected.
    """

    store, _, rest, adapter, clock, _ = market_stack
    response = _arm(market_stack)
    execution_id = str(response["execution_id"])
    store.update_trade(execution_id, managed_open_qty=Decimal("0.53"))
    with caplog.at_level(logging.WARNING, logger="po3.bybit"):
        clock.advance(2_000)
        adapter.maintain()
    # The stop that exists grew; no second, un-placeable order was attempted.
    assert len(stop_payloads(rest)) == 1
    # Exactly the payload proved on demo: anything else answers 170003/170213.
    assert rest.amend_calls == [
        {
            "category": "spot",
            "symbol": "BTCUSDT",
            "orderId": "order-2",
            "qty": "0.53",
            "orderFilter": "tpslOrder",
        }
    ]
    trade = store.trade(execution_id)
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    # REST acceptance is not protection: the covered quantity is the one Bybit
    # reported back, so the read-back after the amend is what proves it.
    assert trade["protected_qty"] == "0.53"
    assert store.open_protection_obligations() == []
    assert "bybit_native_stop_quantity_amended" in caplog.text


def test_a_grown_stop_never_exceeds_what_the_wallet_actually_holds(market_stack) -> None:
    """The amend is bounded by inventory, so it can never become an oversell."""

    store, account, rest, adapter, clock, _ = market_stack
    response = _arm(market_stack)
    execution_id = str(response["execution_id"])
    store.update_trade(execution_id, managed_open_qty=Decimal("0.53"))
    account.update_wallet(wallet(btc="0.51"))
    clock.advance(2_000)
    adapter.maintain()
    assert [call["qty"] for call in rest.amend_calls] == ["0.51"]
    trade = store.trade(execution_id)
    # 0.02 stays uncovered because the wallet does not hold it -- reported as
    # the bounded residual it is, not silently claimed as protected.
    assert trade["protected_qty"] == "0.51"
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"


def test_an_unverified_stop_is_never_grown(market_stack) -> None:
    """Only a stop Bybit itself reported in the proved shape may be amended.

    A row the exchange has not confirmed could be any order at all; resizing it
    would be re-using contents that were never verified.
    """

    store, _, rest, adapter, clock, _ = market_stack
    response = _arm(market_stack)
    execution_id = str(response["execution_id"])
    # Bybit stops reporting the stop, so nothing proves its contents any more.
    rest.orders = [row for row in rest.orders if row.get("orderFilter") != "tpslOrder"]
    for row in store.order_rows(execution_id):
        if row["role"] != "sl":
            continue
        store.upsert_order(
            execution_id,
            "sl",
            {
                "orderLinkId": str(row["order_link_id"]),
                "orderStatus": "Untriggered",
                "side": "Sell",
                "qty": str(row["qty"]),
                "cumExecQty": "0",
            },
        )
    store.update_trade(execution_id, managed_open_qty=Decimal("0.53"))
    clock.advance(2_000)
    adapter.maintain()
    assert rest.amend_calls == []


# ---------------------------------------------------------------------------
# Exit sells: a refused attempt never blocks the next, and ambiguity is scoped.
# ---------------------------------------------------------------------------


def test_a_refused_exit_sell_is_retried_under_a_new_identity(market_stack) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")

    def refuse_first_sell(payload: Mapping[str, Any]) -> None:
        if payload.get("side") == "Sell" and payload.get("orderFilter") == "Order":
            rest.place_hook = None
            raise BybitAPIError(170193, "Order price cannot be lower", retryable=False)

    rest.place_hook = refuse_first_sell
    quote.set("89", "89.1")  # stays through the stop
    clock.advance(1_500)
    adapter.maintain()
    assert store.trade(str(response["execution_id"]))["exit_state"] == ""  # abandoned

    clock.advance(15_001)  # the exit retry backoff has passed
    adapter.maintain()
    sells = _plain_sells(rest)
    assert len(sells) == 2
    assert sells[0]["orderLinkId"] != sells[1]["orderLinkId"]
    assert sells[0]["qty"] == sells[1]["qty"] == "0.500"
    assert store.trade(str(response["execution_id"]))["exit_state"] == "STOP_BREACH:SELL_PENDING"


def _ambiguous_peer(store: BybitStateStore, symbol: str, base: str) -> str:
    peer = f"peer-{base.lower()}"
    store.create_trade(
        execution_id=peer,
        request_id=f"{peer}-request",
        request={"peer": peer},
        symbol=symbol,
        base_coin=base,
        quote_coin="USDT",
        order_type="LIMIT",
        entry_order_link=f"p3epeer{base.lower()}",
        tp_order_link=f"p3tpeer{base.lower()}",
        sl_order_link=f"p3speer{base.lower()}",
        requested_qty=Decimal("0.1"),
        protection_mode="ATTACHED_SPOT_TPSL",
    )
    store.block_trade(peer, "sell_submission_ambiguous")
    return peer


@pytest.mark.parametrize(
    "peer_symbol,peer_base,blocked",
    [("BTCUSDT", "BTC", True), ("ETHUSDT", "ETH", False)],
)
def test_a_protective_exit_is_held_only_by_ambiguity_on_its_own_base(
    market_stack, caplog, peer_symbol: str, peer_base: str, blocked: bool
) -> None:
    store, _, rest, adapter, clock, quote = market_stack
    execution_id = _unprotected_market_trade(market_stack)
    _ambiguous_peer(store, peer_symbol, peer_base)
    quote.set("89", "89.1")
    with caplog.at_level(logging.WARNING, logger="po3.bybit"):
        clock.advance(1_000)
        adapter.maintain()
    trade = store.trade(execution_id)
    if blocked:
        # Another trade's unproven sale of the same coin leaves this held
        # quantity unproven too: no sell may reach the wallet.
        assert _plain_sells(rest) == []
        assert trade["exit_state"] == ""
        assert "reason=sell_requires_unambiguous_execution_state" in caplog.text
    else:
        sells = _plain_sells(rest)
        assert len(sells) == 1 and sells[0]["qty"] == "0.500"
        assert trade["exit_state"] == "SOFTWARE_STOP:SELL_PENDING"


def test_an_ordinary_sell_is_held_by_any_ambiguity_a_protective_one_only_by_its_own_base(
    market_stack,
) -> None:
    store, _, rest, adapter, _, _ = market_stack
    response = _arm(market_stack)
    execution_id = str(response["execution_id"])
    _ambiguous_peer(store, "ETHUSDT", "ETH")
    placed = len(rest.place_calls)
    with pytest.raises(ExecutionRejected, match="sell_requires_unambiguous_execution_state"):
        adapter.sell_exit(execution_id, Decimal("0.5005"))
    # Past the ambiguity gate, the protective sell meets the next one: the
    # live native stop must be cancelled and confirmed first.
    with pytest.raises(
        ExecutionRejected, match="sell_requires_entry_and_native_protection_cancel_confirmation"
    ):
        adapter.sell_exit(execution_id, Decimal("0.5005"), protective=True)
    assert len(rest.place_calls) == placed
