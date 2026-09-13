from __future__ import annotations

import hashlib
import json
import logging
import time
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import penalty
from .account import BuySizing, BybitSpotAccount, SpotAccountError
from .chunking import (
    SPLIT_STATE_PARTIAL,
    SPLIT_STATE_SINGLE,
    SPLIT_STATE_SPLIT,
    OrderSplitError,
    SplitPlan,
    placeable_ceiling,
    plan_child_quantities,
)
from .cost import TRADE_COST_MODEL_VERSION, FeeRateBook, cost_error_from_expected_row, realized_trade_cost
from .io import atomic_write_json
from .models import Instrument, dec
from .outcome import TRADE_OUTCOME_SCHEMA_VERSION, build_trade_outcome
from .research import (
    RESEARCH_RECORD_SCHEMA_VERSION,
    STAGE_ENTRY_RESIZED,
    STAGE_ENTRY_SIZED,
    STAGE_TRADE_CLOSED,
    classify_payload,
    sizing_field_authority,
    trade_closed_field_authority,
)
from .rest import BybitAPIError, BybitDeadlineExceeded, BybitRestClient
from .state import (
    ACTIVE_ORDER_STATES,
    PROTECTION_MODE_DEGRADED,
    BybitStateStore,
    canonical_json,
    payload_hash,
)


LOGGER = logging.getLogger("po3.bybit")


class ExecutionRejected(RuntimeError):
    broker_submission_attempted = False


class ExecutionAmbiguous(ExecutionRejected):
    broker_submission_attempted = True


class _EntryRefused(Exception):
    """Bybit definitively refused one entry create (never a transport doubt)."""

    def __init__(self, code: Any) -> None:
        super().__init__(f"entry_refused:{code}")
        self.code = code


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


def _floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("quantity_step_missing")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


class BybitSpotExecutionAdapter:
    """Long-only Spot execution and identity-bound recovery authority."""

    SCHEMA_VERSION = "bybit_spot_execution_request_v1"
    RESPONSE_SCHEMA_VERSION = "bybit_spot_execution_response_v1"
    # A base-denominated entry fee can leave less than one tradable quantity
    # step. Such dust cannot be protected or sold independently, so the exact
    # exchange step is the only tolerated protection/closure difference.
    PROTECTION_TOLERANCE_STEPS = Decimal("0.999999999")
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
        "isLeverage",
    }
    # 170141 is the Spot "Duplicate clientOrderId" code: resending a
    # deterministic orderLinkId that already exists proves presence, not failure.
    DUPLICATE_REQUEST_CODES = {10014, 110072, 170141, "10014", "110072", "170141"}
    # 170131 is the Spot "Insufficient balance" refusal of a create: the order
    # was never made, so ONE smaller resubmission after a wallet re-read cannot
    # duplicate exposure (reference parity: bybit_spot_python place_order).
    INSUFFICIENT_BALANCE_CODES = frozenset({170131, "170131"})
    INSUFFICIENT_BALANCE_FINAL_REASON = "insufficient_quote_balance_after_refresh"
    PROTECTION_MODE_ATTACHED = "ATTACHED_SPOT_TPSL"
    PROTECTION_MODE_DEGRADED = PROTECTION_MODE_DEGRADED
    # The one row an accepted attached-TP/SL Spot entry creates, dumped in full
    # from live demo (WP2-attach, 2026-09-12): a Sell carrying both takeProfit
    # and stopLoss, orderType "", price/triggerPrice "0.0", qty fee-adjusted by
    # Bybit itself.  It names no parent: its orderLinkId is exchange-generated
    # and it carries neither parentOrderLinkId nor orderFilter, which is why it
    # has to be adopted by content rather than read off an identity field.
    ATTACHED_PROTECTION_STOP_ORDER_TYPE = "BidirectionalTpslOrder"
    TAKE_PROFIT_NATIVE = "NATIVE_ATTACHED"
    TAKE_PROFIT_STRATEGY = "STRATEGY_MANAGED"
    # Only a status the exchange itself reported proves a native stop exists.
    # "Created" is a local pre-send record and "REST_ACK" a local acknowledgement.
    EXCHANGE_OBSERVED_ACTIVE = {"New", "PartiallyFilled", "Untriggered", "Triggered"}
    EXIT_TAKE_PROFIT = "TAKE_PROFIT"
    EXIT_STOP_BREACH = "STOP_BREACH"
    # The bid crossed the stop while no exchange-verified stop protected the
    # inventory (pending, refused, consolidating or residual protection).
    EXIT_SOFTWARE_STOP = "SOFTWARE_STOP"
    # Inventory stayed without verified native protection longer than
    # BYBIT_UNPROTECTED_MAX_SEC: flatten instead of holding it unprotected.
    EXIT_UNPROTECTED_DWELL = "UNPROTECTED_DWELL"
    # Weak-trade management (bybit_spot/penalty.py): a full close, and a
    # partial reduction that sells only the planned cut and re-protects the
    # remainder with a native stop plus the strategy take profit.
    EXIT_PENALTY_EXIT = "PENALTY_EXIT"
    EXIT_PENALTY_CUT = "PENALTY_CUT"
    PENALTY_EXIT_KINDS = frozenset({"PENALTY_EXIT", "PENALTY_CUT"})
    # States under which held inventory is exchange-protected and settled, so
    # a management reduction may begin.  Pending or doubtful protection is the
    # guard's business first.
    PENALTY_ELIGIBLE_PROTECTION_STATES = frozenset(
        {"VERIFIED_NATIVE_SL_ONLY", "VERIFIED_NATIVE_ATTACHED", "VERIFIED_NATIVE_OCO", "UNPROTECTABLE_RESIDUAL"}
    )
    PENALTY_EVALUATION_INTERVAL_MS = 1_000
    CLOSED_BAR_REFRESH_MS = 5_000
    OUTCOME_SWEEP_INTERVAL_MS = 60_000
    EXIT_CANCEL_PENDING = "CANCEL_PENDING"
    EXIT_SELL_PENDING = "SELL_PENDING"
    REST_REFRESH_INTERVAL_MS = 1_000
    STALE_REFRESH_INTERVAL_MS = 30_000
    RECONCILE_REQUEST_INTERVAL_MS = 5_000
    # A management quote read from REST is used only while this young, on its
    # own clock; it never feeds entry readiness (the public feed alone does).
    MANAGEMENT_QUOTE_MAX_AGE_MS = 2_000
    MANAGEMENT_QUOTE_REFRESH_MS = 500
    MANAGEMENT_QUOTE_TIMEOUT_SEC = 2.0
    # Reconciliation reads order/execution history from the earliest open
    # trade, never less than this, never more than Bybit's 7-day window.
    RECONCILE_MIN_LOOKBACK_MS = 86_400_000
    RECONCILE_MAX_LOOKBACK_MS = 7 * 86_400_000
    # Bybit "order does not exist" on cancel: exchange proof of absence.
    ORDER_NOT_FOUND_CODES = {170213, 110001, "170213", "110001"}
    # WP2 proved OcoOrder is silently downgraded to a plain limit SELL for held
    # Spot inventory, so it may never be sent.  Only these filters are sendable.
    SENDABLE_ORDER_FILTERS = {"Order", "tpslOrder"}
    # The exact P3M shape WP2 proved: nothing may be added or dropped.
    NATIVE_STOP_PAYLOAD_KEYS = frozenset(
        {
            "category",
            "symbol",
            "isLeverage",
            "side",
            "orderType",
            "marketUnit",
            "qty",
            "triggerPrice",
            "orderFilter",
            "orderLinkId",
        }
    )
    # The exact entry shape WP2-Limit proved (L1X/L2X): without tpOrderType and
    # slOrderType the identical order is refused 170003, and 170332 additionally
    # requires the take profit to exceed the ORDER price, not merely the market.
    ATTACHED_ENTRY_PAYLOAD_KEYS = frozenset(
        {
            "category",
            "symbol",
            "isLeverage",
            "side",
            "orderType",
            "qty",
            "price",
            "timeInForce",
            "orderLinkId",
            "orderFilter",
            "takeProfit",
            "stopLoss",
            "tpOrderType",
            "slOrderType",
        }
    )
    MARKET_MODE_MARKETABLE_ATTACHED = "MARKETABLE_LIMIT_ATTACHED"
    MARKET_MODE_DEGRADED_SL_ONLY = "DEGRADED_SL_ONLY"
    PROTECTION_SHAPE_MISMATCH = "protection_shape_mismatch"
    UNPROTECTABLE_RESIDUAL = "UNPROTECTABLE_RESIDUAL"
    # Protection states under which held inventory is either exchange-protected
    # or has nothing the exchange would let anyone protect.
    PROTECTED_STATES = {
        "VERIFIED_NATIVE_SL_ONLY",
        "VERIFIED_NATIVE_ATTACHED",
        "VERIFIED_NATIVE_OCO",
        "NOT_REQUIRED",
        "DUST_BELOW_QTY_STEP",
        "UNPROTECTABLE_RESIDUAL",
    }
    # Bybit bounds a Spot market BUY at ask1 + N x tickSize, N in [1, 10000].
    MAX_SLIPPAGE_TOLERANCE_TICKS = 10_000
    PROTECTION_ONLY_AMBIGUITY_REASONS = {
        "protection_quantity_below_managed_inventory",
        "active_entry_missing_native_protection",
    }
    TERMINAL_AMBIGUITY_REASONS = {
        "exit_exceeds_managed_inventory",
        "execution_side_identity_mismatch",
    }
    # Ambiguities that describe failed or doubtful *protection* of inventory the
    # execution rows prove.  Selling that inventory is the risk-reducing answer,
    # so a protective exit may proceed under them.  Execution gaps, identity
    # loss and ambiguous submissions are deliberately absent: there the held
    # quantity itself is unproven and a sell could reach unrelated holdings.
    PROTECTIVE_EXIT_PERMITTED_REASONS = PROTECTION_ONLY_AMBIGUITY_REASONS | {
        "native_stop_protection_deadline_exceeded",
        "native_stop_contents_mismatch",
        "native_stop_quantity_exceeds_managed_inventory",
        "strategy_exit_protection_deadline_exceeded",
        "unexpected_native_protection_on_degraded_trade",
        "unprotected_managed_inventory",
    }
    PROTECTIVE_EXIT_PERMITTED_PREFIXES = (
        "native_stop_install_rejected:",
        "protection_shape_mismatch",
        "duplicate_active_protection:",
    )
    # A stop Bybit definitively refused is not an installation in progress.
    # Only a stop the exchange later reports may clear it; never a timer.
    DEFINITIVE_PROTECTION_FAILURE_PREFIX = "native_stop_install_rejected:"

    def __init__(
        self,
        rest: BybitRestClient,
        store: BybitStateStore,
        account: BybitSpotAccount,
        instruments: Mapping[str, Instrument],
        *,
        fee_rate: Decimal = Decimal("0.001"),
        slippage_rate: Decimal = Decimal("0.001"),
        fee_book: FeeRateBook | None = None,
        exit_slippage_multiplier: Decimal = Decimal("1"),
        max_total_cost_r: Decimal = Decimal("0.24"),
        balance_fallback_enabled: bool = True,
        balance_fallback_pct: Decimal = Decimal("0.99"),
        order_split_enabled: bool = False,
        max_child_order_notional: Decimal = Decimal("0"),
        max_child_orders: int = 1,
        max_open_trades: int = 55,
        clock_ms=lambda: int(time.time() * 1000),
        price_provider: Callable[[str], tuple[Decimal, Decimal] | None] | None = None,
        market_protection_mode: str = "DEGRADED_SL_ONLY",
        protection_deadline_ms: int = 15_000,
        unprotected_max_ms: int = 300_000,
        reconcile_min_lookback_ms: int | None = None,
        wake: Callable[[], None] | None = None,
        penalty_enabled: bool = True,
        outcome_dir: Path | None = None,
    ) -> None:
        self.rest = rest
        self.store = store
        self.account = account
        # The service refreshes the authoritative instrument catalog in-place.
        # Keep that live mapping; a startup copy would permanently remain empty.
        self.instruments = instruments
        self.fee_rate = fee_rate
        self.slippage_rate = slippage_rate
        # The account's per-symbol fee table.  Without one every symbol is
        # priced at ``fee_rate`` and the persisted expectation says so
        # (fee_rate_source=configured_fallback); the service always injects the
        # book it refreshes.  The multiplier default is cost.py's neutral ONE:
        # the operator's policy (BYBIT_COST_SLIPPAGE_EXIT_MULTIPLIER) is injected
        # by the service, never assumed here.
        self.fee_book = fee_book if fee_book is not None else FeeRateBook(rest, fallback_taker=fee_rate)
        self.exit_slippage_multiplier = Decimal(exit_slippage_multiplier)
        self.max_total_cost_r = Decimal(max_total_cost_r)
        self.balance_fallback_enabled = bool(balance_fallback_enabled)
        self.balance_fallback_pct = Decimal(balance_fallback_pct)
        # R5.  Defaults are the single-order shape this adapter has always had,
        # so nothing splits unless the operator armed it; the service injects
        # BYBIT_ORDER_SPLIT_ENABLED / _MAX_CHILD_ORDERS / _MAX_CHILD_ORDER_NOTIONAL.
        self.order_split_enabled = bool(order_split_enabled)
        self.max_child_order_notional = Decimal(max_child_order_notional)
        self.max_child_orders = max(1, int(max_child_orders))
        self.max_open_trades = max(1, max_open_trades)
        self.clock_ms = clock_ms
        self.private_connected = False
        self.reconciliation_complete = False
        self.reconciliation_reason = "startup_reconciliation_required"
        # Reasons observed through the private stream that a later event of the
        # same pair may legitimately resolve (for example an order update that
        # announces a fill before its execution event is delivered).  They are
        # never persisted into the trade ledger; only the authoritative
        # reconcile() may persist or clear order-ledger gaps.
        self._transient_event_reasons: set[str] = set()
        # Poisons that only a new authoritative reconcile() can clear (ambiguous
        # submissions, identity-bound orphans already proven by live state).
        self._reconciliation_required_reasons: set[str] = set()
        # Live best bid/ask, or None whenever the public feed is not ready.  A
        # market entry and every native-stop placement require it.
        self.price_provider = price_provider
        self.market_protection_mode = str(market_protection_mode).strip().upper()
        self.protection_deadline_ms = max(3_000, int(protection_deadline_ms))
        self._last_refresh_ms: dict[str, int] = {}
        self._stop_install_backoff_until: dict[str, int] = {}
        self._exit_retry_after_ms: dict[str, int] = {}
        self._last_reconcile_request_ms = -(10**15)
        # 0 disables the dwell flatten; the service banner says so loudly.
        self.unprotected_max_ms = max(0, int(unprotected_max_ms))
        # The reconciliation lookback floor.  It is what makes "a restart never
        # duplicates an order it already placed" hold: an order this process
        # placed just before a crash must still be inside the window when it
        # comes back.  Shortening it below the class default is permitted and
        # announced loudly, never silently.
        self.reconcile_min_lookback_ms = self._resolve_reconcile_min_lookback_ms(
            reconcile_min_lookback_ms
        )
        # Wakes the main-thread loop when a private event makes main-thread
        # work due now (a strategy exit's stop went terminal).  Placement
        # itself never runs on a websocket thread.
        self._wake = wake
        self._management_quotes: dict[str, tuple[Decimal, Decimal, int]] = {}
        # Foreign (non-strategy) SELL orders still live on the exchange, keyed
        # by exchange identity: symbol and the base quantity they lock.
        self._foreign_active_sells: dict[str, tuple[str, Decimal]] = {}
        self.foreign_activity_observed = 0
        self._logged_once: set[str] = set()
        # Weak-trade management runs on every held, settled, protected trade.
        # Disabling it is an operator decision the service banner announces.
        self.penalty_enabled = bool(penalty_enabled)
        # Where closed-trade records are published; None keeps them in the
        # ledger only (tests, preflight).
        self.outcome_dir = outcome_dir
        self._closed_bars: dict[tuple[str, int], tuple[int, Decimal]] = {}
        self._last_outcome_sweep_ms = -(10**15)

    def _log_once(self, key: str) -> bool:
        if key in self._logged_once:
            return False
        self._logged_once.add(key)
        return True

    def _request_wake(self) -> None:
        if self._wake is not None:
            try:
                self._wake()
            except Exception:  # a wake hint can never fail an event
                pass

    @staticmethod
    def _is_strategy_identity(link: str, parent: str = "") -> bool:
        return link.startswith("p3") or parent.startswith("p3")

    def _orphan_acknowledged(self, identity: str) -> bool:
        """Has the operator examined exactly this identity and disowned it?

        Read from the database on every call rather than cached, so withdrawing
        an acknowledgement re-blocks immediately and a long-lived process can
        never hold a stale permission.  The call site is the rare branch where
        a strategy-prefixed identity has no owning trade, so the read costs
        nothing in the normal path.
        """

        if not identity:
            return False
        try:
            return identity in self.store.acknowledged_orphan_identities()
        except Exception:
            # Unreadable acknowledgement state means unacknowledged: the gate
            # closes, it never opens, on its own failure.
            LOGGER.exception("bybit_acknowledged_orphan_lookup_failed identity=%s", identity)
            return False

    @staticmethod
    def _below_stop_minimum(instrument: Instrument, qty: Decimal, stop: Decimal) -> bool:
        return qty < instrument.min_qty or qty * stop < instrument.min_notional

    def _place_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """The only path to order creation: refuse every unproven shape."""

        self._assert_payload_shape(payload)
        return self.rest.place_spot_order(payload)

    def _assert_payload_shape(self, payload: Mapping[str, Any]) -> None:
        order_filter = str(payload.get("orderFilter") or "Order")
        if order_filter not in self.SENDABLE_ORDER_FILTERS:
            raise ExecutionRejected(f"{self.PROTECTION_SHAPE_MISMATCH}:order_filter:{order_filter}")
        if order_filter != "tpslOrder":
            if any(
                key in payload and payload[key] not in (None, "")
                for key in ("triggerPrice", "tpslMode")
            ):
                raise ExecutionRejected(f"{self.PROTECTION_SHAPE_MISMATCH}:plain_order_trigger")
            if "takeProfit" in payload or "stopLoss" in payload:
                entry_keys = {key for key, value in payload.items() if value is not None}
                price = dec(payload.get("price"))
                if (
                    entry_keys != self.ATTACHED_ENTRY_PAYLOAD_KEYS
                    or payload.get("side") != "Buy"
                    or payload.get("orderType") != "Limit"
                    or payload.get("tpOrderType") != "Market"
                    or payload.get("slOrderType") != "Market"
                    or payload.get("timeInForce") not in {"GTC", "IOC"}
                    or not dec(payload.get("stopLoss")) < price < dec(payload.get("takeProfit"))
                ):
                    raise ExecutionRejected(
                        f"{self.PROTECTION_SHAPE_MISMATCH}:attached_entry_payload"
                    )
            return
        keys = {key for key, value in payload.items() if value is not None}
        if (
            keys != self.NATIVE_STOP_PAYLOAD_KEYS
            or payload.get("side") != "Sell"
            or payload.get("orderType") != "Market"
            or payload.get("marketUnit") != "baseCoin"
            or dec(payload.get("triggerPrice")) <= 0
            or dec(payload.get("qty")) <= 0
        ):
            raise ExecutionRejected(f"{self.PROTECTION_SHAPE_MISMATCH}:native_stop_payload")

    def _await_execution_event(self, reason: str) -> None:
        """Treat a reported-ahead exec as an awaited event, not as ledger failure."""

        self._transient_event_reasons.add(reason)
        self.reconciliation_complete = False
        self.reconciliation_reason = reason

    def _release_transient_reasons_if_resolved(self) -> None:
        if not self._transient_event_reasons:
            return
        if (
            self.private_connected
            and self.account.reconciled
            and not self.store.has_ambiguity()
            and not self._reconciliation_required_reasons
        ):
            self._transient_event_reasons.clear()
            self.reconciliation_complete = True
            self.reconciliation_reason = ""

    def set_private_connected(self, connected: bool) -> None:
        self.private_connected = connected
        if not connected:
            self.reconciliation_complete = False
            self.reconciliation_reason = "private_websocket_disconnected"

    def _validate_request(self, request: Mapping[str, Any]) -> tuple[Instrument, str]:
        def forbidden_keys(value: Any) -> set[str]:
            if isinstance(value, Mapping):
                found = {str(key) for key in value if str(key) in self.FORBIDDEN_FIELDS}
                for child in value.values():
                    found.update(forbidden_keys(child))
                return found
            if isinstance(value, (list, tuple)):
                found: set[str] = set()
                for child in value:
                    found.update(forbidden_keys(child))
                return found
            return set()

        forbidden = sorted(forbidden_keys(request))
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
        if any(value % instrument.tick_size for value in (entry, stop, target)):
            raise ExecutionRejected("entry_or_protection_price_tick_invalid")
        if order_type == "MARKET":
            # The strategy's own market tolerance (MT5 market_ok rule) bounds the
            # worst executable price; it must sit inside the protection geometry.
            max_entry = dec(request.get("max_entry_price"))
            if (
                max_entry <= 0
                or max_entry % instrument.tick_size
                or not (entry <= max_entry < target)
            ):
                raise ExecutionRejected("market_entry_tolerance_invalid")
        try:
            expires = int(request.get("expires_at_ms", 0))
        except (TypeError, ValueError) as exc:
            raise ExecutionRejected("execution_request_expiry_invalid") from exc
        if expires <= self.clock_ms():
            raise ExecutionRejected("execution_request_expired")
        trade_key = request.get("trade_key")
        if trade_key is not None and (not isinstance(trade_key, str) or len(trade_key) > 256):
            raise ExecutionRejected("trade_key_invalid")
        try:
            # A management block that is present must be a valid contract: a
            # malformed profile silently replaced by defaults would change how
            # the trade is cut without anyone having decided it.
            penalty.parse_management(request)
        except penalty.ManagementContractError as exc:
            raise ExecutionRejected(str(exc)) from exc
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
        money = dec(raw.get("money"))
        percent = dec(raw.get("percent"))
        max_percent = dec(raw.get("max_percent"))
        if money < 0 or percent < 0 or max_percent <= 0:
            raise ExecutionRejected("risk_budget_contract_invalid")
        return money, percent, max_percent, multiplier

    def _find_order(self, order_link_id: str) -> dict[str, Any] | None:
        for row in self.rest.open_orders():
            if str(row.get("orderLinkId", "")) == order_link_id:
                return row
        for row in self.rest.order_history(start_ms=self.clock_ms() - 7 * 86_400_000):
            if str(row.get("orderLinkId", "")) == order_link_id:
                return row
        return None

    def _recover_submission_or_raise(self, execution_id: str, order_link_id: str) -> None:
        """Resolve an uncertain create using its deterministic exchange identity."""

        lookup_error: Exception | None = None
        try:
            recovered = self._find_order(order_link_id)
        except Exception as exc:  # A failed lookup can never prove rejection.
            recovered = None
            lookup_error = exc
        if recovered is not None:
            self.on_order(recovered)
            trade = self.store.trade(execution_id)
            fill_observed = dec(recovered.get("cumExecQty")) > 0 or str(
                recovered.get("orderStatus", "")
            ) in {"Filled", "PartiallyFilled", "PartiallyFilledCanceled"}
            if (
                not fill_observed
                and trade is not None
                and str(trade["reconciliation_state"]) != "AMBIGUOUS"
            ):
                return
        self.store.update_trade(
            execution_id,
            status="AMBIGUOUS_SUBMISSION",
            reconciliation_state="AMBIGUOUS",
            ambiguity_reason="rest_timeout_order_presence_unknown",
        )
        self._reconciliation_required_reasons.add("rest_timeout_order_presence_unknown")
        self.reconciliation_complete = False
        self.reconciliation_reason = "ambiguous_submission_requires_execution_reconciliation"
        raise ExecutionAmbiguous("rest_submission_ambiguous_reconciliation_required") from lookup_error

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
        if self.store.open_protection_obligations():
            # A market fill's native stop is proven only after the fill.  Until
            # every earlier obligation is read back from Bybit, no new exposure.
            raise ExecutionRejected("native_protection_pending_blocks_new_exposure")

        entry = dec(request["entry"])
        stop = dec(request["stop_loss"])
        target = dec(request["take_profit"])
        risk = self._read_risk(request)
        market = order_type == "MARKET"
        # A MARKET intent under MARKETABLE_LIMIT_ATTACHED is executed as an IOC
        # Limit at the plan's worst tolerated price, protected by the exchange
        # at fill time.  The mode is operator configuration and never changes at
        # runtime: nothing here may quietly fall back to the degraded shape.
        marketable = market and self.market_protection_mode == self.MARKET_MODE_MARKETABLE_ATTACHED
        attached = not market or marketable
        sizing_entry = entry
        limit_entry = entry
        slippage_ticks = 0
        if marketable:
            sizing_entry, limit_entry = self._marketable_limit_entry(
                instrument, request, stop, target
            )
        elif market:
            # WP2 proved no combined native TP+SL exists for inventory bought at
            # market; only a native SELL tpslOrder stop.  The entry is admitted
            # only when that stop is placeable for the whole acquired quantity.
            sizing_entry, slippage_ticks = self._market_entry_price(instrument, request, stop, target)
        # The price Bybit checks the order's own notional against, and therefore
        # the price the split planner must use for every per-child minimum.
        order_price = (
            (limit_entry if marketable else entry)
            if attached
            else sizing_entry + instrument.tick_size * slippage_ticks
        )
        ceiling = placeable_ceiling(
            instrument,
            reference_price=order_price,
            market=market,
            max_child_notional=self.max_child_order_notional,
            max_children=self.max_child_orders,
            enabled=self.order_split_enabled,
        )
        sizing = self._size_entry(
            instrument,
            risk,
            entry=sizing_entry,
            stop=stop,
            market=market,
            aggregate_qty_cap=ceiling.aggregate_qty,
        )
        split = self._plan_entry_split(instrument, sizing.quantity, order_price, market=market)
        qty = sizing.quantity

        child_links = self._entry_child_links(execution_id, split.child_count, retry=False)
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
            entry_order_link=child_links[0],
            tp_order_link=tp_link,
            sl_order_link=sl_link,
            requested_qty=qty,
            protection_mode=self.PROTECTION_MODE_ATTACHED if attached else self.PROTECTION_MODE_DEGRADED,
            take_profit_mode=self.TAKE_PROFIT_NATIVE if attached else self.TAKE_PROFIT_STRATEGY,
            protection_state="PENDING" if attached else "PENDING_ENTRY_FILL",
            protection_deadline_ms=0 if attached else (self.clock_ms() + self.protection_deadline_ms),
            expected_cost_json=canonical_json(sizing.as_row()),
        )
        if not created:
            return self._response(trade, idempotent=True)
        self._persist_entry_split(execution_id, split, child_links)
        self._write_research(
            execution_id=execution_id,
            symbol=instrument.symbol,
            stage=STAGE_ENTRY_SIZED,
            payload=sizing.as_row(),
            authority=sizing_field_authority(sizing.as_row()),
        )

        def build(link: str, quantity: Decimal) -> tuple[dict[str, Any], dict[str, Any]]:
            return self._build_entry_order(
                instrument,
                link=link,
                qty=quantity,
                attached=attached,
                marketable=marketable,
                entry=entry,
                limit_entry=limit_entry,
                sizing_entry=sizing_entry,
                slippage_ticks=slippage_ticks,
                stop=stop,
                target=target,
            )

        try:
            qty = self._send_entry_children(execution_id, child_links, split.quantities, build)
        except _EntryRefused as refused:
            if refused.code not in self.INSUFFICIENT_BALANCE_CODES:
                self._reject_entry(execution_id)
                raise ExecutionRejected(f"bybit_order_rejected:{refused.code}") from refused.__cause__
            sizing, qty = self._retry_entry_after_insufficient_balance(
                execution_id,
                instrument,
                risk,
                sizing,
                entry=sizing_entry,
                stop=stop,
                order_price=order_price,
                market=market,
                build=build,
            )
        trade = self.store.trade(execution_id)
        assert trade is not None
        if marketable:
            LOGGER.info(
                "bybit_marketable_limit_entry_submitted execution_id=%s symbol=%s qty=%s"
                " live_ask=%s limit_price=%s time_in_force=IOC"
                " protection=native_attached_tp_and_sl take_profit=%s stop_loss=%s",
                execution_id,
                instrument.symbol,
                qty,
                sizing_entry,
                limit_entry,
                target,
                stop,
            )
        elif market:
            LOGGER.warning(
                "bybit_degraded_protection_engaged execution_id=%s symbol=%s qty=%s"
                " stop_loss=native_tpsl_order_after_fill trigger_price=%s"
                " take_profit=strategy_managed target=%s deadline_ms=%d",
                execution_id,
                instrument.symbol,
                qty,
                stop,
                target,
                self.protection_deadline_ms,
            )
        response = self._response(trade, idempotent=False)
        self.store.set_request_result(str(request["request_id"]), "REST_ACK", response)
        return response

    def _size_entry(
        self,
        instrument: Instrument,
        risk: tuple[Decimal, Decimal, Decimal, Decimal],
        *,
        entry: Decimal,
        stop: Decimal,
        market: bool,
        aggregate_qty_cap: Decimal | None = None,
    ) -> BuySizing:
        """Size one BUY against the current wallet and the one cost model."""

        risk_money, risk_pct, max_risk_pct, risk_multiplier = risk
        try:
            return self.account.size_buy(
                instrument,
                entry=entry,
                stop=stop,
                risk_money=risk_money,
                risk_pct=risk_pct,
                max_risk_pct=max_risk_pct,
                risk_multiplier=risk_multiplier,
                rates=self.fee_book.rates(instrument.symbol),
                slippage_rate=self.slippage_rate,
                exit_slippage_multiplier=self.exit_slippage_multiplier,
                max_total_cost_r=self.max_total_cost_r,
                balance_fallback_enabled=self.balance_fallback_enabled,
                balance_fallback_pct=self.balance_fallback_pct,
                market=market,
                aggregate_qty_cap=aggregate_qty_cap,
            )
        except SpotAccountError as exc:
            raise ExecutionRejected(str(exc)) from exc

    def _plan_entry_split(
        self, instrument: Instrument, quantity: Decimal, order_price: Decimal, *, market: bool
    ) -> SplitPlan:
        """How the approved quantity is expressed as orders Bybit will accept."""

        try:
            return plan_child_quantities(
                quantity,
                instrument=instrument,
                reference_price=order_price,
                market=market,
                max_child_notional=self.max_child_order_notional,
                max_children=self.max_child_orders,
                enabled=self.order_split_enabled,
            )
        except OrderSplitError as exc:
            raise ExecutionRejected(str(exc)) from exc

    @staticmethod
    def _entry_child_links(execution_id: str, count: int, *, retry: bool) -> list[str]:
        """Deterministic links for one entry, whether it is one order or many.

        A single order keeps the historical ``e`` / ``e1`` roles exactly, so an
        unsplit entry is byte-identical to what this adapter has always sent.
        Split children get their own indexed roles, and the resend after an
        insufficient-balance refusal gets a disjoint family, so no link is ever
        reused for a different quantity.
        """

        if count <= 1:
            return [_order_link("e1" if retry else "e", execution_id)]
        prefix = "d" if retry else "c"
        return [_order_link(f"{prefix}{index}", execution_id) for index in range(count)]

    def _persist_entry_split(self, execution_id: str, split: SplitPlan, links: list[str]) -> None:
        self.store.update_trade(
            execution_id,
            entry_split_state=SPLIT_STATE_SPLIT if split.split else SPLIT_STATE_SINGLE,
            entry_child_count=split.child_count,
            entry_child_links_json=json.dumps(links, separators=(",", ":")),
            entry_split_json=canonical_json(split.as_row()),
        )
        if split.split:
            LOGGER.info(
                "[order_split] execution_id=%s children=%d quantities=%s total=%s"
                " per_order_cap=%s cap_source=%s max_children=%d action=planned",
                execution_id,
                split.child_count,
                ",".join(str(value) for value in split.quantities),
                split.total,
                split.per_order_cap,
                split.cap_source,
                split.max_children,
            )

    def _send_entry_children(
        self,
        execution_id: str,
        links: list[str],
        quantities: tuple[Decimal, ...],
        build: Callable[[str, Decimal], tuple[dict[str, Any], dict[str, Any]]],
    ) -> Decimal:
        """Create every child of one entry, and report what actually reached Bybit.

        The first child is the only one whose refusal leaves no exposure, so it
        is the only one that may propagate ``_EntryRefused`` for the caller to
        re-size and resend.  A later refusal is final for this execution: the
        children already accepted are real, each carries its own protection, and
        the trade continues at the smaller quantity rather than pretending the
        refused child exists or abandoning the ones that do.
        """

        placed = Decimal("0")
        for index, (link, quantity) in enumerate(zip(links, quantities)):
            payload, order_record = build(link, quantity)
            try:
                self._send_entry(execution_id, payload, order_record, primary=index == 0)
            except _EntryRefused as refused:
                if index == 0:
                    raise
                LOGGER.warning(
                    "[order_split] execution_id=%s children_planned=%d children_placed=%d"
                    " planned_qty=%s placed_qty=%s refused_code=%s action=partial_after_child_refusal",
                    execution_id,
                    len(quantities),
                    index,
                    sum(quantities, Decimal("0")),
                    placed,
                    refused.code,
                )
                self.store.update_trade(
                    execution_id,
                    entry_split_state=SPLIT_STATE_PARTIAL,
                    entry_child_count=index,
                    entry_child_links_json=json.dumps(links[:index], separators=(",", ":")),
                    requested_qty=placed,
                )
                return placed
            placed += quantity
        return placed

    def _build_entry_order(
        self,
        instrument: Instrument,
        *,
        link: str,
        qty: Decimal,
        attached: bool,
        marketable: bool,
        entry: Decimal,
        limit_entry: Decimal,
        sizing_entry: Decimal,
        slippage_ticks: int,
        stop: Decimal,
        target: Decimal,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """The exchange payload and its local pre-send record for one entry."""

        if not attached:
            worst_price = sizing_entry + instrument.tick_size * slippage_ticks
            order_record = {
                "orderLinkId": link,
                "side": "Buy",
                "orderType": "Market",
                "orderStatus": "Created",
                "qty": str(qty),
                "cumExecQty": "0",
                # Local quote reservation at the exchange-enforced worst price.
                "price": str(worst_price),
            }
            payload = {
                "category": "spot",
                "symbol": instrument.symbol,
                "isLeverage": 0,
                "side": "Buy",
                "orderType": "Market",
                "qty": str(qty),
                "marketUnit": "baseCoin",
                "timeInForce": "IOC",
                "orderLinkId": link,
                "orderFilter": "Order",
                # Exchange-side cap: highest fill = ask1 + N ticks <= max_entry.
                "slippageToleranceType": "TickSize",
                "slippageTolerance": str(slippage_ticks),
            }
            return payload, order_record
        # A resting LIMIT waits at its own price; a MARKET intent crosses to the
        # worst price the plan tolerates and IOC cancels the remainder, so
        # nothing of it ever rests above the market.
        entry_price = limit_entry if marketable else entry
        order_record = {
            "orderLinkId": link,
            "side": "Buy",
            "orderStatus": "Created",
            "qty": str(qty),
            "cumExecQty": "0",
            "price": str(entry_price),
            "takeProfit": str(target),
            "stopLoss": str(stop),
        }
        payload = {
            "category": "spot",
            "symbol": instrument.symbol,
            "isLeverage": 0,
            "side": "Buy",
            "orderType": "Limit",
            "qty": str(qty),
            "price": str(entry_price),
            "timeInForce": "IOC" if marketable else "GTC",
            "orderLinkId": link,
            "orderFilter": "Order",
            "takeProfit": str(target),
            "stopLoss": str(stop),
            "tpOrderType": "Market",
            "slOrderType": "Market",
        }
        return payload, order_record

    def _send_entry(
        self,
        execution_id: str,
        payload: dict[str, Any],
        order_record: dict[str, Any],
        *,
        primary: bool = True,
    ) -> None:
        """Create one entry order and resolve every outcome but a refusal.

        A definitive refusal marks the local pre-send record ``Rejected`` -- a
        ``Created`` row would otherwise reserve quote and hold the trade open
        for an order that never existed -- and raises ``_EntryRefused`` for the
        caller to decide.  A retryable code, a duplicate identity, a timeout or
        an acknowledgement without an exchange id is resolved through the
        deterministic orderLinkId; absence is never assumed.
        """

        link = str(payload["orderLinkId"])
        self._assert_payload_shape(payload)
        self.store.upsert_order(execution_id, "entry", order_record)
        try:
            response = self._place_order(payload)
        except BybitAPIError as exc:
            if not exc.retryable and exc.code not in self.DUPLICATE_REQUEST_CODES:
                order_record["orderStatus"] = "Rejected"
                self.store.upsert_order(execution_id, "entry", order_record)
                raise _EntryRefused(exc.code) from exc
            self._recover_submission_or_raise(execution_id, link)
            return
        except (BybitDeadlineExceeded, OSError):
            # REST acceptance is not fill authority, but a timeout also is not a
            # rejection. Reconcile the deterministic orderLinkId before allowing
            # any caller retry to create another economic request.
            self._recover_submission_or_raise(execution_id, link)
            return
        result = response.get("result", {})
        order_id = str(result.get("orderId", "")) if isinstance(result, Mapping) else ""
        if not order_id:
            # retCode 0 is acceptance: a body missing the exchange id is not a
            # refusal, so it is resolved by the deterministic link like a timeout.
            self._recover_submission_or_raise(execution_id, link)
            return
        order_record["orderId"] = order_id
        order_record["orderStatus"] = "REST_ACK"
        self.store.upsert_order(execution_id, "entry", order_record)
        # The trade binds to its first child only: later children of a split are
        # addressed by their own rows, and overwriting the bound id would make
        # the trade point at an order that is not the one it is keyed on.
        if primary:
            self.store.update_trade(execution_id, status="REST_ACK", entry_order_id=order_id)
        else:
            self.store.update_trade(execution_id, status="REST_ACK")

    def _reject_entry(self, execution_id: str) -> None:
        self.store.update_trade(
            execution_id,
            status="REJECTED",
            protection_state="NOT_REQUIRED",
            protection_deadline_ms=0,
            reconciliation_state="RECONCILED",
            ambiguity_reason="",
        )

    def _log_balance_retry(
        self,
        instrument: Instrument,
        execution_id: str,
        old_qty: Decimal,
        new_qty: Decimal | None,
        available: Decimal | None,
        action: str,
    ) -> None:
        LOGGER.warning(
            "[entry_insufficient_balance_retry] symbol=%s execution_id=%s old_qty=%s new_qty=%s"
            " refreshed_available_quote=%s action=%s",
            instrument.symbol,
            execution_id,
            old_qty,
            "none" if new_qty is None else new_qty,
            "unknown" if available is None else available,
            action,
        )

    def _retry_entry_after_insufficient_balance(
        self,
        execution_id: str,
        instrument: Instrument,
        risk: tuple[Decimal, Decimal, Decimal, Decimal],
        refused: BuySizing,
        *,
        entry: Decimal,
        stop: Decimal,
        order_price: Decimal,
        market: bool,
        build: Callable[[str, Decimal], tuple[dict[str, Any], dict[str, Any]]],
    ) -> tuple[BuySizing, Decimal]:
        """Re-read the wallet, re-size, and resend a smaller entry exactly once.

        Bybit refused the create with 170131, so the order does not exist and a
        resend cannot duplicate it.  The local wallet was stale; it is re-read
        from REST, the plan is re-sized under the same rules (the logged balance
        fallback included, so risk can only fall), and it is resent under a new
        deterministic link -- only when the fresh size is at least one step
        smaller, since an equal size would be refused for the same reason.  A
        failed re-read, a re-size refusal, a size that is not smaller or a
        second 170131 ends the execution rejected; nothing retries twice.
        """

        old_qty = refused.quantity
        final_reason = self.INSUFFICIENT_BALANCE_FINAL_REASON
        try:
            self.account.update_wallet(self.rest.wallet_balance())
        except Exception as exc:  # a failed re-read can never authorize a resend
            self._log_balance_retry(
                instrument, execution_id, old_qty, None, None,
                f"rejected_wallet_refresh_failed:{type(exc).__name__}",
            )
            self._reject_entry(execution_id)
            raise ExecutionRejected(final_reason) from exc
        available = self.account.available_quote_balance()
        try:
            ceiling = placeable_ceiling(
                instrument,
                reference_price=order_price,
                market=market,
                max_child_notional=self.max_child_order_notional,
                max_children=self.max_child_orders,
                enabled=self.order_split_enabled,
            )
            resized = self._size_entry(
                instrument,
                risk,
                entry=entry,
                stop=stop,
                market=market,
                aggregate_qty_cap=ceiling.aggregate_qty,
            )
        except ExecutionRejected as exc:
            self._log_balance_retry(
                instrument, execution_id, old_qty, None, available, f"rejected_resize_refused:{exc}"
            )
            self._reject_entry(execution_id)
            raise ExecutionRejected(final_reason) from exc
        if resized.quantity > old_qty - instrument.qty_step / 2:
            self._log_balance_retry(
                instrument, execution_id, old_qty, resized.quantity, available,
                "rejected_resize_not_smaller",
            )
            self._reject_entry(execution_id)
            raise ExecutionRejected(final_reason)
        split = self._plan_entry_split(instrument, resized.quantity, order_price, market=market)
        retry_links = self._entry_child_links(execution_id, split.child_count, retry=True)
        self.store.update_trade(
            execution_id,
            entry_order_link=retry_links[0],
            requested_qty=resized.quantity,
            expected_cost_json=canonical_json(resized.as_row()),
        )
        self._persist_entry_split(execution_id, split, retry_links)
        self._write_research(
            execution_id=execution_id,
            symbol=instrument.symbol,
            stage=STAGE_ENTRY_RESIZED,
            payload=resized.as_row(),
            authority=sizing_field_authority(resized.as_row()),
        )
        self._log_balance_retry(
            instrument, execution_id, old_qty, resized.quantity, available, "resubmitted_once"
        )
        try:
            placed = self._send_entry_children(execution_id, retry_links, split.quantities, build)
        except _EntryRefused as again:
            self._reject_entry(execution_id)
            if again.code in self.INSUFFICIENT_BALANCE_CODES:
                self._log_balance_retry(
                    instrument, execution_id, old_qty, resized.quantity, available,
                    "rejected_second_insufficient_balance",
                )
                raise ExecutionRejected(final_reason) from again.__cause__
            raise ExecutionRejected(f"bybit_order_rejected:{again.code}") from again.__cause__
        return resized, placed

    def _live_quote(self, symbol: str) -> tuple[Decimal, Decimal] | None:
        if self.price_provider is None:
            return None
        try:
            quote = self.price_provider(symbol)
        except Exception:  # A feed fault can never authorize a price.
            return None
        if quote is None:
            return None
        bid, ask = quote
        if bid <= 0 or ask < bid:
            return None
        return bid, ask

    def _admissible_market_ask(
        self,
        instrument: Instrument,
        request: Mapping[str, Any],
        stop: Decimal,
        target: Decimal,
    ) -> tuple[Decimal, Decimal]:
        """The live ask and the plan's worst tolerated price, or a refusal."""

        quote = self._live_quote(instrument.symbol)
        if quote is None:
            raise ExecutionRejected("market_entry_live_price_unavailable")
        _, ask = quote
        if ask <= stop or ask >= target:
            raise ExecutionRejected("market_entry_price_outside_protection_geometry")
        max_entry = dec(request.get("max_entry_price"))
        if ask > max_entry:
            raise ExecutionRejected("market_entry_adverse_drift_exceeds_strategy_tolerance")
        return ask, max_entry

    def _marketable_limit_entry(
        self,
        instrument: Instrument,
        request: Mapping[str, Any],
        stop: Decimal,
        target: Decimal,
    ) -> tuple[Decimal, Decimal]:
        """Size at the live ask; cross the book to the worst tolerated price.

        WP2-Limit (live demo, 2026-09-12) proved a Spot Limit BUY carrying
        ``takeProfit`` + ``stopLoss`` with ``tpOrderType``/``slOrderType=Market``
        is accepted under IOC and creates its protection atomically with the
        fill, so there is no window in which the inventory is held unprotected.
        Priced at ``max_entry_price`` it fills at that price or better and IOC
        cancels whatever the book cannot fill.

        Sizing still uses the live ask, exactly as the degraded market entry
        does, so the risk semantics of a market entry do not move with the mode.
        """

        ask, max_entry = self._admissible_market_ask(instrument, request, stop, target)
        # 170332, measured on the probe itself: the attached take profit must sit
        # above the ORDER price, not merely above the market.  _validate_request
        # already pins stop < entry <= max_entry_price < target and tick
        # alignment, so this is a guard against a future contract change, not a
        # condition the current request schema can reach.
        if not stop < max_entry < target:
            raise ExecutionRejected("market_entry_price_outside_protection_geometry")
        return ask, max_entry

    def _market_entry_price(
        self,
        instrument: Instrument,
        request: Mapping[str, Any],
        stop: Decimal,
        target: Decimal,
    ) -> tuple[Decimal, int]:
        """Admit a degraded MARKET BUY only at a live price the strategy tolerates."""

        if self.market_protection_mode != self.MARKET_MODE_DEGRADED_SL_ONLY:
            raise ExecutionRejected("market_entry_disabled_by_protection_mode")
        ask, max_entry = self._admissible_market_ask(instrument, request, stop, target)
        ticks = int(((max_entry - ask) / instrument.tick_size).to_integral_value(rounding=ROUND_DOWN))
        if ticks < 1:
            # Bybit's slippage bound is at least one tick; without one tick of
            # room the worst fill could exceed the strategy tolerance.
            raise ExecutionRejected("market_entry_adverse_drift_exceeds_strategy_tolerance")
        # Size at the live ask exactly as MT5 sizes a market entry at entry_px.
        return ask, min(ticks, self.MAX_SLIPPAGE_TOLERANCE_TICKS)

    def _response(self, trade: Mapping[str, Any], *, idempotent: bool) -> dict[str, Any]:
        protection_mode = str(trade.get("protection_mode", ""))
        response = {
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
            "protection_mode": protection_mode,
            "take_profit_mode": str(trade.get("take_profit_mode", "")),
            "protection_state": str(trade["protection_state"]),
            "reconciliation_state": str(trade["reconciliation_state"]),
        }
        if protection_mode == self.PROTECTION_MODE_DEGRADED:
            response["protection_notice"] = (
                "degraded_native_stop_loss_only_take_profit_strategy_managed"
            )
        return response

    def _role_for_order(self, trade: Mapping[str, Any], raw: Mapping[str, Any]) -> str:
        link = str(raw.get("orderLinkId", ""))
        order_id = str(raw.get("orderId", ""))
        existing_role = self.store.order_role(link, order_id)
        if existing_role:
            return existing_role
        if link == trade["tp_order_link"]:
            return "tp"
        if link == trade["sl_order_link"]:
            return "sl"
        kind = str(raw.get("stopOrderType", "")).lower()
        if "takeprofit" in kind or str(raw.get("ocoTriggerBy", "")) == "OcoTriggerByTp":
            return "tp"
        if "stoploss" in kind or str(raw.get("ocoTriggerBy", "")) == "OcoTriggerBySl":
            return "sl"
        order_filter = str(raw.get("orderFilter", "")).lower()
        if (
            "oco" in kind
            # The attached row reports its type here and nowhere else: it carries
            # no orderFilter at all, so the filter test below cannot see it.
            or kind == self.ATTACHED_PROTECTION_STOP_ORDER_TYPE.lower()
            or order_filter in {"ocoorder", "bidirectionaltpslorder", "tpslorder"}
            or str(raw.get("parentOrderLinkId", "")) == trade["entry_order_link"]
        ):
            return "protective"
        if link == trade["entry_order_link"]:
            return "entry"
        return "exit" if str(raw.get("side", "")) == "Sell" else "entry"

    def _is_attached_protection_row(self, raw: Mapping[str, Any]) -> bool:
        return (
            str(raw.get("stopOrderType", "")) == self.ATTACHED_PROTECTION_STOP_ORDER_TYPE
            and str(raw.get("side", "")) == "Sell"
            and dec(raw.get("takeProfit")) > 0
            and dec(raw.get("stopLoss")) > 0
        )

    def _attached_protection_allowance(self, trade: Mapping[str, Any]) -> int:
        """How many active protective rows one trade may legitimately own.

        Bybit creates one attached TP/SL row per filled entry order.  A split
        entry is ``entry_child_count`` orders carrying the same approved pair,
        so it owns that many rows, each protecting its own child's fill.  Every
        other shape owns at most one; anything beyond the allowance is
        unexplained and is never absorbed.
        """

        if str(trade.get("protection_mode", "")) != self.PROTECTION_MODE_ATTACHED:
            return 1
        try:
            children = int(trade.get("entry_child_count") or 1)
        except (TypeError, ValueError):
            children = 1
        return max(1, children)

    def _adopt_attached_protection(self, raw: Mapping[str, Any]) -> dict[str, Any] | None:
        """Bind Bybit's exchange-created attached TP/SL row to the trade that made it.

        The row names no parent (see ATTACHED_PROTECTION_STOP_ORDER_TYPE), so the
        only thing in it that can identify an owner is the approved pair it was
        built from: ``takeProfit`` and ``stopLoss`` exactly as the entry submitted
        them.  One open attached-mode trade, on this symbol, requesting that pair,
        not already holding every row its entry orders can create (see
        ``_attached_protection_allowance``), is the owner.  Adoption is one-shot:
        the row is stored under its exchange order id, so every later event binds
        by identity.  Two candidates are never separated by guessing -- both are
        blocked, because which inventory is protected is then genuinely unknown.
        """

        if not self._is_attached_protection_row(raw):
            return None
        order_id = str(raw.get("orderId", ""))
        symbol = str(raw.get("symbol", ""))
        take_profit, stop_loss = dec(raw.get("takeProfit")), dec(raw.get("stopLoss"))
        candidates: list[dict[str, Any]] = []
        for trade in self.store.protectable_trades(symbol):
            if str(trade.get("protection_mode", "")) != self.PROTECTION_MODE_ATTACHED:
                continue
            request = self._trade_request(trade)
            if (
                dec(request.get("take_profit")) != take_profit
                or dec(request.get("stop_loss")) != stop_loss
            ):
                continue
            held = [
                row
                for row in self.store.order_rows(str(trade["execution_id"]))
                if row["role"] == "protective" and str(row["order_id"]) != order_id
            ]
            if len(held) >= self._attached_protection_allowance(trade):
                continue
            candidates.append(dict(trade))
        if not candidates:
            return None
        if len(candidates) > 1:
            reason = "attached_protection_adoption_ambiguous"
            for trade in candidates:
                self.store.block_trade(str(trade["execution_id"]), reason)
            self.reconciliation_complete = False
            self.reconciliation_reason = reason
            LOGGER.warning(
                "bybit_attached_protection_adoption_ambiguous symbol=%s order_id=%s candidates=%s",
                symbol,
                order_id,
                ",".join(sorted(str(trade["execution_id"]) for trade in candidates)),
            )
            return None
        trade = candidates[0]
        LOGGER.info(
            "bybit_attached_protection_adopted execution_id=%s symbol=%s order_id=%s qty=%s",
            trade["execution_id"],
            symbol,
            order_id,
            str(raw.get("qty", "")),
        )
        return trade

    def on_order(self, raw: Mapping[str, Any]) -> bool:
        order_link = str(raw.get("orderLinkId", ""))
        order_id = str(raw.get("orderId", ""))
        parent = str(raw.get("parentOrderLinkId", ""))
        if str(raw.get("category", "spot")) != "spot":
            return False
        if str(raw.get("isLeverage", "0")).lower() not in {"", "0", "false"}:
            if order_link.startswith("p3") or parent.startswith("p3"):
                self.reconciliation_complete = False
                self.reconciliation_reason = "strategy_order_reported_as_leveraged"
            return False
        trade = self.store.trade_for_order(order_link, order_id)
        if trade is None and parent:
            trade = self.store.trade_for_order(parent)
        if trade is None:
            trade = self._adopt_attached_protection(raw)
        if trade is None:
            if self._is_strategy_identity(order_link, parent):
                identity = order_link or order_id
                if not self._orphan_acknowledged(identity):
                    self.store.set_service_state("orphan_order", identity)
                    self._reconciliation_required_reasons.add("identity_bound_orphan_order")
                    self.reconciliation_complete = False
                    self.reconciliation_reason = "identity_bound_orphan_order"
                    return False
                # Disowned by the operator.  It is still not adopted: it falls
                # through to the foreign path so a live SELL under this identity
                # can block by encroaching on inventory the strategy owns.
            # Not ours.  Foreign activity is recorded, never adopted, and blocks
            # only when it could consume the inventory the strategy owns.
            self._note_foreign_order(raw)
            if self._foreign_encroachment():
                self._reconciliation_required_reasons.add("foreign_inventory_encroachment")
                self.reconciliation_complete = False
                self.reconciliation_reason = "foreign_inventory_encroachment"
            return False
        role = self._role_for_order(trade, raw)
        mutable = dict(raw)
        if not order_link or (role != "entry" and order_link == str(trade["entry_order_link"])):
            # Exchange-created attached children may omit a client ID. Bind the
            # immutable exchange order ID under the deterministic expected role.
            if role == "tp":
                mutable["orderLinkId"] = str(trade["tp_order_link"])
            elif role == "sl":
                mutable["orderLinkId"] = str(trade["sl_order_link"])
            else:
                mutable["orderLinkId"] = _order_link(
                    "o", f"{trade['execution_id']}|{order_id}"
                )
        if role == "sl" and self._is_degraded(trade):
            # A later event may omit fields an earlier exchange report carried
            # (stopOrderType, triggerPrice).  Keep them, newest values winning,
            # so verification never depends on which event arrived last.
            previous = self._stored_order_raw(
                str(trade["execution_id"]), str(mutable.get("orderLinkId", "")), order_id
            )
            if previous:
                mutable = {**previous, **mutable}
        self.store.upsert_order(str(trade["execution_id"]), role, mutable)
        fields: dict[str, Any] = {}
        if role == "entry":
            terminal_trade = (
                dec(trade["managed_open_qty"]) <= 0
                and str(trade["status"]) in {"CLOSED", "OVERSELL_AMBIGUOUS"}
            )
            if not terminal_trade:
                fields["status"] = str(raw.get("orderStatus", trade["status"]))
            if order_id:
                fields["entry_order_id"] = order_id
        elif role == "tp" and order_id:
            fields["tp_order_id"] = order_id
        elif role == "sl" and order_id:
            fields["sl_order_id"] = order_id
        if fields:
            self.store.update_trade(str(trade["execution_id"]), **fields)
        if (
            role == "entry"
            and str(trade.get("protection_mode", "")) == self.PROTECTION_MODE_ATTACHED
            and str(raw.get("orderStatus", "")) in ACTIVE_ORDER_STATES
        ):
            # Only a LIMIT entry carries attached TP/SL.  A MARKET entry is
            # protected after its fill by the degraded native stop instead.
            attached = self._attached_protection_state(trade, raw)
            if attached != "ok":
                reason = (
                    "active_entry_missing_native_protection"
                    if attached == "missing"
                    else f"{self.PROTECTION_SHAPE_MISMATCH}:attached_tpsl"
                )
                self.store.block_trade(str(trade["execution_id"]), reason)
                self.reconciliation_complete = False
                self.reconciliation_reason = reason
                return False
        self._private_stream_protection_check(str(trade["execution_id"]))
        if (
            role in {"tp", "sl"}
            and str(raw.get("orderStatus", "")) == "Filled"
            and self._managed_inventory_closed(str(trade["execution_id"]))
        ):
            self._cancel_sibling(str(trade["execution_id"]), role)
        if (
            role != "exit"
            and str(raw.get("orderStatus", "")) not in ACTIVE_ORDER_STATES
            and str(trade.get("exit_state") or "").endswith(":" + self.EXIT_CANCEL_PENDING)
        ):
            # The protection a strategy exit is releasing just went terminal:
            # the sell is due now, not at the next poll.
            self._request_wake()
        return True

    def _attached_protection_state(self, trade: Mapping[str, Any], raw: Mapping[str, Any]) -> str:
        """Exchange-reported attached TP/SL: ``ok``, ``missing`` or ``mismatch``."""

        take_profit, stop_loss = dec(raw.get("takeProfit")), dec(raw.get("stopLoss"))
        if take_profit <= 0 or stop_loss <= 0:
            return "missing"
        request = self._trade_request(trade)
        if take_profit != dec(request.get("take_profit")) or stop_loss != dec(request.get("stop_loss")):
            return "mismatch"
        for key in ("tpOrderType", "slOrderType"):
            reported = str(raw.get(key) or "")
            if reported and reported != "Market":
                return "mismatch"
        return "ok"

    # ------------------------------------------------------------------
    # Foreign activity.  Orders and fills without a strategy identity are
    # recorded and never adopted.  They block only by encroachment: when the
    # base they lock (or have already sold) leaves the wallet short of the
    # inventory the strategy owns.  Wallet shortfall itself stays with
    # BybitSpotAccount.update_wallet, the single wallet authority.
    # ------------------------------------------------------------------

    def _note_foreign_order(self, raw: Mapping[str, Any]) -> None:
        key = str(raw.get("orderId") or raw.get("orderLinkId") or "")
        if not key:
            return
        self.foreign_activity_observed += 1
        symbol = str(raw.get("symbol", ""))
        remaining = max(Decimal("0"), dec(raw.get("qty")) - dec(raw.get("cumExecQty")))
        if (
            str(raw.get("side", "")) == "Sell"
            and str(raw.get("orderStatus", "")) in ACTIVE_ORDER_STATES
            and remaining > 0
        ):
            self._foreign_active_sells[key] = (symbol, remaining)
        else:
            self._foreign_active_sells.pop(key, None)

    def _foreign_encroachment(self) -> list[str]:
        """Bases whose wallet, less foreign-locked SELL quantity, is short of managed."""

        locked: dict[str, Decimal] = {}
        for symbol, remaining in self._foreign_active_sells.values():
            instrument = self.instruments.get(symbol)
            if instrument is None:
                continue
            base = instrument.base_coin.upper()
            locked[base] = locked.get(base, Decimal("0")) + remaining
        if not locked:
            return []
        managed: dict[str, Decimal] = {}
        for row in self.store.managed_inventory_rows():
            base = str(row["base_coin"]).upper()
            managed[base] = managed.get(base, Decimal("0")) + dec(row["managed_open_qty"])
        encroached = []
        for base, quantity in sorted(locked.items()):
            owned = managed.get(base, Decimal("0"))
            if owned <= 0:
                continue
            balance = self.account.balances.get(base)
            wallet_qty = balance.wallet if balance is not None else Decimal("0")
            if wallet_qty - quantity < owned:
                encroached.append(base)
        return encroached

    def on_execution(self, raw: Mapping[str, Any]) -> bool:
        if str(raw.get("category", "spot")) != "spot":
            return False
        if str(raw.get("isLeverage", "0")).lower() not in {"", "0", "false"}:
            if str(raw.get("orderLinkId", "")).startswith("p3"):
                self.reconciliation_complete = False
                self.reconciliation_reason = "strategy_execution_reported_as_leveraged"
            return False
        try:
            recorded, role = self.store.record_execution(raw)
        except (TypeError, ValueError):
            self.reconciliation_complete = False
            self.reconciliation_reason = "invalid_execution_event"
            return False
        if not recorded:
            if role == "orphan_execution":
                exec_id = str(raw.get("execId", ""))
                identity = "execution:" + (exec_id or "missing_id")
                if self._is_strategy_identity(str(raw.get("orderLinkId", ""))) and not (
                    self._orphan_acknowledged(identity)
                ):
                    self.store.set_service_state("orphan_execution", exec_id)
                    self._reconciliation_required_reasons.add("unbound_strategy_execution")
                    self.reconciliation_complete = False
                    self.reconciliation_reason = "unbound_strategy_execution"
                else:
                    # A foreign fill.  Its effect on owned inventory is judged by
                    # the wallet authority on the wallet event, never guessed.
                    self.foreign_activity_observed += 1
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
            self._private_stream_protection_check(str(trade["execution_id"]))
            if role in {"tp", "sl"} and self._managed_inventory_closed(str(trade["execution_id"])):
                self._cancel_sibling(str(trade["execution_id"]), role)
            if role != "entry":
                self._record_realized_cost_if_closed(str(trade["execution_id"]))
        return True

    def _write_research(
        self,
        *,
        execution_id: str,
        symbol: str,
        stage: str,
        payload: Mapping[str, Any],
        authority: Mapping[str, str],
    ) -> bool:
        """Append one §8 research record, classified field by field.

        Research is written after the decision it describes and is never on an
        authority path, so a failure here must not abort that decision -- and
        must not pass silently either.  It is logged at error level with the
        reason and reported to the caller.
        """

        try:
            classified = classify_payload(payload, authority)
            self.store.record_research(
                record_id=f"{execution_id}:{stage}",
                execution_id=execution_id,
                symbol=symbol,
                stage=stage,
                schema_version=RESEARCH_RECORD_SCHEMA_VERSION,
                payload=payload,
                field_authority=classified,
            )
        except Exception as exc:  # noqa: BLE001 - research can never block execution
            LOGGER.error(
                "[research_record_failed] schema=%s execution_id=%s symbol=%s stage=%s reason=%s:%s",
                RESEARCH_RECORD_SCHEMA_VERSION,
                execution_id,
                symbol,
                stage,
                type(exc).__name__,
                exc,
            )
            return False
        return True

    def _record_realized_cost_if_closed(self, execution_id: str) -> None:
        """Measure a closed trade's real round-trip cost once (§4, §8).

        Written to ``realized_cost_json`` / ``cost_error_json`` and a
        ``trade_closed`` research record.  Nothing reads either back for a
        trading decision; the measurement exists so the cost model can be
        retuned by a person, never by itself.
        """

        try:
            trade = self.store.trade(execution_id)
            if trade is None:
                return
            # A Spot exit that leaves less than one quantity step keeps the
            # status EXIT_PARTIAL for ever: the venue will not sell the dust.
            # Once that dust is settled and retired from the open set the trade
            # is over, so it is measured exactly like a CLOSED one.
            retired_dust = (
                str(trade.get("protection_state") or "") == "DUST_BELOW_QTY_STEP"
                and not self.store.trade_is_open(execution_id)
            )
            if str(trade["status"]) != "CLOSED" and not retired_dust:
                return
            if str(trade.get("realized_cost_json") or "{}") not in {"", "{}"}:
                # Measured once; a replayed fill event changes nothing.  The
                # closed-trade record is idempotent on its own terms.
                self._publish_trade_outcome(execution_id)
                return
            try:
                expected_row = json.loads(str(trade.get("expected_cost_json") or "{}"))
            except json.JSONDecodeError:
                expected_row = {}
            if not isinstance(expected_row, dict):
                expected_row = {}
            request = self._trade_request(trade)
            fills = self.store.trade_fills(execution_id)
            entry_fills = [fill for fill in fills if fill["side"] == "Buy"]
            exit_fills = [fill for fill in fills if fill["side"] == "Sell"]
            exit_roles = sorted({fill["role"] or "unknown" for fill in exit_fills})
            stop = dec(request.get("stop_loss"))
            target = dec(request.get("take_profit"))
            sizing_entry = dec(expected_row.get("expected_entry_price"))
            if sizing_entry > 0:
                entry_reference, entry_source = sizing_entry, "sizing_entry_price"
            else:
                # A ledger row written before the sizing price was persisted.
                entry_reference, entry_source = dec(request.get("entry")), "plan_entry_price_legacy_row"
            exit_reference: Decimal | None
            if exit_roles == ["tp"]:
                exit_reference, exit_source = target, "take_profit_limit_price"
            elif exit_roles == ["sl"]:
                exit_reference, exit_source = stop, "stop_trigger_price"
            else:
                exit_reference = None
                # A strategy market sell (stop breach, teardown) is priced by a
                # decision made at exit time; that price is logged, not persisted,
                # so its slippage is left unmeasured rather than measured against
                # a reference it was never aiming at.
                exit_source = (
                    "unmeasured_strategy_exit_decision_price_not_persisted"
                    if exit_roles == ["exit"]
                    else "unmeasured_mixed_or_unattributed_exit"
                )
            instrument = self.instruments.get(str(trade["symbol"]))
            realized = realized_trade_cost(
                symbol=str(trade["symbol"]),
                base_coin=str(trade["base_coin"]),
                quote_coin=str(trade["quote_coin"]),
                entry_fills=entry_fills,
                exit_fills=exit_fills,
                planned_entry=entry_reference,
                planned_stop=stop,
                planned_exit=exit_reference,
                measure_exit_slippage=exit_reference is not None,
                # Without the instrument no residue is excused: fail toward
                # reporting the close as incomplete, never toward hiding it.
                residue_tolerance=instrument.qty_step if instrument is not None else Decimal("0"),
            )
            error = cost_error_from_expected_row(expected_row, realized)
            realized_row = realized.as_row()
            realized_row.update(
                {
                    "entry_reference_price": str(entry_reference),
                    "entry_reference_source": entry_source,
                    "exit_role": ",".join(exit_roles),
                    "exit_reference_price": str(exit_reference) if exit_reference is not None else "",
                    "exit_reference_source": exit_source,
                    "planned_stop_price": str(stop),
                    "planned_take_profit_price": str(target),
                    "entry_fill_count": len(entry_fills),
                    "exit_fill_count": len(exit_fills),
                }
            )
            self.store.update_trade(
                execution_id,
                realized_cost_json=canonical_json(realized_row),
                cost_error_json=canonical_json(error),
            )
            LOGGER.info(
                "[trade_cost_realized] schema=%s execution_id=%s symbol=%s exit_role=%s"
                " entry_fills=%d exit_fills=%d realized_total_quote=%s realized_bps=%s realized_r=%s"
                " expected_bps=%s expected_r=%s cost_error_quote=%s cost_error_bps=%s cost_error_r=%s"
                " complete=%s reason=%s fee_currencies=%s entry_reference=%s exit_reference=%s"
                " residue_qty=%s status=%s authority=research_only",
                TRADE_COST_MODEL_VERSION,
                execution_id,
                trade["symbol"],
                realized_row["exit_role"] or "-",
                len(entry_fills),
                len(exit_fills),
                realized.total_quote,
                realized.total_bps,
                realized.total_r,
                error["expected_total_cost_bps"] or "-",
                error["expected_total_cost_r"] or "-",
                error["cost_error_quote"] or "-",
                error["cost_error_bps"] or "-",
                error["cost_error_r"] or "-",
                "true" if error["cost_error_complete"] else "false",
                error["cost_error_incomplete_reason"] or "-",
                ",".join(realized.fee_currencies) or "-",
                entry_source,
                exit_source,
                realized.residue_quantity,
                trade["status"],
            )
            payload = {**realized_row, **error}
            self._write_research(
                execution_id=execution_id,
                symbol=str(trade["symbol"]),
                stage=STAGE_TRADE_CLOSED,
                payload=payload,
                authority=trade_closed_field_authority(payload),
            )
        except Exception as exc:  # noqa: BLE001 - a measurement can never break fill handling
            LOGGER.error(
                "[trade_cost_realized_failed] execution_id=%s reason=%s:%s",
                execution_id,
                type(exc).__name__,
                exc,
            )
        self._publish_trade_outcome(execution_id)

    def _trade_finished(self, trade: Mapping[str, Any]) -> bool:
        """The rule ``_record_realized_cost_if_closed`` measures a trade under."""

        if str(trade["status"]) == "CLOSED":
            return True
        return str(trade.get("protection_state") or "") == "DUST_BELOW_QTY_STEP" and not self.store.trade_is_open(
            str(trade["execution_id"])
        )

    def _outcome_path(self, trade: Mapping[str, Any]) -> Path | None:
        if self.outcome_dir is None:
            return None
        request_id = str(trade["request_id"])
        safe = "".join(ch for ch in request_id if ch.isalnum() or ch in "-_")[:160] or str(trade["execution_id"])
        return self.outcome_dir / f"{safe}.json"

    def _publish_trade_outcome(self, execution_id: str) -> bool:
        """Record a finished trade once: ledger first, then the bus file.

        Idempotent: the ledger row is written once, and the file is rewritten
        from that same row only when it is missing.  A failure is logged and
        retried by the periodic sweep; it never touches fill handling.
        """

        try:
            trade = self.store.trade(execution_id)
            if trade is None or not self._trade_finished(trade):
                return False
            stored = str(trade.get("outcome_json") or "{}")
            if stored in {"", "{}"}:
                track = penalty.load_track(str(trade.get("penalty_json") or "{}"))
                fills = self.store.trade_fills(execution_id)
                action_was_pending = penalty.action_pending(track)
                if action_was_pending:
                    # The stream settles a full close before the exit machine
                    # sees it (dust is retired on the fill event), so the
                    # management action is attributed here: it succeeded when
                    # the last strategy exit was its own and an exit sell filled.
                    exits = [e for e in track.get("events") or [] if e.get("event") == "strategy_exit"]
                    own = bool(exits) and str(exits[-1].get("kind")) in self.PENALTY_EXIT_KINDS
                    attempted = str((track.get("action") or {}).get("lifecycle")) == penalty.LIFECYCLE_SUBMISSION_ATTEMPTED
                    if own and attempted and any(fill.get("role") == "exit" for fill in fills):
                        penalty.record_action_outcome(
                            track,
                            succeeded=True,
                            fully_closed=True,
                            reason="exchange_fill_and_position_close_verified",
                            now_ms=self.clock_ms(),
                        )
                    else:
                        penalty.supersede_for_foreign_close(track, self.clock_ms())
                if str(track.get("current_state")) != penalty.STATE_EXITED:
                    previous = str(track.get("current_state"))
                    track["previous_state"] = previous
                    track["current_state"] = penalty.STATE_EXITED
                    track["transition_ms"] = self.clock_ms()
                    track["transition_reason"] = "position_closed"
                exit_kinds = [
                    str(event.get("kind", ""))
                    for event in track.get("events") or []
                    if event.get("event") == "strategy_exit"
                ]
                record = build_trade_outcome(
                    trade,
                    self._trade_request(trade),
                    fills,
                    penalty_track=track,
                    exit_kinds=exit_kinds,
                    closed_at_ms=int(trade["updated_ms"]),
                )
                stored = canonical_json(record)
                path = self._outcome_path(trade)
                if path is not None:
                    # File before ledger: a ledger row is what ends the sweep's
                    # retries, so it may only exist once the file does.
                    atomic_write_json(path, record)
                self.store.update_trade(
                    execution_id,
                    outcome_json=stored,
                    penalty_state=penalty.STATE_EXITED,
                    penalty_json=penalty.dump_track(track),
                )
                LOGGER.warning(
                    "[trade_outcome_recorded] schema=%s execution_id=%s request_id=%s trade_key=%s symbol=%s"
                    " net_pnl_quote=%s realized_r=%s pnl_complete=%s reason=%s exit_roles=%s"
                    " strategy_exit_kinds=%s penalty_strikes=%s pending_action_superseded=%s",
                    TRADE_OUTCOME_SCHEMA_VERSION,
                    execution_id,
                    record["request_id"],
                    record["trade_key"] or "-",
                    record["bybit_symbol"],
                    record["net_pnl_quote"],
                    record["realized_r"] or "-",
                    "true" if record["pnl_complete"] else "false",
                    record["pnl_incomplete_reason"] or "-",
                    ",".join(record["exit"]["roles"]) or "-",
                    ",".join(record["exit"]["strategy_exit_kinds"]) or "-",
                    record["management"]["strikes"],
                    "true" if action_was_pending else "false",
                )
                return True
            path = self._outcome_path(trade)
            if path is not None and not path.exists():
                atomic_write_json(path, json.loads(stored))
            return True
        except Exception as exc:  # noqa: BLE001 - a record can never break fill handling
            LOGGER.error(
                "[trade_outcome_record_failed] execution_id=%s reason=%s:%s",
                execution_id,
                type(exc).__name__,
                exc,
            )
            return False

    def publish_pending_outcomes(self) -> int:
        """Sweep finished trades whose record is missing (restart, failure)."""

        published = 0
        for execution_id in self.store.trades_awaiting_outcome():
            if self._publish_trade_outcome(execution_id):
                published += 1
        return published

    def _managed_inventory_closed(self, execution_id: str) -> bool:
        trade = self.store.trade(execution_id)
        if trade is None:
            return False
        instrument = self.instruments.get(str(trade["symbol"]))
        if instrument is None:
            return False
        tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        return dec(trade["managed_open_qty"]) <= tolerance

    def _protection_order_filter(self, row: Mapping[str, Any]) -> str:
        try:
            raw = json.loads(str(row.get("raw_json", "{}")))
        except json.JSONDecodeError:
            raw = {}
        candidate = str(raw.get("orderFilter", ""))
        if candidate in {"Order", "tpslOrder", "OcoOrder", "BidirectionalTpslOrder"}:
            # A protective role that the exchange reports as a plain Order (the
            # WP2 silent downgrade) must be cancelled as the plain order it is.
            return candidate
        stop_order_type = str(raw.get("stopOrderType", ""))
        if stop_order_type == self.ATTACHED_PROTECTION_STOP_ORDER_TYPE:
            # The attached row carries no orderFilter, and cancelling it under
            # the wrong one answers 170213 "order does not exist" -- which
            # _cancel_row reads as proof of absence.  Its own filter is the only
            # one that may be sent, and WP2-attach proved it cancels the row.
            return self.ATTACHED_PROTECTION_STOP_ORDER_TYPE
        return "OcoOrder" if "oco" in stop_order_type.lower() else "tpslOrder"

    def _cancel_duplicate_protection(
        self,
        trade: Mapping[str, Any],
        role: str,
        rows: list[Mapping[str, Any]],
    ) -> None:
        expected_link = str(trade.get(f"{role}_order_link", "")) if role in {"tp", "sl"} else ""
        expected_id = str(trade.get(f"{role}_order_id", "")) if role in {"tp", "sl"} else ""
        keep = max(
            rows,
            key=lambda row: (
                str(row.get("order_link_id", "")) == expected_link,
                bool(expected_id) and str(row.get("order_id", "")) == expected_id,
                dec(row.get("qty")),
                -int(row.get("updated_ms", 0)),
            ),
        )
        for row in rows:
            if row is keep:
                continue
            self._request_cancel_protection_row(trade, row)

    def _request_cancel_protection_row(
        self, trade: Mapping[str, Any], row: Mapping[str, Any]
    ) -> bool:
        return self._cancel_row(trade, row) == "requested"

    def _cancel_row(self, trade: Mapping[str, Any], row: Mapping[str, Any]) -> str:
        """Request one cancellation: ``requested``, ``not_found`` or ``failed``.

        ``not_found`` is Bybit's own statement that no such order exists; it is
        the only outcome that proves absence.  A failure proves nothing.
        """

        order_filter = "Order" if row.get("role") == "entry" else self._protection_order_filter(row)
        try:
            self.rest.cancel_spot_order(
                {
                    "category": "spot",
                    "symbol": trade["symbol"],
                    "orderId": row.get("order_id") or None,
                    "orderLinkId": row.get("order_link_id") if not row.get("order_id") else None,
                    "orderFilter": order_filter,
                }
            )
            return "requested"
        except BybitAPIError as exc:
            if exc.code in self.ORDER_NOT_FOUND_CODES:
                return "not_found"
            # The trade remains ambiguous either way; reconciliation will
            # confirm whether the requested cancellation actually happened.
            return "failed"
        except (BybitDeadlineExceeded, OSError):
            return "failed"

    def verify_protection(self, execution_id: str) -> bool:
        return self._verify_protection(execution_id, streaming=False)

    def _private_stream_protection_check(self, execution_id: str) -> bool:
        return self._verify_protection(execution_id, streaming=True)

    def _verify_protection(self, execution_id: str, *, streaming: bool) -> bool:
        trade = self.store.trade(execution_id)
        if trade is None:
            return False
        managed = dec(trade["managed_open_qty"])
        rows = self.store.order_rows(execution_id)
        entry_rows = [row for row in rows if row["role"] == "entry"]
        tp_rows = [row for row in rows if row["role"] == "tp" and row["status"] in ACTIVE_ORDER_STATES]
        sl_rows = [row for row in rows if row["role"] == "sl" and row["status"] in ACTIVE_ORDER_STATES]
        oco_rows = [
            row for row in rows if row["role"] == "protective" and row["status"] in ACTIVE_ORDER_STATES
        ]
        instrument = self.instruments.get(str(trade["symbol"]))
        if instrument is None:
            self.store.block_trade(execution_id, "instrument_metadata_missing_during_reconciliation")
            self.reconciliation_complete = False
            self.reconciliation_reason = "instrument_metadata_missing_during_reconciliation"
            return False
        if self._is_degraded(trade):
            return self._verify_degraded(trade, rows, instrument, streaming=streaming)
        execution_tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        # Only open managed inventory depends on every reported fill being
        # accounted for by an authoritative execution row.  A closed trade with
        # no remaining inventory cannot gain quantity from a history row, so an
        # unrecorded historical fill there is provenance, not live risk.
        if managed > 0:
            for row in rows:
                reported = dec(row["cum_exec_qty"])
                recorded = self.store.recorded_execution_quantity(
                    str(row["order_link_id"]), str(row["order_id"])
                )
                if reported > recorded + execution_tolerance:
                    reason = f"order_execution_quantity_gap:{row['role']}"
                    if streaming:
                        # Private streams may deliver the order update before
                        # its execution event.  Await the sibling event and let
                        # the next authoritative reconcile() decide; never
                        # persist ambiguity from a transient delivery race.
                        self._await_execution_event(reason)
                        return False
                    self.store.block_trade(execution_id, reason)
                    self.reconciliation_complete = False
                    self.reconciliation_reason = reason
                    return False
        for role, active in (("tp", tp_rows), ("sl", sl_rows), ("protective", oco_rows)):
            allowed = self._attached_protection_allowance(trade) if role == "protective" else 1
            if len(active) <= allowed:
                continue
            if allowed == 1:
                self._cancel_duplicate_protection(trade, role, active)
            # A split entry's rows each protect their own child's fill and the
            # extra one is not identifiable, so nothing is cancelled there:
            # keeping "the best one" would unprotect real inventory.
            self.store.block_trade(execution_id, f"duplicate_active_protection:{role}")
            self.reconciliation_complete = False
            self.reconciliation_reason = "duplicate_protective_orders"
            return False
        if managed <= 0:
            active_entry_rows = [row for row in entry_rows if row["status"] in ACTIVE_ORDER_STATES]
            if active_entry_rows:
                exchange_armed = False
                for row in active_entry_rows:
                    if row["status"] == "Created":
                        continue
                    armed = self._attached_protection_state(trade, self._row_raw(row))
                    if armed == "mismatch":
                        reason = f"{self.PROTECTION_SHAPE_MISMATCH}:attached_tpsl"
                        self.store.block_trade(execution_id, reason)
                        self.reconciliation_complete = False
                        self.reconciliation_reason = reason
                        return False
                    if armed == "ok":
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
                if streaming:
                    self._release_transient_reasons_if_resolved()
                return True
            active_protection = tp_rows + sl_rows + oco_rows
            if active_protection:
                if any(self._execution_gap(row, execution_tolerance) for row in entry_rows):
                    # The entry reported a fill whose execution event has not
                    # landed yet, so the inventory exists while managed reads
                    # zero.  Cancelling the protection the exchange attached to
                    # that very fill, on a number known to be stale, would strip
                    # held inventory.  Wait for the sibling event instead.
                    reason = "order_execution_quantity_gap:entry"
                    if streaming:
                        self._await_execution_event(reason)
                        return False
                    self.store.block_trade(execution_id, reason)
                    self.reconciliation_complete = False
                    self.reconciliation_reason = reason
                    return False
                for row in active_protection:
                    self._request_cancel_protection_row(trade, row)
                self.store.block_trade(execution_id, "protective_orders_without_managed_inventory")
                self.reconciliation_complete = False
                self.reconciliation_reason = "protective_orders_without_managed_inventory"
                return False
            if str(trade["ambiguity_reason"]) in self.TERMINAL_AMBIGUITY_REASONS:
                return False
            self.store.update_trade(
                execution_id,
                protected_qty=Decimal("0"),
                protection_state="NOT_REQUIRED",
                reconciliation_state="RECONCILED",
                ambiguity_reason="",
                # Nothing held: nothing exposed (the trade may retire now).
                unprotected_since_ms=0,
            )
            if streaming:
                self._release_transient_reasons_if_resolved()
            return True
        tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        paired_qty = min(
            max((dec(row["qty"]) for row in tp_rows), default=Decimal("0")),
            max((dec(row["qty"]) for row in sl_rows), default=Decimal("0")),
        )
        oco_qty = Decimal("0")
        oco_count = 0
        for row in oco_rows:
            try:
                raw = json.loads(str(row["raw_json"]))
            except json.JSONDecodeError:
                continue
            if dec(raw.get("takeProfit")) > 0 and dec(raw.get("stopLoss")) > 0:
                # At most one row per entry order (bounded above), each covering
                # its own order's fill, so a split entry's rows add up.
                oco_qty += dec(row["qty"])
                oco_count += 1
        explicit_qty = max(paired_qty, oco_qty)
        attached = False
        for row in entry_rows:
            # A locally persisted create payload or REST acknowledgement is not
            # proof that exchange-side protection exists. Only a state observed
            # through the private stream or REST reconciliation may establish it.
            if row["status"] not in ACTIVE_ORDER_STATES or row["status"] == "Created":
                continue
            armed = self._attached_protection_state(trade, self._row_raw(row))
            if armed == "mismatch":
                reason = f"{self.PROTECTION_SHAPE_MISMATCH}:attached_tpsl"
                self.store.block_trade(execution_id, reason)
                self.reconciliation_complete = False
                self.reconciliation_reason = reason
                return False
            attached = armed == "ok"
            if attached:
                break
        protected = max(explicit_qty, managed if attached else Decimal("0"))
        # Bybit floors each attached row to the quantity step, so every row may
        # fall short of its own order's fill by less than one step.
        if protected + tolerance * max(1, oco_count) >= managed:
            self.store.update_trade(
                execution_id,
                protected_qty=protected,
                protection_state=(
                    "VERIFIED_NATIVE_ATTACHED"
                    if attached
                    else "VERIFIED_NATIVE_OCO"
                ),
                reconciliation_state="RECONCILED",
                ambiguity_reason="",
            )
            if streaming:
                self._release_transient_reasons_if_resolved()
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

    # ------------------------------------------------------------------
    # Degraded SL-only protection for Spot MARKET entries.
    #
    # WP2 (live demo, 2026-09-11) proved that Bybit Spot accepts exactly one
    # native protection shape for inventory already held: a single-sided
    # ``orderFilter=tpslOrder`` Market-on-trigger SELL, which locks its base
    # quantity.  No combined TP+SL is creatable after a market fill (the OCO
    # attempt was silently downgraded to a plain limit sell), so the take profit
    # is strategy-managed while the stop stays exchange-native.
    #
    # Invariant: protected_qty >= managed_open_qty - one qty_step, where only a
    # stop the exchange itself reported (private stream or REST read-back) with
    # the approved trigger counts.  Placement runs only on the main thread
    # (maintain / reconcile); private-stream threads record state and cancel.
    # ------------------------------------------------------------------

    def _is_degraded(self, trade: Mapping[str, Any]) -> bool:
        return str(trade.get("protection_mode", "")) == self.PROTECTION_MODE_DEGRADED

    @staticmethod
    def _trade_request(trade: Mapping[str, Any]) -> dict[str, Any]:
        try:
            value = json.loads(str(trade["request_json"]))
        except (KeyError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _row_raw(row: Mapping[str, Any]) -> dict[str, Any]:
        try:
            value = json.loads(str(row.get("raw_json", "{}")))
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _remaining(row: Mapping[str, Any]) -> Decimal:
        return max(Decimal("0"), dec(row["qty"]) - dec(row["cum_exec_qty"]))

    def _stored_order_raw(self, execution_id: str, order_link: str, order_id: str) -> dict[str, Any]:
        for row in self.store.order_rows(execution_id):
            if (order_id and str(row["order_id"]) == order_id) or (
                order_link and str(row["order_link_id"]) == order_link
            ):
                return self._row_raw(row)
        return {}

    def _execution_gap(self, row: Mapping[str, Any], tolerance: Decimal) -> bool:
        recorded = self.store.recorded_execution_quantity(str(row["order_link_id"]), str(row["order_id"]))
        return dec(row["cum_exec_qty"]) > recorded + tolerance

    def _refresh_allowed(self, key: str, interval_ms: int | None = None) -> bool:
        now = self.clock_ms()
        last = self._last_refresh_ms.get(key)
        if last is not None and now - last < (interval_ms or self.REST_REFRESH_INTERVAL_MS):
            return False
        self._last_refresh_ms[key] = now
        return True

    def _native_stop_row_state(self, row: Mapping[str, Any], stop: Decimal) -> str:
        """Classify an exchange-reported stop row.

        ``shape_mismatch``: not the WP2-proved P3M shape at all (another order
        filter -- e.g. the silent OcoOrder downgrade to a plain limit SELL --
        another order type, side or stop kind).  ``contents_mismatch``: the
        right shape carrying a trigger other than the approved stop.
        ``unproven``: nothing contradicts it, but not yet enough to prove it.
        """

        raw = self._row_raw(row)
        side = str(raw.get("side") or row.get("side") or "")
        order_filter = str(raw.get("orderFilter") or "")
        kind = str(raw.get("stopOrderType") or "")
        trigger = dec(raw.get("triggerPrice"))
        order_type = str(raw.get("orderType") or "")
        if side and side != "Sell":
            return "shape_mismatch"
        if order_filter and order_filter != "tpslOrder":
            return "shape_mismatch"
        if kind and "tpsl" not in kind.lower():
            return "shape_mismatch"
        if order_type and order_type != "Market":
            return "shape_mismatch"
        if trigger > 0 and trigger != stop:
            return "contents_mismatch"
        if not str(row.get("order_id") or "") or side != "Sell" or not kind or trigger <= 0:
            # Nothing contradicts the approved stop, but the exchange has not
            # yet reported enough to prove it.  It never counts as protection.
            return "unproven"
        return "verified"

    def _degraded_block(self, trade: Mapping[str, Any], reason: str) -> bool:
        execution_id = str(trade["execution_id"])
        if str(trade["ambiguity_reason"]) != reason:
            LOGGER.error(
                "bybit_degraded_protection_blocked execution_id=%s symbol=%s reason=%s",
                execution_id,
                trade["symbol"],
                reason,
            )
        self.store.block_trade(execution_id, reason)
        self.reconciliation_complete = False
        self.reconciliation_reason = reason
        return False

    def _degraded_unprotected(self, trade: Mapping[str, Any], protected: Decimal, reason: str) -> bool:
        execution_id = str(trade["execution_id"])
        if str(trade["protection_state"]) != "UNPROTECTED" or str(trade["ambiguity_reason"]) != reason:
            LOGGER.critical(
                "bybit_native_stop_unprotected execution_id=%s symbol=%s managed_qty=%s"
                " protected_qty=%s reason=%s action=new_exposure_blocked",
                execution_id,
                trade["symbol"],
                trade["managed_open_qty"],
                protected,
                reason,
            )
        self.store.update_trade(
            execution_id,
            protected_qty=protected,
            protection_state="UNPROTECTED",
            reconciliation_state="AMBIGUOUS",
            ambiguity_reason=reason,
        )
        self.reconciliation_complete = False
        self.reconciliation_reason = "unprotected_managed_inventory"
        return False

    def _verify_degraded(
        self,
        trade: Mapping[str, Any],
        rows: list[dict[str, Any]],
        instrument: Instrument,
        *,
        streaming: bool,
    ) -> bool:
        execution_id = str(trade["execution_id"])
        reason_now = str(trade["ambiguity_reason"])
        if reason_now in self.TERMINAL_AMBIGUITY_REASONS:
            self.reconciliation_complete = False
            self.reconciliation_reason = reason_now
            return False
        managed = dec(trade["managed_open_qty"])
        tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        stop = dec(self._trade_request(trade).get("stop_loss"))
        now = self.clock_ms()
        deadline = int(trade.get("protection_deadline_ms") or 0)
        exit_state = str(trade.get("exit_state") or "")
        closed = managed <= 0 and str(trade["status"]) in {"CLOSED", "OVERSELL_AMBIGUOUS"}
        if not closed:
            for row in rows:
                if not self._execution_gap(row, tolerance):
                    continue
                if deadline and now > deadline:
                    return self._degraded_unprotected(
                        trade, Decimal("0"), "native_stop_protection_deadline_exceeded"
                    )
                reason = f"order_execution_quantity_gap:{row['role']}"
                if streaming:
                    # A fill reported ahead of its execution row: the inventory
                    # is not yet proven, so neither protection nor its absence is.
                    self._await_execution_event(reason)
                    return False
                self.store.block_trade(execution_id, reason)
                self.reconciliation_complete = False
                self.reconciliation_reason = reason
                return False
        foreign = [
            row for row in rows
            if row["role"] in {"tp", "protective"} and row["status"] in ACTIVE_ORDER_STATES
        ]
        if foreign and exit_state and managed > tolerance and exit_state.partition(":")[0] in self.PENALTY_EXIT_KINDS:
            # A management exit switched an attached-TP/SL trade to this mode
            # and its exit machine is cancelling that attached row now; the row
            # still protects the inventory until the exchange reports it gone.
            protected_attached = sum((self._remaining(row) for row in foreign), Decimal("0"))
            self.store.update_trade(
                execution_id,
                protected_qty=protected_attached,
                protection_state=f"STRATEGY_{exit_state.partition(':')[0]}_EXIT_IN_PROGRESS",
            )
            if streaming:
                self._release_transient_reasons_if_resolved()
            return True
        if foreign:
            for row in foreign:
                self._request_cancel_protection_row(trade, row)
            return self._degraded_block(trade, "unexpected_native_protection_on_degraded_trade")
        live_stops = [
            row for row in rows
            if row["role"] == "sl" and row["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"}
        ]
        observed = [row for row in live_stops if row["status"] in self.EXCHANGE_OBSERVED_ACTIVE]
        states = {str(row["order_link_id"]): self._native_stop_row_state(row, stop) for row in observed}
        shape = [row for row in observed if states[str(row["order_link_id"])] == "shape_mismatch"]
        contents = [row for row in observed if states[str(row["order_link_id"])] == "contents_mismatch"]
        if shape or contents:
            for row in shape + contents:
                self._request_cancel_protection_row(trade, row)
            if shape:
                LOGGER.critical(
                    "bybit_protection_shape_mismatch execution_id=%s symbol=%s reported=%s"
                    " expected=tpslOrder_market_sell action=cancel_and_reinstall",
                    execution_id,
                    trade["symbol"],
                    ",".join(
                        "%s/%s/%s" % (
                            self._row_raw(row).get("orderFilter", ""),
                            self._row_raw(row).get("orderType", ""),
                            self._row_raw(row).get("side", ""),
                        )
                        for row in shape
                    ),
                )
                return self._degraded_block(trade, f"{self.PROTECTION_SHAPE_MISMATCH}:native_stop")
            return self._degraded_block(trade, "native_stop_contents_mismatch")
        verified = [row for row in observed if states[str(row["order_link_id"])] == "verified"]
        protected = sum((self._remaining(row) for row in verified), Decimal("0"))
        entry_rows = [row for row in rows if row["role"] == "entry"]
        if managed <= tolerance:
            if any(row["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"} for row in entry_rows):
                if deadline and now > deadline:
                    return self._degraded_unprotected(
                        trade, protected, "market_entry_fill_unresolved_past_protection_deadline"
                    )
                self.store.update_trade(
                    execution_id, protected_qty=protected, protection_state="PENDING_ENTRY_FILL"
                )
                if streaming:
                    self._release_transient_reasons_if_resolved()
                return True
            if live_stops:
                # A stop larger than the held inventory could sell unrelated
                # wallet holdings.  Request cancellation; stay blocked until the
                # exchange reports it terminal.
                for row in live_stops:
                    if row["status"] != "Created":
                        self._request_cancel_protection_row(trade, row)
                return self._degraded_block(trade, "protective_orders_without_managed_inventory")
            # Nothing sellable is held, so nothing is exposed.  The trade may
            # now retire from the open set, after which the guard never runs
            # for it again: clear the exposure clock here, not there.
            # unprotected_window_ms keeps the recorded window.
            self.store.update_trade(
                execution_id,
                protected_qty=Decimal("0"),
                protection_state="DUST_BELOW_QTY_STEP" if managed > 0 else "NOT_REQUIRED",
                protection_deadline_ms=0,
                exit_state="",
                reconciliation_state="RECONCILED",
                ambiguity_reason="",
                unprotected_since_ms=0,
            )
            # Settling the dust is what ends a Spot trade whose exit could not
            # sell the last fraction of a step; no fill event will follow.
            self._record_realized_cost_if_closed(execution_id)
            if streaming:
                self._release_transient_reasons_if_resolved()
            return True
        potential = sum((self._remaining(row) for row in live_stops), Decimal("0"))
        if potential > managed + tolerance:
            cancellable = [row for row in live_stops if row["status"] != "Created"] or live_stops
            surplus = max(
                cancellable,
                key=lambda row: (
                    str(row["order_link_id"]) != str(trade["sl_order_link"]),
                    int(row["updated_ms"]),
                ),
            )
            self._request_cancel_protection_row(trade, surplus)
            return self._degraded_block(trade, "native_stop_quantity_exceeds_managed_inventory")
        if exit_state:
            kind = exit_state.partition(":")[0]
            if protected + tolerance >= managed or (deadline and now <= deadline):
                self.store.update_trade(
                    execution_id,
                    protected_qty=protected,
                    protection_state=f"STRATEGY_{kind}_EXIT_IN_PROGRESS",
                )
                if streaming:
                    self._release_transient_reasons_if_resolved()
                return True
            return self._degraded_unprotected(trade, protected, "strategy_exit_protection_deadline_exceeded")
        gap_qty = _floor_to_step(max(Decimal("0"), managed - protected), instrument.qty_step)
        if not live_stops and stop > 0 and self._below_stop_minimum(instrument, gap_qty, stop):
            return self._degraded_residual(trade, managed, instrument, stop, streaming=streaming)
        # Verified stops cover everything but a remainder Bybit would refuse to
        # protect (below min_qty or min_notional at the trigger).  No stop can
        # ever be placed for it: it is the same bounded, unprotectable residual,
        # not an installation still in progress.
        residual_only = (
            protected > 0
            and stop > 0
            and len(verified) == len(live_stops)
            and self._below_stop_minimum(instrument, gap_qty, stop)
        )
        if protected + tolerance >= managed or residual_only:
            if str(trade["protection_state"]) != "VERIFIED_NATIVE_SL_ONLY":
                LOGGER.warning(
                    "bybit_native_stop_verified execution_id=%s symbol=%s managed_qty=%s"
                    " protected_qty=%s unprotectable_residual_qty=%s trigger_price=%s"
                    " mode=degraded_sl_only take_profit=strategy_managed source=exchange_reported",
                    execution_id,
                    trade["symbol"],
                    managed,
                    protected,
                    gap_qty if protected + tolerance < managed else Decimal("0"),
                    stop,
                )
            self.store.update_trade(
                execution_id,
                protected_qty=protected,
                protection_state="VERIFIED_NATIVE_SL_ONLY",
                protection_deadline_ms=0,
                reconciliation_state="RECONCILED",
                ambiguity_reason="",
            )
            if streaming:
                self._release_transient_reasons_if_resolved()
            return True
        if reason_now.startswith(self.DEFINITIVE_PROTECTION_FAILURE_PREFIX):
            # Bybit refused the stop outright.  An unexpired deadline must not
            # relabel that refusal as an installation still in progress.
            return self._degraded_unprotected(trade, protected, reason_now)
        if deadline <= 0:
            deadline = now + self.protection_deadline_ms
            self.store.update_trade(execution_id, protection_deadline_ms=deadline)
        if now <= deadline:
            fields: dict[str, Any] = {"protected_qty": protected, "protection_state": "PROTECTION_PENDING"}
            if str(trade["reconciliation_state"]) != "AMBIGUOUS":
                # Never clear an ambiguity raised by another check.
                fields["reconciliation_state"] = "PENDING"
            self.store.update_trade(execution_id, **fields)
            if streaming:
                self._release_transient_reasons_if_resolved()
            return True
        return self._degraded_unprotected(trade, protected, "native_stop_protection_deadline_exceeded")

    def _degraded_residual(
        self,
        trade: Mapping[str, Any],
        managed: Decimal,
        instrument: Instrument,
        stop: Decimal,
        *,
        streaming: bool,
    ) -> bool:
        """Held inventory the exchange will not let anyone protect with a stop.

        Bybit refuses a stop below ``min_qty`` or ``min_notional`` at the
        trigger, so the residual cannot carry native protection by any means.
        The same minimums refuse a market sell of it at or below the stop, so
        no exit is placeable there either; the guard reports that once.  It
        stays owned and counted, keeps its strategy take profit, and does not
        block the rest of the book: its worst loss is bounded by the
        exchange's own minimum order value.
        """

        execution_id = str(trade["execution_id"])
        if str(trade["protection_state"]) != self.UNPROTECTABLE_RESIDUAL:
            LOGGER.critical(
                "bybit_unprotectable_residual execution_id=%s symbol=%s managed_qty=%s"
                " min_qty=%s min_notional=%s stop=%s notional_at_stop=%s"
                " action=hold_below_exchange_minimum_non_blocking",
                execution_id,
                trade["symbol"],
                managed,
                instrument.min_qty,
                instrument.min_notional,
                stop,
                managed * stop,
            )
        self.store.update_trade(
            execution_id,
            protected_qty=Decimal("0"),
            protection_state=self.UNPROTECTABLE_RESIDUAL,
            protection_deadline_ms=0,
            reconciliation_state="RECONCILED",
            ambiguity_reason="",
        )
        if streaming:
            self._release_transient_reasons_if_resolved()
        return True

    def _management_quote(self, symbol: str) -> tuple[Decimal, Decimal, str] | None:
        """Best bid/ask for managing held inventory: public feed, else REST book.

        The REST top of book has its own freshness clock and is used only to
        manage inventory already held (take profit, software stop, stop side).
        Entry admission never reads it: ``_market_entry_price`` requires the
        fully ready public feed.
        """

        quote = self._live_quote(symbol)
        if quote is not None:
            return quote[0], quote[1], "public_ws"
        now = self.clock_ms()
        cached = self._management_quotes.get(symbol)
        if cached is not None and now - cached[2] <= self.MANAGEMENT_QUOTE_MAX_AGE_MS:
            return cached[0], cached[1], "rest_orderbook"
        if not self._refresh_allowed(f"mgmt_quote|{symbol}", self.MANAGEMENT_QUOTE_REFRESH_MS):
            return None
        try:
            # Main thread: a slow book may never stall maintenance for long.
            book = self.rest.orderbook(symbol, limit=1, timeout_sec=self.MANAGEMENT_QUOTE_TIMEOUT_SEC)
            bid = dec(book["b"][0][0])
            ask = dec(book["a"][0][0])
            snapshot_ms = int(book.get("ts") or 0)
        except (
            BybitAPIError,
            BybitDeadlineExceeded,
            OSError,
            ArithmeticError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
        ):
            return None
        # Bybit signs requests only within the 5 s receive window, so a
        # snapshot further than that from this clock is not a current book.
        if bid <= 0 or ask < bid or snapshot_ms <= 0 or abs(now - snapshot_ms) > 5_000:
            return None
        self._management_quotes[symbol] = (bid, ask, now)
        return bid, ask, "rest_orderbook"

    def _executable_bid(self, symbol: str) -> Decimal | None:
        quote = self._management_quote(symbol)
        return quote[0] if quote is not None else None

    def _stop_side_still_protective(self, trade: Mapping[str, Any], stop: Decimal) -> bool:
        """A Spot trigger side is decided by the exchange relative to the market.

        Bybit documents ``triggerDirection`` for linear/inverse only.  A SELL
        trigger placed above the market would wait for a recovery instead of
        limiting the loss, so a stop is placed only while the bid is above it.
        A bid at or through the stop means the stop has already been hit: the
        inventory leaves at market exactly as the native stop would have.
        """

        bid = self._executable_bid(str(trade["symbol"]))
        if bid is None:
            return False
        if bid <= stop:
            instrument = self.instruments.get(str(trade["symbol"]))
            if instrument is not None and self._exit_sellable(
                trade, instrument, dec(trade["managed_open_qty"]), bid
            ):
                self._begin_strategy_exit(trade, self.EXIT_STOP_BREACH, bid)
            return False
        return True

    def _next_stop_link(self, trade: Mapping[str, Any], stop_rows: list[dict[str, Any]]) -> str:
        used = {str(row["order_link_id"]) for row in stop_rows}
        first = str(trade["sl_order_link"])
        if first not in used:
            return first
        tranche = 1
        while True:
            link = _order_link("s", f"{trade['execution_id']}|{tranche}")
            if link not in used:
                return link
            tranche += 1

    def _validated_stop_quantity(self, instrument: Instrument, qty: Decimal, execution_id: str) -> Decimal:
        try:
            return self.account.validate_sell(instrument, qty)
        except SpotAccountError as exc:
            if str(exc) != "wallet_below_strategy_sell_quantity" or not self._refresh_allowed(
                f"wallet|{execution_id}"
            ):
                raise
        # The private wallet event can trail the fill by a round trip; the REST
        # wallet is the same authority, read directly.
        try:
            self.account.update_wallet(self.rest.wallet_balance())
        except (BybitAPIError, BybitDeadlineExceeded, OSError) as exc:
            raise SpotAccountError("wallet_refresh_failed") from exc
        return self.account.validate_sell(instrument, qty)

    def _read_back_orders(
        self, trade: Mapping[str, Any], links: Iterable[str], *, force: bool = False
    ) -> None:
        """Feed Bybit's own report of our order rows through the order path.

        Open listings are read before history, so a live report wins, and the
        stop listing before the default one.  The default listings are read
        only for a row still unaccounted for: a stop Bybit silently re-typed
        (the WP2 OcoOrder downgrade to a plain limit SELL) never appears in the
        stop listing and would otherwise stay invisible.
        """

        execution_id = str(trade["execution_id"])
        if not force and not self._refresh_allowed(f"readback|{execution_id}"):
            return
        rows = {str(row["order_link_id"]): row for row in self.store.order_rows(execution_id)}
        wanted_links = {link for link in links if link in rows}
        if not wanted_links:
            return
        link_for_id = {
            str(rows[link]["order_id"]): link for link in wanted_links if str(rows[link]["order_id"])
        }
        found: set[str] = set()

        def feed(listing: list[dict[str, Any]]) -> None:
            for raw in listing:
                link = str(raw.get("orderLinkId", ""))
                owner = link if link in wanted_links else link_for_id.get(str(raw.get("orderId", "")), "")
                if owner and owner not in found:
                    found.add(owner)
                    self.on_order(raw)

        symbol = str(trade["symbol"])
        start_ms = int(trade["created_ms"]) - 60_000
        listings: tuple[Callable[[], list[dict[str, Any]]], ...] = (
            lambda: self.rest.open_orders(symbol=symbol, order_filter="tpslOrder"),
            lambda: self.rest.open_orders(symbol=symbol),
            lambda: self.rest.order_history(symbol=symbol, start_ms=start_ms, order_filter="tpslOrder"),
            lambda: self.rest.order_history(symbol=symbol, start_ms=start_ms),
        )
        try:
            for listing in listings:
                if not wanted_links - found:
                    break
                feed(listing())
        except (BybitAPIError, BybitDeadlineExceeded, OSError) as exc:
            LOGGER.warning(
                "bybit_order_readback_failed execution_id=%s error=%s",
                execution_id,
                type(exc).__name__,
            )

    def _send_native_stop(
        self,
        trade: Mapping[str, Any],
        instrument: Instrument,
        link: str,
        qty: Decimal,
        stop: Decimal,
    ) -> None:
        execution_id = str(trade["execution_id"])
        record = {
            "orderLinkId": link,
            "orderId": "",
            "symbol": instrument.symbol,
            "side": "Sell",
            "orderStatus": "Created",
            "qty": str(qty),
            "cumExecQty": "0",
            # Local intent only; verification reads the exchange's own fields.
            "orderFilter": "tpslOrder",
            "localTriggerPrice": str(stop),
        }
        payload = {
            "category": "spot",
            "symbol": instrument.symbol,
            "isLeverage": 0,
            "side": "Sell",
            "orderType": "Market",
            "marketUnit": "baseCoin",
            "qty": str(qty),
            "triggerPrice": str(stop),
            "orderFilter": "tpslOrder",
            "orderLinkId": link,
        }
        # An unproven shape is refused before any identity is persisted.
        self._assert_payload_shape(payload)
        current = next(
            (row for row in self.store.order_rows(execution_id) if str(row["order_link_id"]) == link),
            None,
        )
        resend = current is not None
        if not resend:
            # Persist the deterministic identity before the request so a crash
            # or timeout can only ever resend the same link.
            self.store.upsert_order(execution_id, "sl", record)
        try:
            response = self._place_order(payload)
        except BybitAPIError as exc:
            if exc.retryable or exc.code in self.DUPLICATE_REQUEST_CODES:
                self._read_back_orders(trade, [link], force=True)
                return
            if resend:
                # A resend may be refused because the first send already locked
                # the base.  Only the exchange's listing can settle it.
                self._read_back_orders(trade, [link], force=True)
                latest = next(
                    (row for row in self.store.order_rows(execution_id) if str(row["order_link_id"]) == link),
                    None,
                )
                if latest is not None and str(latest["status"]) != "Created":
                    return
            self.store.upsert_order(
                execution_id, "sl", {**record, "orderStatus": "Rejected", "rejectCode": str(exc.code)}
            )
            self._stop_install_backoff_until[execution_id] = self.clock_ms() + self.protection_deadline_ms
            self._degraded_unprotected(
                self.store.trade(execution_id) or trade,
                dec(trade["protected_qty"]),
                f"native_stop_install_rejected:{exc.code}",
            )
            return
        except (BybitDeadlineExceeded, OSError):
            # A timeout is not a rejection: the link stays Created and is settled
            # by read-back or by an idempotent resend of the same link.
            return
        result = response.get("result", {})
        order_id = str(result.get("orderId", "")) if isinstance(result, Mapping) else ""
        if not order_id:
            return
        latest = next(
            (row for row in self.store.order_rows(execution_id) if str(row["order_link_id"]) == link),
            None,
        )
        if latest is None or str(latest["status"]) == "Created":
            # Never regress a status the private stream already reported.
            self.store.upsert_order(execution_id, "sl", {**record, "orderId": order_id, "orderStatus": "REST_ACK"})
        refreshed = self.store.trade(execution_id) or trade
        if not str(refreshed["sl_order_id"]):
            self.store.update_trade(execution_id, sl_order_id=order_id)
        LOGGER.warning(
            "bybit_native_stop_submitted execution_id=%s symbol=%s order_link_id=%s qty=%s"
            " trigger_price=%s mode=degraded_sl_only take_profit=strategy_managed",
            execution_id,
            instrument.symbol,
            link,
            qty,
            stop,
        )
        # REST acceptance is not protection: read the stop back from Bybit.
        self._read_back_orders(refreshed, [link], force=True)

    def _ensure_degraded_protection(self, execution_id: str) -> None:
        """Arm the WP2-proved native stop for inventory the trade actually holds."""

        trade = self.store.trade(execution_id)
        if trade is None or not self._is_degraded(trade):
            return
        if str(trade["ambiguity_reason"]) in self.TERMINAL_AMBIGUITY_REASONS:
            return
        instrument = self.instruments.get(str(trade["symbol"]))
        if instrument is None:
            return
        rows = self.store.order_rows(execution_id)
        unresolved = [
            str(row["order_link_id"])
            for row in rows
            if row["role"] == "sl" and row["status"] in {"Created", "REST_ACK"}
        ]
        if unresolved:
            self._read_back_orders(trade, unresolved)
            trade = self.store.trade(execution_id)
            if trade is None:
                return
            rows = self.store.order_rows(execution_id)
        if str(trade.get("exit_state") or ""):
            return
        tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        if any(
            row["role"] == "entry" and row["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"}
            for row in rows
        ):
            # An IOC entry is terminal within one round trip; arm once, for the
            # final acquired quantity, instead of racing partial fills.
            return
        if any(self._execution_gap(row, tolerance) for row in rows):
            return  # held inventory is not yet proven by execution rows
        managed = dec(trade["managed_open_qty"])
        if managed <= tolerance:
            return
        if self.clock_ms() < self._stop_install_backoff_until.get(execution_id, 0):
            return
        stop = dec(self._trade_request(trade).get("stop_loss"))
        stop_rows = [row for row in rows if row["role"] == "sl"]
        live_stops = [row for row in stop_rows if row["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"}]
        for row in live_stops:
            if row["status"] != "Created":
                continue
            link = str(row["order_link_id"])
            # Unproven submission: the deterministic link is the idempotency key,
            # so a resend either creates the stop or returns duplicate-id.
            if self._refresh_allowed(f"resend|{link}") and self._stop_side_still_protective(trade, stop):
                self._send_native_stop(trade, instrument, link, dec(row["qty"]), stop)
            return
        covered = sum((self._remaining(row) for row in live_stops), Decimal("0"))
        gap = managed - covered
        if gap <= tolerance:
            return
        qty = _floor_to_step(gap, instrument.qty_step)
        if self._below_stop_minimum(instrument, qty, stop):
            # Bybit refuses a *new* stop this small, but WP2-A1 (live demo,
            # proved twice) settled that amending a live one raises its
            # quantity.  Growing the stop that already exists protects a
            # remainder no separate order could ever cover; only if there is no
            # such stop is the remainder genuinely unprotectable.
            self._amend_stop_quantity_upward(trade, instrument, live_stops, managed, stop)
            return
        try:
            qty = self._validated_stop_quantity(instrument, qty, execution_id)
        except SpotAccountError as exc:
            if self._refresh_allowed(f"stop_qty_log|{execution_id}", self.STALE_REFRESH_INTERVAL_MS):
                LOGGER.error(
                    "bybit_native_stop_quantity_unavailable execution_id=%s reason=%s",
                    execution_id,
                    exc,
                )
            return
        if not self._stop_side_still_protective(trade, stop):
            return
        self._send_native_stop(trade, instrument, self._next_stop_link(trade, stop_rows), qty, stop)

    def _amend_stop_quantity_upward(
        self,
        trade: Mapping[str, Any],
        instrument: Instrument,
        live_stops: list[dict[str, Any]],
        managed: Decimal,
        stop: Decimal,
    ) -> None:
        """Grow one live native stop to cover a remainder no new order could.

        ``POST /v5/order/amend`` with ``{category: spot, orderId, qty,
        orderFilter: tpslOrder}`` returned retCode 0 and a changed read-back
        quantity on live demo, twice (WP2-A1).  Without it a remainder below
        ``min_qty`` or ``min_notional`` stays permanently unprotected even while
        a stop covering the rest of the same inventory sits beside it.

        Only a stop the exchange itself reported, in the proved P3M shape and
        carrying the approved trigger, may be grown: amending anything else
        would be re-using an order whose contents were never verified.
        """

        execution_id = str(trade["execution_id"])
        verified = [
            row
            for row in live_stops
            if row["status"] in self.EXCHANGE_OBSERVED_ACTIVE
            and str(row["order_id"])
            and self._native_stop_row_state(row, stop) == "verified"
        ]
        if not verified:
            return
        target = max(verified, key=lambda row: (dec(row["qty"]), str(row["order_link_id"])))
        siblings = sum(
            (self._remaining(row) for row in verified if row is not target), Decimal("0")
        )
        current = dec(target["qty"])
        # This resizes the order that already holds the reservation, so the
        # reserved-quantity rule guarding a *new* stop does not apply.  The two
        # bounds that do: never more than this trade manages, never more than
        # the wallet actually holds.
        desired = _floor_to_step(
            min(
                max(Decimal("0"), managed - siblings),
                self.account.base_inventory(instrument),
            ),
            instrument.qty_step,
        )
        if desired <= current:
            return
        if not self._refresh_allowed(f"stop_amend|{target['order_link_id']}"):
            return
        if not self._stop_side_still_protective(trade, stop):
            return
        link = str(target["order_link_id"])
        try:
            self.rest.amend_spot_order(
                {
                    "category": "spot",
                    "symbol": str(trade["symbol"]),
                    "orderId": str(target["order_id"]),
                    "qty": str(desired),
                    "orderFilter": "tpslOrder",
                }
            )
        except (BybitAPIError, BybitDeadlineExceeded, OSError) as exc:
            LOGGER.warning(
                "bybit_native_stop_amend_failed execution_id=%s order_link_id=%s"
                " from_qty=%s to_qty=%s error=%s",
                execution_id,
                link,
                current,
                desired,
                type(exc).__name__,
            )
            # The amend may have applied before the failure surfaced; only the
            # exchange's own report settles which quantity is live.
            self._read_back_orders(trade, [link], force=True)
            return
        LOGGER.warning(
            "bybit_native_stop_quantity_amended execution_id=%s symbol=%s order_link_id=%s"
            " from_qty=%s to_qty=%s trigger_price=%s"
            " reason=remainder_below_exchange_minimum_for_a_separate_stop",
            execution_id,
            trade["symbol"],
            link,
            current,
            desired,
            stop,
        )
        # REST acceptance is not protection: read the new quantity back.
        self._read_back_orders(trade, [link], force=True)

    def _refresh_trade_from_rest(self, trade: Mapping[str, Any]) -> None:
        """Poll entry/exit outcomes and missing fills the private stream has not shown."""

        execution_id = str(trade["execution_id"])
        instrument = self.instruments.get(str(trade["symbol"]))
        if instrument is None:
            return
        tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        rows = self.store.order_rows(execution_id)
        pending = [
            row for row in rows
            if row["role"] in {"entry", "exit"} and row["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"}
        ]
        gaps = [row for row in rows if self._execution_gap(row, tolerance)]
        if not pending and not gaps:
            return
        deadline = int(trade.get("protection_deadline_ms") or 0)
        interval = (
            self.STALE_REFRESH_INTERVAL_MS
            if deadline and self.clock_ms() > deadline
            else self.REST_REFRESH_INTERVAL_MS
        )
        if not self._refresh_allowed(f"orders|{execution_id}", interval):
            return
        links = {str(row["order_link_id"]) for row in rows}
        ids = {str(row["order_id"]) for row in rows if str(row["order_id"])}
        try:
            for row in pending:
                found = self._find_order(str(row["order_link_id"]))
                if found is not None:
                    self.on_order(found)
            for raw in self.rest.executions(
                symbol=str(trade["symbol"]), start_ms=int(trade["created_ms"]) - 60_000
            ):
                exec_id = str(raw.get("execId", ""))
                if not exec_id or self.store.execution_exists(exec_id):
                    continue
                if str(raw.get("orderLinkId", "")) in links or str(raw.get("orderId", "")) in ids:
                    self.on_execution(raw)
        except (BybitAPIError, BybitDeadlineExceeded, OSError) as exc:
            LOGGER.warning(
                "bybit_protection_refresh_failed execution_id=%s error=%s",
                execution_id,
                type(exc).__name__,
            )

    def _begin_strategy_exit(self, trade: Mapping[str, Any], kind: str, observed_bid: Decimal) -> bool:
        execution_id = str(trade["execution_id"])
        if str(trade.get("exit_state") or ""):
            return False
        now = self.clock_ms()
        if now < self._exit_retry_after_ms.get(execution_id, 0):
            return False
        track = penalty.load_track(str(trade.get("penalty_json") or "{}"))
        penalty._event(track, now, "strategy_exit", kind=kind, observed_bid=str(observed_bid))
        self.store.update_trade(
            execution_id,
            exit_state=f"{kind}:{self.EXIT_CANCEL_PENDING}",
            protection_deadline_ms=now + self.protection_deadline_ms,
            penalty_json=penalty.dump_track(track),
        )
        LOGGER.warning(
            "bybit_strategy_exit_started execution_id=%s symbol=%s kind=%s observed_bid=%s"
            " managed_qty=%s sequence=cancel_protection_then_market_sell deadline_ms=%d",
            execution_id,
            trade["symbol"],
            kind,
            observed_bid,
            trade["managed_open_qty"],
            self.protection_deadline_ms,
        )
        self._advance_strategy_exit(execution_id)
        return True

    def _abandon_strategy_exit(self, trade: Mapping[str, Any], kind: str, reason: str) -> None:
        execution_id = str(trade["execution_id"])
        # Clearing the exit hands a degraded trade's inventory back to the
        # native stop, which _ensure_degraded_protection re-arms under a fresh
        # deadline.  While any inventory stays unprotected the guard retries
        # the exit once the backoff has passed.
        self.store.update_trade(execution_id, exit_state="", protection_deadline_ms=0)
        self._exit_retry_after_ms[execution_id] = self.clock_ms() + self.protection_deadline_ms
        if kind in self.PENALTY_EXIT_KINDS:
            self._settle_penalty_action(execution_id, succeeded=False, fully_closed=False, reason="exit_abandoned:" + reason)
        LOGGER.error(
            "bybit_strategy_exit_abandoned execution_id=%s symbol=%s kind=%s reason=%s"
            " action=%s retry_after_ms=%d",
            execution_id,
            trade["symbol"],
            kind,
            reason,
            "native_stop_reinstall" if self._is_degraded(trade) else "guard_retry",
            self.protection_deadline_ms,
        )

    @staticmethod
    def _exit_dependencies(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Orders that could still buy, lock or sell this trade's inventory."""

        return [
            row
            for row in rows
            if row["role"] in {"entry", "tp", "sl", "protective"}
            and row["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"}
        ]

    def _cancel_exit_dependency(self, trade: Mapping[str, Any], row: Mapping[str, Any], now: int) -> None:
        link = str(row["order_link_id"])
        if not self._refresh_allowed(f"cancel|{link}"):
            return
        outcome = self._cancel_row(trade, row)
        if (
            outcome == "not_found"
            and row["status"] == "Created"
            and now - int(row["updated_ms"]) > self.protection_deadline_ms
        ):
            # Bybit's own statement that no such order exists, for a submission
            # it never acknowledged, after any in-flight create could have
            # landed: that send never created an order.
            self.store.upsert_order(
                str(trade["execution_id"]),
                str(row["role"]),
                {**self._row_raw(row), "orderLinkId": link, "orderStatus": "NotFound"},
            )
            LOGGER.warning(
                "bybit_order_absent_on_exchange execution_id=%s order_link_id=%s role=%s"
                " action=marked_not_found",
                trade["execution_id"],
                link,
                row["role"],
            )

    def _unprotected_window_ms(self, trade: Mapping[str, Any], rows: list[dict[str, Any]], now: int) -> int:
        """Milliseconds the held inventory has been without verified protection."""

        since = int(trade.get("unprotected_since_ms") or 0)
        if since > 0:
            return max(0, now - since)
        ended = [
            int(row["updated_ms"])
            for row in rows
            if row["role"] in {"tp", "sl", "protective"}
            and row["status"] not in ACTIVE_ORDER_STATES | {"REST_ACK"}
        ]
        return max(0, now - max(ended)) if ended else 0

    def _advance_strategy_exit(self, execution_id: str) -> None:
        """Cancel every order that could touch the inventory, prove each one
        terminal from the exchange's own report, then sell what is held."""

        trade = self.store.trade(execution_id)
        if trade is None:
            return
        exit_state = str(trade.get("exit_state") or "")
        if not exit_state:
            return
        instrument = self.instruments.get(str(trade["symbol"]))
        if instrument is None:
            return
        kind, _, phase = exit_state.partition(":")
        tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        now = self.clock_ms()
        deadline = int(trade.get("protection_deadline_ms") or 0)
        rows = self.store.order_rows(execution_id)
        if phase == self.EXIT_CANCEL_PENDING:
            live = self._exit_dependencies(rows)
            if live:
                if deadline and now > deadline:
                    self._abandon_strategy_exit(trade, kind, "native_stop_cancel_unconfirmed")
                    return
                for row in live:
                    self._cancel_exit_dependency(trade, row, now)
                # A cancel request is not a cancellation: only the exchange's
                # own report of a terminal order releases the inventory.
                self._read_back_orders(trade, [str(row["order_link_id"]) for row in live])
                if self._exit_dependencies(self.store.order_rows(execution_id)):
                    return
            self._verify_protection(execution_id, streaming=True)
            trade = self.store.trade(execution_id)
            if trade is None:
                return
            managed = dec(trade["managed_open_qty"])
            if managed <= tolerance:
                self.store.update_trade(execution_id, exit_state="", protection_deadline_ms=0)
                if kind in self.PENALTY_EXIT_KINDS:
                    # The native protection sold the inventory first.
                    self._settle_penalty_action(
                        execution_id, succeeded=False, fully_closed=True, reason="position_closed_by_other_authority"
                    )
                return
            window = self._unprotected_window_ms(trade, self.store.order_rows(execution_id), self.clock_ms())
            sell_qty = managed
            if kind == self.EXIT_PENALTY_CUT:
                cut = dec((penalty.load_track(str(trade.get("penalty_json") or "{}")).get("action") or {}).get("cut_qty"))
                if cut <= 0:
                    self._abandon_strategy_exit(trade, kind, "penalty_cut_quantity_missing")
                    return
                sell_qty = min(cut, managed)
            try:
                self.sell_exit(execution_id, sell_qty, market=True, protective=True)
            except ExecutionAmbiguous:
                self.store.update_trade(
                    execution_id,
                    exit_state=f"{kind}:{self.EXIT_SELL_PENDING}",
                    unprotected_window_ms=window,
                )
                return
            except ExecutionRejected as exc:
                self._abandon_strategy_exit(trade, kind, str(exc))
                return
            self.store.update_trade(
                execution_id,
                exit_state=f"{kind}:{self.EXIT_SELL_PENDING}",
                unprotected_window_ms=window,
            )
            LOGGER.warning(
                "bybit_strategy_exit_sell_submitted execution_id=%s symbol=%s kind=%s qty=%s"
                " unprotected_window_ms=%d",
                execution_id,
                trade["symbol"],
                kind,
                sell_qty,
                window,
            )
            return
        if phase == self.EXIT_SELL_PENDING:
            exits = [row for row in rows if row["role"] == "exit"]
            if any(row["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"} for row in exits):
                return  # _refresh_trade_from_rest settles the IOC outcome
            if any(self._execution_gap(row, tolerance) for row in exits):
                return
            managed = dec(trade["managed_open_qty"])
            if kind == self.EXIT_PENALTY_CUT and managed > tolerance:
                action = penalty.load_track(str(trade.get("penalty_json") or "{}")).get("action") or {}
                target = dec(action.get("start_qty")) - dec(action.get("cut_qty"))
                if dec(action.get("cut_qty")) > 0 and managed <= target + tolerance:
                    # The planned cut is sold.  Clearing the exit hands the
                    # remainder to the native stop, which
                    # _ensure_degraded_protection arms in this same tick.
                    self.store.update_trade(execution_id, exit_state="", protection_deadline_ms=0)
                    self._settle_penalty_action(
                        execution_id,
                        succeeded=True,
                        fully_closed=False,
                        reason="exchange_fill_and_inventory_reduction_verified",
                    )
                    LOGGER.warning(
                        "bybit_penalty_cut_completed execution_id=%s symbol=%s start_qty=%s cut_qty=%s"
                        " remaining_qty=%s next=native_stop_for_remainder",
                        execution_id,
                        trade["symbol"],
                        action.get("start_qty"),
                        action.get("cut_qty"),
                        managed,
                    )
                    return
            if managed <= tolerance:
                if kind in self.PENALTY_EXIT_KINDS:
                    self._settle_penalty_action(
                        execution_id,
                        succeeded=True,
                        fully_closed=True,
                        reason="exchange_fill_and_inventory_reduction_verified",
                    )
                self.store.update_trade(execution_id, exit_state="", protection_deadline_ms=0)
                LOGGER.warning(
                    "bybit_strategy_exit_completed execution_id=%s symbol=%s kind=%s",
                    execution_id,
                    trade["symbol"],
                    kind,
                )
                return
            self._abandon_strategy_exit(trade, kind, "exit_incomplete_inventory_remaining")

    def _check_strategy_take_profit(self, execution_id: str) -> None:
        trade = self.store.trade(execution_id)
        if trade is None or not self._is_degraded(trade) or str(trade.get("exit_state") or ""):
            return
        if str(trade["protection_state"]) not in {"VERIFIED_NATIVE_SL_ONLY", self.UNPROTECTABLE_RESIDUAL}:
            return
        instrument = self.instruments.get(str(trade["symbol"]))
        if instrument is None:
            return
        managed = dec(trade["managed_open_qty"])
        if managed <= instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS:
            return
        # The public feed first, else the REST book on its own freshness clock:
        # a public-feed outage never leaves the strategy target unmanaged.
        quote = self._management_quote(str(trade["symbol"]))
        if quote is None:
            if self._refresh_allowed(f"tp_quote_log|{execution_id}", self.STALE_REFRESH_INTERVAL_MS):
                LOGGER.error(
                    "bybit_take_profit_quote_unavailable execution_id=%s symbol=%s"
                    " sources=public_ws,rest_orderbook",
                    execution_id,
                    trade["symbol"],
                )
            return
        target = dec(self._trade_request(trade).get("take_profit"))
        if target > 0 and quote[0] >= target and self._exit_sellable(trade, instrument, managed, quote[0]):
            self._begin_strategy_exit(trade, self.EXIT_TAKE_PROFIT, quote[0])

    def _protective_exit_permitted(self, reason: str) -> bool:
        return (
            not reason
            or reason in self.PROTECTIVE_EXIT_PERMITTED_REASONS
            or reason.startswith(self.PROTECTIVE_EXIT_PERMITTED_PREFIXES)
        )

    def _exit_sellable(
        self,
        trade: Mapping[str, Any],
        instrument: Instrument,
        managed: Decimal,
        bid: Decimal | None,
    ) -> bool:
        """Whether an exit sell of the held inventory is permitted and placeable."""

        execution_id = str(trade["execution_id"])
        reason = str(trade["ambiguity_reason"])
        if not self._protective_exit_permitted(reason):
            if self._log_once(f"exit_blocked|{execution_id}|{reason}"):
                LOGGER.critical(
                    "bybit_protective_exit_blocked execution_id=%s symbol=%s reason=%s"
                    " action=hold_until_reconciled",
                    execution_id,
                    trade["symbol"],
                    reason,
                )
            return False
        qty = _floor_to_step(managed, instrument.qty_step)
        if qty < instrument.min_qty or (bid is not None and bid > 0 and qty * bid < instrument.min_notional):
            if self._log_once(f"exit_unsellable|{execution_id}"):
                LOGGER.critical(
                    "bybit_protective_exit_unsellable execution_id=%s symbol=%s qty=%s bid=%s"
                    " min_qty=%s min_notional=%s action=hold_below_exchange_minimum",
                    execution_id,
                    trade["symbol"],
                    qty,
                    bid,
                    instrument.min_qty,
                    instrument.min_notional,
                )
            return False
        return True

    def _guard_unprotected_inventory(self, execution_id: str) -> None:
        """Bound how long, and how far through its stop, inventory stays unprotected.

        Software stop: the bid at or through the approved stop while no
        exchange-verified stop protects the inventory flattens it at market.
        Dwell: inventory without verified protection for longer than
        ``unprotected_max_ms`` is flattened instead of held.
        """

        trade = self.store.trade(execution_id)
        if trade is None:
            return
        instrument = self.instruments.get(str(trade["symbol"]))
        if instrument is None:
            return
        tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        managed = dec(trade["managed_open_qty"])
        state = str(trade["protection_state"])
        now = self.clock_ms()
        since = int(trade.get("unprotected_since_ms") or 0)
        exposed = (
            managed > tolerance
            and state not in self.PROTECTED_STATES
            # An exit whose verified stop is still live is still protected.
            and not (state.startswith("STRATEGY_") and dec(trade["protected_qty"]) + tolerance >= managed)
        )
        if exposed and since <= 0:
            since = now
            self.store.update_trade(execution_id, unprotected_since_ms=now)
            LOGGER.error(
                "bybit_inventory_unprotected execution_id=%s symbol=%s managed_qty=%s protected_qty=%s"
                " protection_state=%s dwell_limit_ms=%d",
                execution_id,
                trade["symbol"],
                managed,
                trade["protected_qty"],
                state,
                self.unprotected_max_ms,
            )
        elif not exposed and since > 0:
            self.store.update_trade(execution_id, unprotected_since_ms=0)
            LOGGER.warning(
                "bybit_inventory_protection_restored execution_id=%s symbol=%s unprotected_ms=%d"
                " protection_state=%s",
                execution_id,
                trade["symbol"],
                now - since,
                state,
            )
            since = 0
        if str(trade.get("exit_state") or "") or managed <= tolerance:
            return
        if not exposed and state != self.UNPROTECTABLE_RESIDUAL:
            return
        stop = dec(self._trade_request(trade).get("stop_loss"))
        quote = self._management_quote(str(trade["symbol"]))
        if quote is not None and stop > 0 and quote[0] <= stop:
            if self._exit_sellable(trade, instrument, managed, quote[0]) and self._begin_strategy_exit(
                trade, self.EXIT_SOFTWARE_STOP, quote[0]
            ):
                LOGGER.critical(
                    "bybit_software_stop_triggered execution_id=%s symbol=%s bid=%s stop=%s"
                    " quote_source=%s protection_state=%s",
                    execution_id,
                    trade["symbol"],
                    quote[0],
                    stop,
                    quote[2],
                    state,
                )
            return
        if exposed and self.unprotected_max_ms > 0 and now - since > self.unprotected_max_ms:
            bid = quote[0] if quote is not None else None
            if self._exit_sellable(trade, instrument, managed, bid) and self._begin_strategy_exit(
                trade, self.EXIT_UNPROTECTED_DWELL, bid or Decimal("0")
            ):
                LOGGER.critical(
                    "bybit_unprotected_dwell_exceeded execution_id=%s symbol=%s unprotected_ms=%d"
                    " limit_ms=%d protection_state=%s action=flatten",
                    execution_id,
                    trade["symbol"],
                    now - since,
                    self.unprotected_max_ms,
                    state,
                )

    # ------------------------------------------------------------------
    # Weak-trade management (bybit_spot/penalty.py).
    #
    # The evaluator is pure; this adapter owns the exchange side.  A reduction
    # runs through the same strategy-exit machine every other exit uses:
    # cancel every order that could touch the inventory, prove each terminal,
    # sell.  A partial cut sells only the planned quantity and clears the exit,
    # after which the remainder is protected by a native stop and the strategy
    # take profit.  An attached-TP/SL trade is switched to that shape before its
    # first reduction, because Bybit cannot re-attach TP/SL to held inventory.
    # ------------------------------------------------------------------

    def _settle_penalty_action(
        self, execution_id: str, *, succeeded: bool, fully_closed: bool, reason: str
    ) -> None:
        trade = self.store.trade(execution_id)
        if trade is None:
            return
        track = penalty.load_track(str(trade.get("penalty_json") or "{}"))
        if not penalty.action_pending(track):
            return
        now = self.clock_ms()
        action_id = str((track.get("action") or {}).get("action_id", ""))
        if succeeded:
            penalty.record_action_outcome(track, succeeded=True, fully_closed=fully_closed, reason=reason, now_ms=now)
        elif fully_closed:
            # Another authority (the native stop or take profit) closed it first.
            penalty.supersede_for_foreign_close(track, now)
        else:
            penalty.record_action_outcome(track, succeeded=False, fully_closed=False, reason=reason, now_ms=now)
        self.store.update_trade(
            execution_id,
            penalty_state=str(track["current_state"]),
            penalty_json=penalty.dump_track(track),
        )
        LOGGER.warning(
            "bybit_penalty_action_settled execution_id=%s symbol=%s action_id=%s lifecycle=%s"
            " reason=%s strikes=%s state=%s",
            execution_id,
            trade["symbol"],
            action_id,
            (track.get("action") or {}).get("lifecycle", ""),
            reason,
            track.get("strikes"),
            track.get("current_state"),
        )

    def _closed_bar_close(self, symbol: str, minutes: int) -> Decimal | None:
        """Close of the last closed Bybit kline, or ``None`` (not confirmed).

        The row must be closed by this clock and must be the newest closed
        bar; a stale or unreadable series never confirms a thesis breach.
        """

        if minutes not in penalty.KLINE_INTERVAL_MINUTES:
            return None
        interval_ms = minutes * 60_000
        now = self.clock_ms()
        key = (symbol, minutes)
        cached = self._closed_bars.get(key)
        if cached is not None and cached[0] + 2 * interval_ms > now:
            return cached[1]
        if not self._refresh_allowed(f"kline|{symbol}|{minutes}", self.CLOSED_BAR_REFRESH_MS):
            return None
        try:
            rows = self.rest.klines(symbol, interval=str(minutes), limit=3, timeout_sec=self.MANAGEMENT_QUOTE_TIMEOUT_SEC)
            closed = [
                (int(row[0]), dec(row[4]))
                for row in rows
                if len(row) > 4 and int(row[0]) + interval_ms + 1_000 <= now
            ]
        except (BybitAPIError, BybitDeadlineExceeded, OSError, ArithmeticError, TypeError, ValueError):
            return None
        if not closed:
            return None
        start, close = max(closed, key=lambda item: item[0])
        if close <= 0 or start + 2 * interval_ms + 5_000 < now:
            return None
        self._closed_bars[key] = (start, close)
        return close

    def _manage_penalty(self, execution_id: str) -> None:
        if not self.penalty_enabled:
            return
        trade = self.store.trade(execution_id)
        if trade is None or str(trade.get("exit_state") or ""):
            return
        if str(trade["protection_state"]) not in self.PENALTY_ELIGIBLE_PROTECTION_STATES:
            return
        if str(trade["ambiguity_reason"] or ""):
            return
        symbol = str(trade["symbol"])
        instrument = self.instruments.get(symbol)
        if instrument is None:
            return
        tolerance = instrument.qty_step * self.PROTECTION_TOLERANCE_STEPS
        managed = dec(trade["managed_open_qty"])
        if managed <= tolerance:
            return
        rows = self.store.order_rows(execution_id)
        if any(row["role"] == "entry" and row["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"} for row in rows):
            return  # the position is not final yet
        if any(self._execution_gap(row, tolerance) for row in rows):
            return
        if not self._refresh_allowed(f"penalty|{execution_id}", self.PENALTY_EVALUATION_INTERVAL_MS):
            return
        request = self._trade_request(trade)
        try:
            policy = penalty.parse_management(request)
        except penalty.ManagementContractError as exc:
            if self._log_once(f"penalty_policy|{execution_id}"):
                LOGGER.error(
                    "bybit_penalty_policy_invalid execution_id=%s symbol=%s reason=%s action=management_skipped",
                    execution_id,
                    symbol,
                    exc,
                )
            return
        entry = dec(trade["average_fill_price"])
        stop = dec(request.get("stop_loss"))
        buy_times = [
            int(fill["exec_time_ms"])
            for fill in self.store.trade_fills(execution_id)
            if fill["side"] == "Buy" and int(fill["exec_time_ms"]) > 0
        ]
        if entry <= 0 or stop <= 0 or entry <= stop or not buy_times:
            if self._log_once(f"penalty_geometry|{execution_id}"):
                LOGGER.error(
                    "bybit_penalty_geometry_invalid execution_id=%s symbol=%s entry=%s stop=%s entry_fills=%d"
                    " action=management_skipped",
                    execution_id,
                    symbol,
                    entry,
                    stop,
                    len(buy_times),
                )
            return
        quote = self._management_quote(symbol)
        if quote is None:
            return
        bid, ask = quote[0], quote[1]
        now = self.clock_ms()
        before = str(trade.get("penalty_json") or "{}")
        evaluation = penalty.evaluate(
            penalty.load_track(before),
            policy,
            penalty.Observation(bid=bid, ask=ask, entry=entry, stop=stop, opened_ms=min(buy_times), now_ms=now),
            closed_bar_close=lambda minutes: self._closed_bar_close(symbol, minutes),
        )
        track = evaluation.track
        previous_state = str(penalty.load_track(before).get("current_state"))
        if evaluation.desired_state != previous_state:
            LOGGER.warning(
                "bybit_penalty_transition execution_id=%s symbol=%s from=%s to=%s reason=%s bid=%s cur_r=%s"
                " mfe_r=%s mae_r=%s thesis_raw=%s thesis_confirmed=%s confirmation_mode=%s policy_source=%s",
                execution_id,
                symbol,
                previous_state,
                evaluation.desired_state,
                track.get("transition_reason"),
                bid,
                evaluation.current_r.quantize(Decimal("0.0001")),
                track.get("mfe_r"),
                track.get("mae_r"),
                "true" if evaluation.thesis_raw else "false",
                "true" if evaluation.thesis_confirmed else "false",
                policy.confirmation_mode,
                policy.source,
            )
        decision = penalty.submission_decision(track, policy, now)
        fields: dict[str, Any] = {}
        kind = ""
        plan: penalty.CutPlan | None = None
        if decision == penalty.TERMINAL:
            LOGGER.critical(
                "bybit_penalty_action_terminal execution_id=%s symbol=%s action_id=%s retries=%s"
                " action=original_protection_retained",
                execution_id,
                symbol,
                track["action"].get("action_id"),
                track["action"].get("retry_count"),
            )
        elif decision == penalty.SUBMIT and now >= self._exit_retry_after_ms.get(execution_id, 0):
            action = track["action"]
            plan = penalty.plan_cut(
                requested_action=str(action.get("requested_action")),
                fraction=dec(action.get("requested_cut_fraction")),
                managed=managed,
                qty_step=instrument.qty_step,
                min_qty=instrument.min_qty,
                min_notional=instrument.min_notional,
                bid=bid,
                stop=stop,
            )
            if plan.quantity >= instrument.min_qty and plan.quantity * bid >= instrument.min_notional and self._exit_sellable(
                trade, instrument, plan.quantity, bid
            ):
                penalty.begin_submission(track, plan, start_qty=managed, policy=policy, now_ms=now)
                kind = self.EXIT_PENALTY_EXIT if plan.full else self.EXIT_PENALTY_CUT
                if not self._is_degraded(trade):
                    fields["protection_mode"] = self.PROTECTION_MODE_DEGRADED
                    fields["take_profit_mode"] = self.TAKE_PROFIT_STRATEGY
            else:
                plan = None
                if self._log_once(f"penalty_unsellable|{execution_id}|{action.get('action_id')}"):
                    LOGGER.error(
                        "bybit_penalty_action_unsellable execution_id=%s symbol=%s action_id=%s managed_qty=%s"
                        " bid=%s min_qty=%s min_notional=%s action=original_protection_retained",
                        execution_id,
                        symbol,
                        action.get("action_id"),
                        managed,
                        bid,
                        instrument.min_qty,
                        instrument.min_notional,
                    )
        after = penalty.dump_track(track)
        if after != before or fields:
            self.store.update_trade(
                execution_id,
                penalty_state=str(track["current_state"]),
                penalty_json=after,
                **fields,
            )
        if not kind or plan is None:
            return
        if fields:
            LOGGER.warning(
                "bybit_penalty_protection_mode_switched execution_id=%s symbol=%s from=%s to=%s"
                " take_profit=strategy_managed reason=attached_tpsl_cannot_be_reattached_to_held_inventory",
                execution_id,
                symbol,
                trade.get("protection_mode"),
                self.PROTECTION_MODE_DEGRADED,
            )
        action = track["action"]
        LOGGER.warning(
            "bybit_penalty_action_started execution_id=%s symbol=%s action_id=%s requested=%s submitted=%s"
            " cut_fraction=%s start_qty=%s cut_qty=%s adjustment=%s reason=%s strikes=%s attempt=%s bid=%s",
            execution_id,
            symbol,
            action.get("action_id"),
            action.get("requested_action"),
            plan.requested_action,
            action.get("requested_cut_fraction"),
            managed,
            plan.quantity,
            plan.adjustment or "-",
            action.get("reason"),
            track.get("strikes"),
            action.get("retry_count"),
            bid,
        )
        refreshed = self.store.trade(execution_id)
        if refreshed is None or not self._begin_strategy_exit(refreshed, kind, bid):
            self._settle_penalty_action(
                execution_id, succeeded=False, fully_closed=False, reason="strategy_exit_not_started"
            )

    def maintain(self) -> dict[str, Any]:
        """Main-thread duties: poll, arm, read back, exit, verify, guard, manage."""

        summary: dict[str, Any] = {
            "degraded_trades": 0,
            "guarded_trades": 0,
            "penalty_trades": 0,
            "errors": 0,
            "reconcile_requested": False,
            "outcomes_published": 0,
        }
        if not self.private_connected:
            return summary
        for trade in self.store.open_trades():
            execution_id = str(trade["execution_id"])
            degraded = self._is_degraded(trade)
            exiting = bool(str(trade.get("exit_state") or ""))
            managed_positive = dec(trade["managed_open_qty"]) > 0
            penalty_due = (
                self.penalty_enabled
                and managed_positive
                and str(trade["protection_state"]) in self.PENALTY_ELIGIBLE_PROTECTION_STATES
            )
            if penalty_due:
                summary["penalty_trades"] += 1
            if degraded:
                summary["degraded_trades"] += 1
            elif (
                exiting
                or int(trade.get("unprotected_since_ms") or 0) > 0
                or (managed_positive and str(trade["protection_state"]) not in self.PROTECTED_STATES)
            ):
                # An attached-protection trade needs main-thread duties only
                # while it is exiting or holds inventory without protection.
                summary["guarded_trades"] += 1
            elif not penalty_due:
                continue
            try:
                if degraded or exiting:
                    self._refresh_trade_from_rest(trade)
                self._advance_strategy_exit(execution_id)
                if degraded:
                    self._ensure_degraded_protection(execution_id)
                    self._check_strategy_take_profit(execution_id)
                self._verify_protection(execution_id, streaming=True)
                self._guard_unprotected_inventory(execution_id)
                self._manage_penalty(execution_id)
            except (
                BybitAPIError,
                BybitDeadlineExceeded,
                OSError,
                ExecutionRejected,
                SpotAccountError,
                ValueError,
            ) as exc:
                summary["errors"] += 1
                LOGGER.error(
                    "bybit_protection_maintenance_failed execution_id=%s error=%s",
                    execution_id,
                    type(exc).__name__,
                )
        if (summary["degraded_trades"] or summary["guarded_trades"]) and not self.reconciliation_complete:
            now = self.clock_ms()
            if now - self._last_reconcile_request_ms >= self.RECONCILE_REQUEST_INTERVAL_MS:
                self._last_reconcile_request_ms = now
                summary["reconcile_requested"] = True
        now = self.clock_ms()
        if now - self._last_outcome_sweep_ms >= self.OUTCOME_SWEEP_INTERVAL_MS:
            self._last_outcome_sweep_ms = now
            summary["outcomes_published"] = self.publish_pending_outcomes()
        return summary

    def _cancel_sibling(self, execution_id: str, filled_role: str) -> None:
        sibling = "sl" if filled_role == "tp" else "tp"
        for row in self.store.order_rows(execution_id):
            if row["role"] != sibling or row["status"] not in ACTIVE_ORDER_STATES:
                continue
            trade = self.store.trade(execution_id)
            if trade is None:
                return
            accepted = self._request_cancel_protection_row(trade, row)
            # A failed request is intentionally indistinguishable from an
            # accepted-but-delayed cancellation until WS/REST reconciliation.
            if not accepted:
                self.store.block_trade(execution_id, "sibling_cancel_ambiguous")

    def cancel(self, execution_id: str) -> dict[str, Any]:
        trade = self.store.trade(execution_id)
        if trade is None:
            raise ExecutionRejected("trade_identity_unknown")
        if not self.private_connected or not self.reconciliation_complete:
            raise ExecutionRejected("cancel_requires_reconciled_private_execution_state")
        try:
            response = self.rest.cancel_spot_order(
                {
                    "category": "spot",
                    "symbol": trade["symbol"],
                    "orderId": trade["entry_order_id"] or None,
                    "orderLinkId": trade["entry_order_link"] if not trade["entry_order_id"] else None,
                    "orderFilter": "Order",
                }
            )
        except (BybitDeadlineExceeded, OSError) as exc:
            self.store.block_trade(execution_id, "cancel_submission_ambiguous")
            self.reconciliation_complete = False
            self.reconciliation_reason = "cancel_submission_ambiguous"
            raise ExecutionAmbiguous("cancel_submission_ambiguous_reconciliation_required") from exc
        except BybitAPIError as exc:
            if exc.retryable:
                self.store.block_trade(execution_id, "cancel_submission_ambiguous")
                self.reconciliation_complete = False
                self.reconciliation_reason = "cancel_submission_ambiguous"
                raise ExecutionAmbiguous("cancel_submission_ambiguous_reconciliation_required") from exc
            raise ExecutionRejected(f"bybit_cancel_rejected:{exc.code}") from exc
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
            if row["role"] in {"tp", "sl", "protective"} and row["status"] in ACTIVE_ORDER_STATES
        ]
        if not active:
            raise ExecutionRejected("protective_order_identity_unavailable")
        requested = 0
        for row in active:
            self.rest.cancel_spot_order({
                "category": "spot",
                "symbol": trade["symbol"],
                "orderId": row["order_id"] or None,
                "orderLinkId": row["order_link_id"] if not row["order_id"] else None,
                "orderFilter": self._protection_order_filter(row),
            })
            requested += 1
        self.store.update_trade(execution_id, protection_state="CANCEL_PENDING")
        return requested

    def replace_limit(self, execution_id: str, *, price: Decimal, quantity: Decimal | None = None) -> dict[str, Any]:
        trade = self.store.trade(execution_id)
        if trade is None or trade["order_type"] != "LIMIT":
            raise ExecutionRejected("replace_requires_known_limit_entry")
        if not self.private_connected or not self.reconciliation_complete or self.store.has_ambiguity():
            raise ExecutionRejected("replace_requires_reconciled_private_execution_state")
        instrument = self.instruments.get(str(trade["symbol"]))
        if instrument is None:
            raise ExecutionRejected("replace_instrument_metadata_missing")
        if dec(trade["filled_qty"]) > 0:
            raise ExecutionRejected("partially_filled_entry_replace_forbidden")
        if price <= 0 or price % instrument.tick_size:
            raise ExecutionRejected("replace_price_tick_invalid")
        request = json.loads(str(trade["request_json"]))
        if not (dec(request.get("stop_loss")) < price < dec(request.get("take_profit"))):
            raise ExecutionRejected("replace_breaks_protection_geometry")
        payload: dict[str, Any] = {
            "category": "spot",
            "symbol": trade["symbol"],
            "orderId": trade["entry_order_id"] or None,
            "orderLinkId": trade["entry_order_link"] if not trade["entry_order_id"] else None,
            "price": str(price),
        }
        if quantity is not None:
            if quantity % instrument.qty_step or quantity < instrument.min_qty:
                raise ExecutionRejected("replace_quantity_step_or_minimum_invalid")
            if quantity > dec(trade["requested_qty"]) or quantity > instrument.max_limit_qty:
                raise ExecutionRejected("replace_quantity_increase_forbidden")
            if quantity * price < instrument.min_notional:
                raise ExecutionRejected("replace_notional_below_minimum")
            payload["qty"] = str(quantity)
        try:
            return self.rest.amend_spot_order(payload)
        except (BybitDeadlineExceeded, OSError) as exc:
            self.store.block_trade(execution_id, "replace_submission_ambiguous")
            self.reconciliation_complete = False
            self.reconciliation_reason = "replace_submission_ambiguous"
            raise ExecutionAmbiguous("replace_submission_ambiguous_reconciliation_required") from exc
        except BybitAPIError as exc:
            if exc.retryable:
                self.store.block_trade(execution_id, "replace_submission_ambiguous")
                self.reconciliation_complete = False
                self.reconciliation_reason = "replace_submission_ambiguous"
                raise ExecutionAmbiguous("replace_submission_ambiguous_reconciliation_required") from exc
            raise ExecutionRejected(f"bybit_replace_rejected:{exc.code}") from exc

    def _sell_ambiguity_blocker(self, trade: Mapping[str, Any], *, protective: bool) -> str:
        """The ambiguity that forbids this sell, or ``""``.

        An ordinary sell needs a ledger with no ambiguity but this trade's own
        protection shortfall.  A protective exit -- flattening inventory whose
        protection failed -- may also proceed under this trade's own
        protection-family reasons, and is not held hostage by another trade's
        ambiguity on a different base asset.  Anything that leaves the held
        quantity itself unproven still forbids it.
        """

        execution_id = str(trade["execution_id"])
        base = str(trade["base_coin"]).upper()
        for row in self.store.ambiguous_trades():
            reason = str(row["ambiguity_reason"])
            if str(row["execution_id"]) == execution_id:
                if reason in self.PROTECTION_ONLY_AMBIGUITY_REASONS:
                    continue
                if protective and self._protective_exit_permitted(reason):
                    continue
                return reason or "ambiguous_state"
            if not protective:
                return reason or "ambiguous_state"
            if self._protective_exit_permitted(reason) or str(row["base_coin"]).upper() != base:
                continue
            return reason or "ambiguous_state"
        return ""

    def sell_exit(
        self,
        execution_id: str,
        quantity: Decimal,
        *,
        market: bool = True,
        price: Decimal | None = None,
        protective: bool = False,
    ) -> dict[str, Any]:
        trade = self.store.trade(execution_id)
        if trade is None:
            raise ExecutionRejected("trade_identity_unknown")
        managed_before = dec(trade["managed_open_qty"])
        if managed_before <= 0:
            raise ExecutionRejected("sell_exceeds_strategy_inventory")
        if not self.private_connected or not self.account.reconciled:
            raise ExecutionRejected("sell_requires_live_private_account_authority")
        if self._sell_ambiguity_blocker(trade, protective=protective):
            raise ExecutionRejected("sell_requires_unambiguous_execution_state")
        instrument = self.instruments[str(trade["symbol"])]
        active_dependencies = [
            row
            for row in self.store.order_rows(execution_id)
            if row["role"] in {"entry", "tp", "sl", "protective"}
            and row["status"] in ACTIVE_ORDER_STATES
        ]
        if active_dependencies:
            raise ExecutionRejected("sell_requires_entry_and_native_protection_cancel_confirmation")
        exit_identity = f"{execution_id}|{managed_before}|{quantity}|{market}|{price or ''}"
        exit_rows = {
            str(row["order_link_id"]): row
            for row in self.store.order_rows(execution_id)
            if row["role"] == "exit"
        }
        attempt = 0
        while True:
            link = _order_link("x", exit_identity if attempt == 0 else f"{exit_identity}|{attempt}")
            existing_exit = exit_rows.get(link)
            if (
                existing_exit is None
                or existing_exit["status"] in ACTIVE_ORDER_STATES | {"REST_ACK"}
                or dec(existing_exit["cum_exec_qty"]) > 0
            ):
                break
            # A refused or unfilled attempt sold nothing; it may never block
            # the next attempt at the same inventory.
            attempt += 1
        if existing_exit is not None:
            return {
                "retCode": 0,
                "result": {
                    "orderId": existing_exit["order_id"],
                    "orderLinkId": link,
                    "orderStatus": existing_exit["status"],
                },
                "idempotentReplay": True,
            }
        try:
            qty = self.account.validate_sell(instrument, quantity)
        except SpotAccountError as exc:
            raise ExecutionRejected(str(exc)) from exc
        if not market:
            if price is None or price <= 0 or price % instrument.tick_size:
                raise ExecutionRejected("limit_sell_price_tick_invalid")
            if qty * price < instrument.min_notional:
                raise ExecutionRejected("limit_sell_notional_below_minimum")
        payload: dict[str, Any] = {
            "category": "spot",
            "symbol": instrument.symbol,
            "isLeverage": 0,
            "side": "Sell",
            "orderType": "Market" if market else "Limit",
            "qty": str(qty),
            "marketUnit": "baseCoin" if market else None,
            "price": str(price) if not market and price is not None else None,
            "timeInForce": "IOC" if market else "GTC",
            "orderLinkId": link,
            "orderFilter": "Order",
        }
        self.store.upsert_order(
            execution_id,
            "exit",
            {
                "orderLinkId": link,
                "orderId": "",
                "side": "Sell",
                "orderStatus": "Created",
                "qty": str(qty),
                "cumExecQty": "0",
                "price": str(price) if price is not None else "0",
            },
        )
        try:
            response = self._place_order(payload)
        except (BybitDeadlineExceeded, OSError) as exc:
            self.store.block_trade(execution_id, "sell_submission_ambiguous")
            self.reconciliation_complete = False
            self.reconciliation_reason = "sell_submission_ambiguous"
            raise ExecutionAmbiguous("sell_submission_ambiguous_reconciliation_required") from exc
        except BybitAPIError as exc:
            if exc.code in self.DUPLICATE_REQUEST_CODES or exc.retryable:
                self.store.block_trade(execution_id, "sell_submission_ambiguous")
                self.reconciliation_complete = False
                self.reconciliation_reason = "sell_submission_ambiguous"
                raise ExecutionAmbiguous("sell_submission_ambiguous_reconciliation_required") from exc
            self.store.upsert_order(
                execution_id,
                "exit",
                {"orderLinkId": link, "orderId": "", "side": "Sell", "orderStatus": "Rejected", "qty": str(qty)},
            )
            raise ExecutionRejected(f"bybit_sell_rejected:{exc.code}") from exc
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
                "price": str(price) if price is not None else "0",
            },
        )
        return response

    @classmethod
    def _resolve_reconcile_min_lookback_ms(cls, requested: int | None) -> int:
        """Clamp and announce the lookback floor; never silently accept it.

        Floor 60 s: below one minute the window cannot contain an order placed
        moments before a crash, which is the whole reason the floor exists.
        Ceiling is Bybit's own 7-day history limit -- asking for more than the
        exchange will return would be a lie about coverage.
        """

        if requested is None:
            return cls.RECONCILE_MIN_LOOKBACK_MS
        value = int(requested)
        clamped = max(60_000, min(value, cls.RECONCILE_MAX_LOOKBACK_MS))
        if clamped != value:
            LOGGER.warning(
                "bybit_reconcile_lookback_clamped requested_ms=%d applied_ms=%d"
                " floor_ms=60000 ceiling_ms=%d",
                value,
                clamped,
                cls.RECONCILE_MAX_LOOKBACK_MS,
            )
        if clamped < cls.RECONCILE_MIN_LOOKBACK_MS:
            LOGGER.warning(
                "bybit_reconcile_lookback_below_default applied_ms=%d default_ms=%d"
                " consequence=a_restart_later_than_this_window_cannot_see_an_order"
                "_it_placed_before_the_crash_and_may_place_it_again",
                clamped,
                cls.RECONCILE_MIN_LOOKBACK_MS,
            )
        return clamped

    def _reconcile_history_start_ms(self, now: int) -> int:
        """History from the earliest open trade (never under the floor, never over 7 days).

        Every identity-bound row of an open trade is at least as young as the
        trade itself; older history can only hold closed or foreign activity.
        """

        created = [int(trade["created_ms"]) for trade in self.store.open_trades()]
        earliest = min(created) - 60_000 if created else now
        return max(
            now - self.RECONCILE_MAX_LOOKBACK_MS,
            min(earliest, now - self.reconcile_min_lookback_ms),
        )

    def reconcile(self) -> dict[str, Any]:
        self.reconciliation_complete = False
        self.reconciliation_reason = "reconciliation_running"
        wallet = self.rest.wallet_balance()
        self.account.update_wallet(wallet)
        listed = self.rest.open_orders()
        listed_ids = {str(row.get("orderId", "")) for row in listed if str(row.get("orderId", ""))}
        # Native Spot TP/SL rows are requested explicitly too: the UTA default
        # listing includes them, and the explicit filter keeps degraded stops
        # visible whatever the account's listing default.
        for row in self.rest.open_orders(order_filter="tpslOrder"):
            order_id = str(row.get("orderId", ""))
            if order_id and order_id in listed_ids:
                continue
            listed.append(row)
            if order_id:
                listed_ids.add(order_id)
        start_ms = self._reconcile_history_start_ms(self.clock_ms())
        history = self.rest.order_history(start_ms=start_ms)
        orphaned: list[str] = []
        # Identities the operator examined and disowned.  Read once per pass so
        # a withdrawal takes effect on the next reconciliation, not mid-loop.
        acknowledged_identities = self.store.acknowledged_orphan_identities()
        acknowledged_seen: list[str] = []
        observed_links: set[str] = set()
        foreign_orders: set[str] = set()
        foreign_executions = 0
        # Rebuilt from this authoritative listing: a foreign order absent from
        # the open listing no longer locks anything, whatever an event said.
        self._foreign_active_sells.clear()
        for source, raw in [("open", row) for row in listed] + [("history", row) for row in history]:
            link = str(raw.get("orderLinkId", ""))
            order_id = str(raw.get("orderId", ""))
            parent = str(raw.get("parentOrderLinkId", ""))
            matched = self.store.trade_for_order(link, order_id)
            if matched is None and parent:
                matched = self.store.trade_for_order(parent)
            if matched is None:
                matched = self._adopt_attached_protection(raw)
            if matched is None:
                if self._is_strategy_identity(link, parent):
                    identity = link or order_id
                    if identity not in acknowledged_identities:
                        orphaned.append(identity)
                        continue
                    # Disowned by the operator: it stops being an orphan, but it
                    # is not adopted either.  It falls through to the foreign
                    # path below so an acknowledged live SELL can still block by
                    # encroaching on inventory the strategy owns.
                    acknowledged_seen.append(identity)
                # It blocks only through encroachment, judged after replay.
                key = order_id or link
                if key and key not in foreign_orders:
                    foreign_orders.add(key)
                    if source == "open" or order_id not in listed_ids:
                        self._note_foreign_order(raw)
                continue
            if link:
                observed_links.add(link)
            if parent:
                observed_links.add(parent)
            self.on_order(raw)
        for raw in self.rest.executions(start_ms=start_ms):
            exec_id = str(raw.get("execId", ""))
            if exec_id and self.store.execution_exists(exec_id):
                continue
            if self.on_execution(raw):
                continue
            if self._is_strategy_identity(str(raw.get("orderLinkId", ""))):
                identity = "execution:" + (exec_id or "missing_id")
                if identity not in acknowledged_identities:
                    orphaned.append(identity)
                else:
                    acknowledged_seen.append(identity)
                    foreign_executions += 1
            else:
                foreign_executions += 1
        # Executions can legitimately resolve a pre-restart wallet shortfall
        # (for example a TP filled while the process was down). Re-evaluate the
        # same authoritative wallet only after replaying identity-bound fills.
        self.account.update_wallet(wallet)
        encroachment = self._foreign_encroachment()
        foreign_activity = {
            "orders": len(foreign_orders),
            "executions": foreign_executions,
            "active_foreign_sells": len(self._foreign_active_sells),
            "acknowledged_orphans": len(acknowledged_seen),
        }
        if acknowledged_seen:
            LOGGER.warning(
                "bybit_acknowledged_orphans_skipped count=%d identities=%s"
                " note=operator_disowned_these_identities_they_no_longer_block",
                len(acknowledged_seen),
                ",".join(sorted(acknowledged_seen)),
            )
        if foreign_orders or foreign_executions:
            LOGGER.info(
                "bybit_foreign_activity_observed orders=%d executions=%d active_foreign_sells=%d"
                " encroached_bases=%s blocking=%s",
                len(foreign_orders),
                foreign_executions,
                len(self._foreign_active_sells),
                ",".join(encroachment) or "none",
                "true" if encroachment else "false",
            )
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
            degraded = self._is_degraded(trade)
            for row in rows:
                if row["status"] not in ACTIVE_ORDER_STATES | {"REST_ACK"}:
                    continue
                if degraded and row["role"] == "sl" and row["status"] == "Created":
                    # An unproven stop submission is settled by read-back or an
                    # idempotent resend of its deterministic link, never guessed.
                    continue
                linked = str(row["order_link_id"]) in observed_links
                parent_linked = bool(row["parent_order_link_id"]) and str(
                    row["parent_order_link_id"]
                ) in observed_links
                if linked or parent_linked:
                    continue
                identity = f"{trade['execution_id']}:{row['role']}"
                self.store.block_trade(
                    str(trade["execution_id"]),
                    f"identity_bound_{row['role']}_order_missing",
                )
                if identity not in missing_orders:
                    missing_orders.append(identity)
            for role in ("tp", "sl", "protective"):
                if degraded and role == "sl":
                    # Degraded stops are quantity tranches; verification bounds
                    # their summed quantity by the held inventory instead.
                    continue
                allowed = self._attached_protection_allowance(trade) if role == "protective" else 1
                if sum(1 for row in rows if row["role"] == role and row["status"] in ACTIVE_ORDER_STATES) > allowed:
                    duplicates.append(f"{trade['execution_id']}:{role}")
            if degraded:
                self._ensure_degraded_protection(str(trade["execution_id"]))
            if not self.verify_protection(str(trade["execution_id"])):
                unprotected.append(str(trade["execution_id"]))
        if (
            orphaned
            or encroachment
            or duplicates
            or unprotected
            or missing_orders
            or self.store.has_ambiguity()
            or not self.account.reconciled
        ):
            reason_parts = []
            if orphaned:
                reason_parts.append("orphan_orders")
            if encroachment:
                reason_parts.append("foreign_inventory_encroachment")
            if duplicates:
                reason_parts.append("duplicate_protection")
            if unprotected:
                reason_parts.append("unprotected_inventory")
            if missing_orders:
                reason_parts.append("missing_identity_bound_orders")
            if self.store.has_ambiguity() and not reason_parts:
                reason_parts.append("ambiguous_state")
            if not self.account.reconciled:
                reason_parts.append(self.account.block_reason or "account_not_reconciled")
            self.reconciliation_reason = "+".join(reason_parts)
            return {
                "complete": False,
                "reason": self.reconciliation_reason,
                "orphaned": orphaned,
                "duplicates": duplicates,
                "unprotected": unprotected,
                "missing_orders": missing_orders,
                "encroachment": encroachment,
                "foreign_activity": foreign_activity,
                "acknowledged": sorted(acknowledged_seen),
            }
        # A complete authoritative replay re-proves every identity-bound row and
        # resolves every event-order transient and prior live-state poison.
        resolved = self.private_connected
        self.reconciliation_complete = resolved
        self.reconciliation_reason = "" if resolved else "private_websocket_not_connected"
        if resolved:
            self._transient_event_reasons.clear()
            self._reconciliation_required_reasons.clear()
        return {
            "complete": resolved,
            "reason": self.reconciliation_reason,
            "foreign_activity": foreign_activity,
            "acknowledged": sorted(acknowledged_seen),
        }
