from __future__ import annotations

import hashlib
import json
import time
from decimal import Decimal
from typing import Any, Mapping

from .account import BybitSpotAccount, SpotAccountError
from .models import Instrument, dec
from .rest import BybitAPIError, BybitDeadlineExceeded, BybitRestClient
from .state import ACTIVE_ORDER_STATES, BybitStateStore, payload_hash


class ExecutionRejected(RuntimeError):
    broker_submission_attempted = False


class ExecutionAmbiguous(ExecutionRejected):
    broker_submission_attempted = True


def _order_link(role: str, execution_id: str) -> str:
    digest = hashlib.sha256(f"{role}|{execution_id}".encode("utf-8")).hexdigest()[:30]
    # 33 chars, inside Bybit's 36-character orderLinkId ceiling.
    return f"p3{role}{digest}"


def _execution_id(request: Mapping[str, Any]) -> str:
    material = "|".join(
        (
            str(request.get("system_request_id", "")),
            str(request.get("candidate_hash", "")),
            str(request.get("execution_fingerprint", "")),
            str(request.get("action", "")),
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class BybitSpotExecutionAdapter:
    """Long-only Spot execution and identity-bound recovery authority."""

    SCHEMA_VERSION = "bybit_spot_execution_request_v1"
    RESPONSE_SCHEMA_VERSION = "bybit_spot_execution_response_v1"
    PROTECTION_TOLERANCE_STEPS = Decimal("0.51")
    FORBIDDEN_FIELDS = {
        "leverage",
        "margin",
        "margin_mode",
        "position_idx",
        "positionIdx",
        "reduce_only",
        "reduceOnly",
        "close_on_trigger",
        "closeOnTrigger",
        "liquidation_price",
        "hedge_mode",
    }

    def __init__(
        self,
        rest: BybitRestClient,
        store: BybitStateStore,
        account: BybitSpotAccount,
        instruments: Mapping[str, Instrument],
        *,
        fee_rate: Decimal = Decimal("0.001"),
        slippage_rate: Decimal = Decimal("0.001"),
        max_open_trades: int = 55,
        clock_ms=lambda: int(time.time() * 1000),
    ) -> None:
        self.rest = rest
        self.store = store
        self.account = account
        # The service refreshes the authoritative instrument catalog in-place.
        # Keep that live mapping; a startup copy would permanently remain empty.
        self.instruments = instruments
        self.fee_rate = fee_rate
        self.slippage_rate = slippage_rate
        self.max_open_trades = max(1, max_open_trades)
        self.clock_ms = clock_ms
        self.private_connected = False
        self.reconciliation_complete = False
        self.reconciliation_reason = "startup_reconciliation_required"

    def set_private_connected(self, connected: bool) -> None:
        self.private_connected = connected
        if not connected:
            self.reconciliation_complete = False
            self.reconciliation_reason = "private_websocket_disconnected"

    def _validate_request(self, request: Mapping[str, Any]) -> tuple[Instrument, str]:
        forbidden = sorted(self.FORBIDDEN_FIELDS.intersection(request))
        if forbidden:
            raise ExecutionRejected("derivative_or_margin_fields_forbidden:" + ",".join(forbidden))
        if request.get("schema_version") != self.SCHEMA_VERSION:
            raise ExecutionRejected("execution_schema_incompatible")
        if request.get("venue") != "BYBIT" or request.get("category") != "spot":
            raise ExecutionRejected("venue_or_category_invalid")
        if request.get("action") != "OPEN" or request.get("side") != "BUY":
            raise ExecutionRejected("spot_open_must_be_long_buy")
        if request.get("quantity") not in (None, "", 0, "0"):
            raise ExecutionRejected("mql_quantity_authority_forbidden")
        order_type = str(request.get("order_type", "")).upper()
        if order_type not in {"MARKET", "LIMIT"}:
            raise ExecutionRejected("order_type_invalid")
        required_identity = ("request_id", "system_request_id", "candidate_hash", "execution_fingerprint")
        if any(not str(request.get(key, "")).strip() for key in required_identity):
            raise ExecutionRejected("execution_identity_incomplete")
        mt5_symbol = str(request.get("mt5_symbol", ""))
        bybit_symbol = str(request.get("bybit_symbol", ""))
        instrument = self.instruments.get(bybit_symbol)
        if instrument is None or instrument.mt5_symbol != mt5_symbol or not instrument.tradable:
            raise ExecutionRejected("symbol_metadata_missing_or_mapping_invalid")
        entry, stop, target = dec(request.get("entry")), dec(request.get("stop_loss")), dec(request.get("take_profit"))
        if entry <= 0 or stop <= 0 or target <= 0 or not (stop < entry < target):
            raise ExecutionRejected("spot_buy_protection_geometry_invalid")
        try:
            expires = int(request.get("expires_at_ms", 0))
        except (TypeError, ValueError) as exc:
            raise ExecutionRejected("execution_request_expiry_invalid") from exc
        if expires <= self.clock_ms():
            raise ExecutionRejected("execution_request_expired")
        return instrument, order_type

    def _read_risk(self, request: Mapping[str, Any]) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        raw = request.get("risk")
        if not isinstance(raw, Mapping):
            raise ExecutionRejected("risk_contract_missing")
        multiplier = Decimal("1")
        components = raw.get("multipliers", {})
        if not isinstance(components, Mapping):
            raise ExecutionRejected("risk_multipliers_invalid")
        for value in components.values():
            component = dec(value)
            if component <= 0 or component > 1:
                raise ExecutionRejected("risk_multiplier_out_of_range")
            multiplier *= component
        return (
            dec(raw.get("money")),
            dec(raw.get("percent")),
            dec(raw.get("max_percent")),
            multiplier,
        )

    def _find_order(self, order_link_id: str) -> dict[str, Any] | None:
        for row in self.rest.open_orders():
            if str(row.get("orderLinkId", "")) == order_link_id:
                return row
        for row in self.rest.order_history(start_ms=self.clock_ms() - 7 * 86_400_000):
            if str(row.get("orderLinkId", "")) == order_link_id:
                return row
        return None

    def submit_approved_plan(self, request: Mapping[str, Any]) -> dict[str, Any]:
        instrument, order_type = self._validate_request(request)
        if not self.private_connected:
            raise ExecutionRejected("private_websocket_not_connected")
        if not self.reconciliation_complete or self.store.has_ambiguity():
            raise ExecutionRejected("execution_reconciliation_incomplete:" + self.reconciliation_reason)
        execution_id = _execution_id(request)
        existing = self.store.trade(execution_id)
        if existing is not None:
            if str(existing["request_hash"]) != payload_hash(request):
                raise ExecutionRejected("execution_identity_payload_mismatch")
            return self._response(existing, idempotent=True)
        if len(self.store.open_trades()) >= self.max_open_trades:
            raise ExecutionRejected("max_strategy_trades_reached")
        # Current V5 Spot documents native attached TP/SL for Limit entries only.
        # Sending a Market BUY and hoping two independent exits can be installed
        # afterwards can over-sell unrelated wallet inventory. Refuse before the
        # BUY, while retaining explicit adapter support for the market request as
        # a safe, typed rejection rather than silently converting its semantics.
        if order_type == "MARKET":
            raise ExecutionRejected("market_entry_native_oco_unavailable_fail_closed_before_exposure")

        entry = dec(request["entry"])
        stop = dec(request["stop_loss"])
        target = dec(request["take_profit"])
        risk_money, risk_pct, max_risk_pct, risk_multiplier = self._read_risk(request)
        try:
            qty = self.account.size_buy(
                instrument,
                entry=entry,
                stop=stop,
                risk_money=risk_money,
                risk_pct=risk_pct,
                max_risk_pct=max_risk_pct,
                risk_multiplier=risk_multiplier,
                fee_rate=self.fee_rate,
                slippage_rate=self.slippage_rate,
                market=False,
            )
        except SpotAccountError as exc:
            raise ExecutionRejected(str(exc)) from exc

        entry_link = _order_link("e", execution_id)
        tp_link = _order_link("t", execution_id)
        sl_link = _order_link("s", execution_id)
        created, trade = self.store.create_trade(
            execution_id=execution_id,
            request_id=str(request["request_id"]),
            request=request,
            symbol=instrument.symbol,
            base_coin=instrument.base_coin,
            quote_coin=instrument.quote_coin,
            order_type=order_type,
            entry_order_link=entry_link,
            tp_order_link=tp_link,
            sl_order_link=sl_link,
            requested_qty=qty,
            protection_mode="ATTACHED_SPOT_TPSL",
        )
        if not created:
            return self._response(trade, idempotent=True)

        order_record = {
            "orderLinkId": entry_link,
            "side": "Buy",
            "orderStatus": "Created",
            "qty": str(qty),
            "cumExecQty": "0",
            "price": str(entry),
            "takeProfit": str(target),
            "stopLoss": str(stop),
        }
        self.store.upsert_order(execution_id, "entry", order_record)
        payload = {
            "category": "spot",
            "symbol": instrument.symbol,
            "side": "Buy",
            "orderType": "Limit",
            "qty": str(qty),
            "price": str(entry),
            "timeInForce": "GTC",
            "orderLinkId": entry_link,
            "orderFilter": "Order",
            "takeProfit": str(target),
            "stopLoss": str(stop),
            "tpOrderType": "Market",
            "slOrderType": "Market",
        }
        try:
            response = self.rest.place_spot_order(payload)
            result = response.get("result", {})
            order_id = str(result.get("orderId", "")) if isinstance(result, Mapping) else ""
            if not order_id:
                raise BybitAPIError("SCHEMA", "create_order_id_missing")
            order_record["orderId"] = order_id
            order_record["orderStatus"] = "REST_ACK"
            self.store.upsert_order(execution_id, "entry", order_record)
            self.store.update_trade(execution_id, status="REST_ACK", entry_order_id=order_id)
        except BybitAPIError as exc:
            if not exc.retryable:
                self.store.update_trade(
                    execution_id,
                    status="REJECTED",
                    protection_state="NOT_REQUIRED",
                    reconciliation_state="RECONCILED",
                    ambiguity_reason="",
                )
                raise ExecutionRejected(f"bybit_order_rejected:{exc.code}") from exc
            recovered = self._find_order(entry_link)
            if recovered is None:
                self.store.update_trade(
                    execution_id,
                    status="AMBIGUOUS_SUBMISSION",
                    reconciliation_state="AMBIGUOUS",
                    ambiguity_reason="rest_timeout_order_presence_unknown",
                )
                raise ExecutionAmbiguous("rest_submission_ambiguous_reconciliation_required")
            self.on_order(recovered)
        except (BybitDeadlineExceeded, OSError):
            # REST acceptance is not fill authority, but a timeout also is not a
            # rejection. Reconcile the deterministic orderLinkId before allowing
            # any caller retry to create another economic request.
            recovered = self._find_order(entry_link)
            if recovered is None:
                self.store.update_trade(
                    execution_id,
                    status="AMBIGUOUS_SUBMISSION",
                    reconciliation_state="AMBIGUOUS",
                    ambiguity_reason="rest_timeout_order_presence_unknown",
                )
                raise ExecutionAmbiguous("rest_submission_ambiguous_reconciliation_required")
            self.on_order(recovered)
        trade = self.store.trade(execution_id)
        assert trade is not None
        response = self._response(trade, idempotent=False)
        self.store.set_request_result(str(request["request_id"]), "REST_ACK", response)
        return response

    def _response(self, trade: Mapping[str, Any], *, idempotent: bool) -> dict[str, Any]:
        return {
            "schema_version": self.RESPONSE_SCHEMA_VERSION,
            "venue": "BYBIT",
            "category": "spot",
            "request_id": str(trade["request_id"]),
            "execution_id": str(trade["execution_id"]),
            "order_link_id": str(trade["entry_order_link"]),
            "order_id": str(trade["entry_order_id"]),
            "state": str(trade["status"]),
            "rest_acceptance_is_execution": False,
            "idempotent_replay": idempotent,
            "protection_state": str(trade["protection_state"]),
            "reconciliation_state": str(trade["reconciliation_state"]),
        }

    def _role_for_order(self, trade: Mapping[str, Any], raw: Mapping[str, Any]) -> str:
        link = str(raw.get("orderLinkId", ""))
        if link == trade["entry_order_link"]:
            return "entry"
        if link == trade["tp_order_link"]:
            return "tp"
        if link == trade["sl_order_link"]:
            return "sl"
        kind = str(raw.get("stopOrderType", "")).lower()
        if "takeprofit" in kind or str(raw.get("ocoTriggerBy", "")) == "OcoTriggerByTp":
            return "tp"
        if "stoploss" in kind or str(raw.get("ocoTriggerBy", "")) == "OcoTriggerBySl":
            return "sl"
        return "protective" if str(raw.get("parentOrderLinkId", "")) == trade["entry_order_link"] else "entry"

    def on_order(self, raw: Mapping[str, Any]) -> bool:
        order_link = str(raw.get("orderLinkId", ""))
        order_id = str(raw.get("orderId", ""))
        parent = str(raw.get("parentOrderLinkId", ""))
        trade = self.store.trade_for_order(order_link, order_id)
        if trade is None and parent:
            trade = self.store.trade_for_order(parent)
        if trade is None:
            if order_link.startswith("p3") or parent.startswith("p3"):
                self.store.set_service_state("orphan_order", order_link or order_id)
                self.reconciliation_complete = False
                self.reconciliation_reason = "identity_bound_orphan_order"
            return False
        role = self._role_for_order(trade, raw)
        mutable = dict(raw)
        if not order_link:
            # Exchange-created attached children may omit a client ID. Bind the
            # immutable exchange order ID under the deterministic expected role.
            mutable["orderLinkId"] = str(trade["tp_order_link"] if role == "tp" else trade["sl_order_link"])
        self.store.upsert_order(str(trade["execution_id"]), role, mutable)
        fields: dict[str, Any] = {"status": str(raw.get("orderStatus", trade["status"]))}
        if role == "entry" and order_id:
            fields["entry_order_id"] = order_id
        elif role == "tp" and order_id:
            fields["tp_order_id"] = order_id
        elif role == "sl" and order_id:
            fields["sl_order_id"] = order_id
        self.store.update_trade(str(trade["execution_id"]), **fields)
        if role == "entry" and str(raw.get("orderStatus", "")) in ACTIVE_ORDER_STATES:
            if dec(raw.get("takeProfit")) <= 0 or dec(raw.get("stopLoss")) <= 0:
                self.store.block_trade(str(trade["execution_id"]), "active_entry_missing_native_protection")
                self.reconciliation_complete = False
                self.reconciliation_reason = "active_entry_missing_native_protection"
                return False
        self.verify_protection(str(trade["execution_id"]))
        if role in {"tp", "sl"} and str(raw.get("orderStatus", "")) == "Filled":
            self._cancel_sibling(str(trade["execution_id"]), role)
        return True

    def on_execution(self, raw: Mapping[str, Any]) -> bool:
        recorded, role = self.store.record_execution(raw)
        if not recorded:
            if role == "orphan_execution" and (
                str(raw.get("orderLinkId", "")).startswith("p3")
            ):
                self.store.set_service_state("orphan_execution", str(raw.get("execId", "")))
                self.reconciliation_complete = False
                self.reconciliation_reason = "identity_bound_orphan_execution"
            return False
        if role in {"oversell", "side_mismatch"}:
            self.reconciliation_complete = False
            self.reconciliation_reason = (
                "exit_exceeds_managed_inventory" if role == "oversell"
                else "execution_side_identity_mismatch"
            )
            return True
        trade = self.store.trade_for_order(str(raw.get("orderLinkId", "")), str(raw.get("orderId", "")))
        if trade:
            self.verify_protection(str(trade["execution_id"]))
            if role in {"tp", "sl"}:
                self._cancel_sibling(str(trade["execution_id"]), role)
        return True

    def verify_protection(self, execution_id: str) -> bool:
        trade = self.store.trade(execution_id)
        if trade is None:
            return False
        managed = dec(trade["managed_open_qty"])
        rows = self.store.order_rows(execution_id)
        entry_rows = [row for row in rows if row["role"] == "entry"]
        if managed <= 0:
            active_entry_rows = [row for row in entry_rows if row["status"] in ACTIVE_ORDER_STATES]
            if active_entry_rows:
                exchange_armed = False
                for row in active_entry_rows:
                    if row["status"] == "Created":
                        continue
                    try:
                        raw = json.loads(str(row["raw_json"]))
                    except json.JSONDecodeError:
                        continue
                    if dec(raw.get("takeProfit")) > 0 and dec(raw.get("stopLoss")) > 0:
                        exchange_armed = True
                        break
                if not exchange_armed:
                    self.store.block_trade(execution_id, "active_entry_missing_native_protection")
                    self.reconciliation_complete = False
                    self.reconciliation_reason = "active_entry_missing_native_protection"
                    return False
                self.store.update_trade(
                    execution_id,
                    protected_qty=Decimal("0"),
                    protection_state="ARMED_NATIVE_ATTACHED",
                    reconciliation_state="RECONCILED",
                    ambiguity_reason="",
                )
                return True
            if str(trade["reconciliation_state"]) == "AMBIGUOUS" and str(trade["ambiguity_reason"]):
                return False
            self.store.update_trade(
                execution_id,
                protected_qty=Decimal("0"),
                protection_state="NOT_REQUIRED",
                reconciliation_state="RECONCILED",
                ambiguity_reason="",
            )
            return True
        tp_rows = [row for row in rows if row["role"] == "tp" and row["status"] in ACTIVE_ORDER_STATES]
        sl_rows = [row for row in rows if row["role"] == "sl" and row["status"] in ACTIVE_ORDER_STATES]
        tolerance = self.instruments[str(trade["symbol"])].qty_step * self.PROTECTION_TOLERANCE_STEPS
        explicit_qty = min(
            max((dec(row["qty"]) for row in tp_rows), default=Decimal("0")),
            max((dec(row["qty"]) for row in sl_rows), default=Decimal("0")),
        )
        attached = False
        for row in entry_rows:
            # A locally persisted create payload or REST acknowledgement is not
            # proof that exchange-side protection exists. Only a state observed
            # through the private stream or REST reconciliation may establish it.
            if row["status"] not in ACTIVE_ORDER_STATES:
                continue
            try:
                raw = json.loads(str(row["raw_json"]))
            except json.JSONDecodeError:
                continue
            attached = dec(raw.get("takeProfit")) > 0 and dec(raw.get("stopLoss")) > 0
            if attached:
                break
        protected = max(explicit_qty, managed if attached else Decimal("0"))
        if protected + tolerance >= managed:
            self.store.update_trade(
                execution_id,
                protected_qty=protected,
                protection_state="VERIFIED_NATIVE_ATTACHED" if attached else "VERIFIED_NATIVE_OCO",
                reconciliation_state="RECONCILED",
                ambiguity_reason="",
            )
            return True
        self.store.update_trade(
            execution_id,
            protected_qty=protected,
            protection_state="UNPROTECTED",
            reconciliation_state="AMBIGUOUS",
            ambiguity_reason="protection_quantity_below_managed_inventory",
        )
        self.reconciliation_complete = False
        self.reconciliation_reason = "unprotected_managed_inventory"
        return False

    def _cancel_sibling(self, execution_id: str, filled_role: str) -> None:
        sibling = "sl" if filled_role == "tp" else "tp"
        for row in self.store.order_rows(execution_id):
            if row["role"] != sibling or row["status"] not in ACTIVE_ORDER_STATES:
                continue
            payload = {
                "category": "spot",
                "symbol": self.store.trade(execution_id)["symbol"],  # type: ignore[index]
                "orderId": row["order_id"] or None,
                "orderLinkId": row["order_link_id"] if not row["order_id"] else None,
                "orderFilter": "tpslOrder",
            }
            try:
                self.rest.cancel_spot_order(payload)
            except (BybitAPIError, BybitDeadlineExceeded, OSError):
                self.store.block_trade(execution_id, "sibling_cancel_ambiguous")

    def cancel(self, execution_id: str) -> dict[str, Any]:
        trade = self.store.trade(execution_id)
        if trade is None:
            raise ExecutionRejected("trade_identity_unknown")
        response = self.rest.cancel_spot_order(
            {
                "category": "spot",
                "symbol": trade["symbol"],
                "orderId": trade["entry_order_id"] or None,
                "orderLinkId": trade["entry_order_link"] if not trade["entry_order_id"] else None,
                "orderFilter": "Order",
            }
        )
        self.store.update_trade(execution_id, status="CANCEL_ACK_PENDING_WS")
        return response

    def cancel_protection(self, execution_id: str) -> int:
        """Request both native siblings cancelled; WS cancellation remains authority."""

        trade = self.store.trade(execution_id)
        if trade is None:
            raise ExecutionRejected("trade_identity_unknown")
        active = [
            row
            for row in self.store.order_rows(execution_id)
            if row["role"] in {"tp", "sl"} and row["status"] in ACTIVE_ORDER_STATES
        ]
        if not active:
            raise ExecutionRejected("protective_order_identity_unavailable")
        requested = 0
        for row in active:
            self.rest.cancel_spot_order(
                {
                    "category": "spot",
                    "symbol": trade["symbol"],
                    "orderId": row["order_id"] or None,
                    "orderLinkId": row["order_link_id"] if not row["order_id"] else None,
                    "orderFilter": "tpslOrder",
                }
            )
            requested += 1
        self.store.update_trade(execution_id, protection_state="CANCEL_PENDING")
        return requested

    def replace_limit(self, execution_id: str, *, price: Decimal, quantity: Decimal | None = None) -> dict[str, Any]:
        trade = self.store.trade(execution_id)
        if trade is None or trade["order_type"] != "LIMIT":
            raise ExecutionRejected("replace_requires_known_limit_entry")
        payload: dict[str, Any] = {
            "category": "spot",
            "symbol": trade["symbol"],
            "orderId": trade["entry_order_id"] or None,
            "orderLinkId": trade["entry_order_link"] if not trade["entry_order_id"] else None,
            "price": str(price),
        }
        if quantity is not None:
            payload["qty"] = str(quantity)
        return self.rest.amend_spot_order(payload)

    def sell_exit(self, execution_id: str, quantity: Decimal, *, market: bool = True, price: Decimal | None = None) -> dict[str, Any]:
        trade = self.store.trade(execution_id)
        if trade is None:
            raise ExecutionRejected("trade_identity_unknown")
        instrument = self.instruments[str(trade["symbol"])]
        try:
            qty = self.account.validate_sell(instrument, quantity)
        except SpotAccountError as exc:
            raise ExecutionRejected(str(exc)) from exc
        link = _order_link("x", f"{execution_id}|{len(self.store.order_rows(execution_id))}")
        payload: dict[str, Any] = {
            "category": "spot",
            "symbol": instrument.symbol,
            "side": "Sell",
            "orderType": "Market" if market else "Limit",
            "qty": str(qty),
            "marketUnit": "baseCoin" if market else None,
            "price": str(price) if not market and price is not None else None,
            "timeInForce": "IOC" if market else "GTC",
            "orderLinkId": link,
            "orderFilter": "Order",
        }
        response = self.rest.place_spot_order(payload)
        result = response.get("result", {})
        self.store.upsert_order(
            execution_id,
            "exit",
            {
                "orderLinkId": link,
                "orderId": result.get("orderId", "") if isinstance(result, Mapping) else "",
                "side": "Sell",
                "orderStatus": "REST_ACK",
                "qty": str(qty),
                "cumExecQty": "0",
            },
        )
        return response

    def reconcile(self) -> dict[str, Any]:
        self.reconciliation_complete = False
        self.reconciliation_reason = "reconciliation_running"
        self.account.update_wallet(self.rest.wallet_balance())
        if not self.account.reconciled:
            self.reconciliation_reason = self.account.block_reason
            return {"complete": False, "reason": self.reconciliation_reason}
        known = self.store.open_trades()
        known_links = {
            str(trade[key])
            for trade in known
            for key in ("entry_order_link", "tp_order_link", "sl_order_link")
        }
        orders = self.rest.open_orders() + self.rest.order_history(
            start_ms=self.clock_ms() - 7 * 86_400_000
        )
        orphaned: list[str] = []
        observed_links: set[str] = set()
        for raw in orders:
            link = str(raw.get("orderLinkId", ""))
            parent = str(raw.get("parentOrderLinkId", ""))
            if (link.startswith("p3") or parent.startswith("p3")) and link not in known_links and parent not in known_links:
                orphaned.append(link or str(raw.get("orderId", "")))
                continue
            if link:
                observed_links.add(link)
            if parent:
                observed_links.add(parent)
            self.on_order(raw)
        for raw in self.rest.executions(start_ms=self.clock_ms() - 7 * 86_400_000):
            self.on_execution(raw)
        duplicates: list[str] = []
        unprotected: list[str] = []
        missing_orders: list[str] = []
        for trade in self.store.open_trades():
            if (
                dec(trade["managed_open_qty"]) <= 0
                and str(trade["status"]) not in {"REJECTED", "CANCELLED", "CLOSED"}
                and str(trade["entry_order_link"]) not in observed_links
            ):
                self.store.block_trade(str(trade["execution_id"]), "identity_bound_entry_order_missing")
                missing_orders.append(str(trade["execution_id"]))
            rows = self.store.order_rows(str(trade["execution_id"]))
            for role in ("tp", "sl"):
                if sum(1 for row in rows if row["role"] == role and row["status"] in ACTIVE_ORDER_STATES) > 1:
                    duplicates.append(f"{trade['execution_id']}:{role}")
            if not self.verify_protection(str(trade["execution_id"])):
                unprotected.append(str(trade["execution_id"]))
        if orphaned or duplicates or unprotected or missing_orders or self.store.has_ambiguity():
            reason_parts = []
            if orphaned:
                reason_parts.append("orphan_orders")
            if duplicates:
                reason_parts.append("duplicate_protection")
            if unprotected:
                reason_parts.append("unprotected_inventory")
            if missing_orders:
                reason_parts.append("missing_identity_bound_orders")
            if self.store.has_ambiguity() and not reason_parts:
                reason_parts.append("ambiguous_state")
            self.reconciliation_reason = "+".join(reason_parts)
            return {
                "complete": False,
                "reason": self.reconciliation_reason,
                "orphaned": orphaned,
                "duplicates": duplicates,
                "unprotected": unprotected,
                "missing_orders": missing_orders,
            }
        self.reconciliation_complete = self.private_connected
        self.reconciliation_reason = "" if self.private_connected else "private_websocket_not_connected"
        return {"complete": self.reconciliation_complete, "reason": self.reconciliation_reason}
