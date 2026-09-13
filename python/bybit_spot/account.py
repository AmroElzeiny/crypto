from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Mapping

from .cost import (
    IMPACT_NOT_REQUESTED,
    IMPACT_ORDERBOOK,
    ExpectedTradeCost,
    FeeRates,
    expected_trade_cost,
)
from .models import Balance, Instrument, dec
from .state import BybitStateStore


LOGGER = logging.getLogger("po3.bybit")

ZERO = Decimal("0")
ONE = Decimal("1")
_RATIO_Q = Decimal("0.00000001")

SIZING_SCHEMA_VERSION = "20260912_bybit_spot_buy_sizing_v1"
#: The constraint that bound a BUY's final quantity (before step flooring).
SIZING_MODE_RISK = "risk"
SIZING_MODE_BALANCE_FALLBACK = "balance_fallback"
SIZING_MODE_MAX_QTY_CAP = "max_qty_cap"


class SpotAccountError(RuntimeError):
    pass


def _ratio(value: Decimal) -> Decimal:
    try:
        return value.quantize(_RATIO_Q)
    except (InvalidOperation, ValueError):
        return value


@dataclass(frozen=True)
class BuySizing:
    """One sized Spot BUY and the expected cost it was sized against.

    ``actual_risk_quote`` is the worst planned loss of the final quantity --
    price risk to the stop plus the whole expected round-trip cost -- so it is
    directly comparable with ``requested_risk_quote`` and never exceeds it.
    """

    quantity: Decimal
    sizing_mode: str
    requested_risk_quote: Decimal
    actual_risk_quote: Decimal
    available_quote: Decimal
    qty_by_risk: Decimal
    qty_by_funds: Decimal
    max_qty: Decimal
    balance_shortfall: bool
    balance_fallback_pct: Decimal
    max_total_cost_r: Decimal
    expected_cost: ExpectedTradeCost

    def as_row(self) -> dict[str, Any]:
        """Flat row persisted as the trade's ``expected_cost_json``."""

        row = self.expected_cost.as_row()
        row.update(
            {
                "sizing_schema_version": SIZING_SCHEMA_VERSION,
                "quantity": str(self.quantity),
                "sizing_mode": self.sizing_mode,
                "requested_risk_quote": str(_ratio(self.requested_risk_quote)),
                "actual_risk_quote": str(_ratio(self.actual_risk_quote)),
                "available_quote": str(self.available_quote),
                "qty_by_risk": str(_ratio(self.qty_by_risk)),
                "qty_by_funds": str(_ratio(self.qty_by_funds)),
                "max_qty": str(self.max_qty),
                "balance_shortfall": self.balance_shortfall,
                "balance_fallback_pct": str(self.balance_fallback_pct),
                "max_total_cost_r": str(self.max_total_cost_r),
                "per_base_cost": str(_ratio(self.expected_cost.per_base_cost)),
                "per_base_loss": str(_ratio(self.expected_cost.per_base_loss)),
            }
        )
        return row


class BybitSpotAccount:
    """Bybit wallet view plus identity-bound strategy inventory."""

    def __init__(self, store: BybitStateStore, *, quote: str = "USDT") -> None:
        self.store = store
        self.quote = quote.upper()
        self.balances: dict[str, Balance] = {}
        self.reconciled = False
        self.block_reason = "not_reconciled"

    def update_wallet(self, wallet: Mapping[str, Any]) -> None:
        raw_coins = wallet.get("coin")
        if not isinstance(raw_coins, list):
            raise SpotAccountError("wallet_coin_list_missing")
        balances: dict[str, Balance] = {}
        borrowed_coins: list[str] = []
        for raw in raw_coins:
            if not isinstance(raw, Mapping):
                continue
            coin = str(raw.get("coin", "")).upper()
            if not coin:
                continue
            borrowed = max(dec(raw.get("borrowAmount")), dec(raw.get("spotBorrow")))
            wallet_amount = dec(raw.get("walletBalance"))
            locked_amount = dec(raw.get("locked"))
            if wallet_amount < 0 or locked_amount < 0 or borrowed < 0:
                raise SpotAccountError(f"wallet_amount_invalid:{coin}")
            balance = Balance(
                coin=coin,
                wallet=wallet_amount,
                locked=locked_amount,
                borrowed=borrowed,
            )
            balances[coin] = balance
            if borrowed > 0:
                borrowed_coins.append(coin)
        self.balances = balances
        if borrowed_coins:
            self.reconciled = False
            self.block_reason = "borrowed_assets_present:" + ",".join(sorted(borrowed_coins))
            return
        managed_by_identity: dict[tuple[str, str], Decimal] = {}
        symbol_base: dict[str, str] = {}
        for row in self.store.managed_inventory_rows():
            symbol = str(row["symbol"])
            base = str(row["base_coin"]).upper()
            if not base:
                self.reconciled = False
                self.block_reason = f"managed_base_identity_missing:{symbol}"
                return
            if symbol in symbol_base and symbol_base[symbol] != base:
                self.reconciled = False
                self.block_reason = f"managed_base_identity_conflict:{symbol}"
                return
            symbol_base[symbol] = base
            key = (symbol, base)
            managed_by_identity[key] = managed_by_identity.get(key, Decimal("0")) + dec(row["managed_open_qty"])
        managed_by_base: dict[str, Decimal] = {}
        symbols_by_base: dict[str, list[str]] = {}
        for (symbol, base), managed in managed_by_identity.items():
            managed_by_base[base] = managed_by_base.get(base, Decimal("0")) + managed
            symbols_by_base.setdefault(base, []).append(symbol)
        for base, managed in managed_by_base.items():
            wallet_qty = balances.get(base, Balance(base, Decimal("0"), Decimal("0"), Decimal("0"))).wallet
            if wallet_qty < managed:
                self.reconciled = False
                self.block_reason = (
                    "wallet_below_managed_inventory:"
                    + ",".join(sorted(symbols_by_base[base]))
                )
                return
        self.reconciled = True
        self.block_reason = ""

    def available_quote_balance(self) -> Decimal:
        balance = self.balances.get(
            self.quote, Balance(self.quote, Decimal("0"), Decimal("0"), Decimal("0"))
        )
        # Immediately after REST acceptance, the private wallet event may lag.
        # Use the larger of Bybit's lock and the identity-bound local reservation,
        # avoiding both overspend and double subtraction.
        reserved = max(balance.locked, self.store.reserved_quote_notional(self.quote))
        return max(Decimal("0"), balance.wallet - balance.borrowed - reserved)

    def base_inventory(self, instrument: Instrument) -> Decimal:
        return self.balances.get(
            instrument.base_coin,
            Balance(instrument.base_coin, Decimal("0"), Decimal("0"), Decimal("0")),
        ).wallet

    def strategy_managed_quantity(self, instrument: Instrument) -> Decimal:
        return self.store.managed_open_quantity(instrument.symbol)

    def reserved_quantity(self, instrument: Instrument) -> Decimal:
        return self.store.reserved_quantity(instrument.symbol)

    def available_strategy_quantity(self, instrument: Instrument) -> Decimal:
        return max(
            Decimal("0"),
            self.strategy_managed_quantity(instrument) - self.reserved_quantity(instrument),
        )

    @staticmethod
    def _floor_step(value: Decimal, step: Decimal) -> Decimal:
        if step <= 0:
            raise SpotAccountError("quantity_step_missing")
        return (value / step).to_integral_value(rounding=ROUND_DOWN) * step

    def size_buy(
        self,
        instrument: Instrument,
        *,
        entry: Decimal,
        stop: Decimal,
        risk_money: Decimal,
        risk_pct: Decimal,
        max_risk_pct: Decimal,
        risk_multiplier: Decimal,
        rates: FeeRates,
        slippage_rate: Decimal,
        exit_slippage_multiplier: Decimal,
        max_total_cost_r: Decimal,
        balance_fallback_enabled: bool,
        balance_fallback_pct: Decimal,
        market: bool,
        aggregate_qty_cap: Decimal | None = None,
        impact_rate: Decimal = ZERO,
        impact_source: str = IMPACT_NOT_REQUESTED,
    ) -> BuySizing:
        """Size a long Spot BUY so its worst planned loss fits the risk budget.

            worst-case loss per base = (entry - stop) + cost.per_base_cost(...)

        ``cost.per_base_cost`` is the one cost definition the manifest, the EA
        parity test and the persisted expectation share; nothing here prices
        cost a second way.  ``rates`` carries its own provenance (the account's
        fee table or the configured fallback) into the result.
        """

        if not self.reconciled:
            raise SpotAccountError("account_not_reconciled:" + self.block_reason)
        available_quote = self.available_quote_balance()
        if available_quote <= 0:
            raise SpotAccountError("insufficient_quote_balance")
        if entry <= 0 or stop <= 0 or stop >= entry:
            raise SpotAccountError("spot_buy_stop_geometry_invalid")
        if not ZERO < balance_fallback_pct <= ONE:
            raise SpotAccountError("balance_fallback_pct_invalid")
        pct = min(max(ZERO, risk_pct), max_risk_pct)
        desired = risk_money if risk_money > 0 else available_quote * pct / Decimal("100")
        desired *= risk_multiplier
        if desired <= 0:
            raise SpotAccountError("risk_budget_zero")
        if impact_source != IMPACT_ORDERBOOK:
            # Only a measured book walk may contribute impact (cost.py rule).
            impact_rate = ZERO
        # Cost in R does not depend on the quantity, so the gate is decided
        # before sizing: a plan whose friction eats too much of its own risk
        # unit is refused whatever size it would have had.  This is the only
        # place the Python side applies the gate.
        plan_cost = expected_trade_cost(
            symbol=instrument.symbol,
            quantity=ZERO,
            entry=entry,
            stop=stop,
            rates=rates,
            slippage_rate=slippage_rate,
            exit_slippage_multiplier=exit_slippage_multiplier,
            impact_rate=impact_rate,
            impact_source=impact_source,
        )
        if plan_cost.total_r > max_total_cost_r:
            raise SpotAccountError("execution_cost_r_too_high")
        loss_per_base = plan_cost.per_base_loss
        if loss_per_base <= 0:
            raise SpotAccountError("risk_per_base_invalid")
        # Quote one base unit costs to open: the BUY leg only.  The stop leg is
        # a loss term, not a spend term, so it is not reserved here.
        spend_per_base = entry * (ONE + rates.taker + slippage_rate + impact_rate)
        qty_by_risk = desired / loss_per_base
        shortfall = qty_by_risk * spend_per_base > available_quote
        qty_by_funds = available_quote * balance_fallback_pct / spend_per_base
        if shortfall and not balance_fallback_enabled:
            raise SpotAccountError("risk_budget_exceeds_available_balance")
        # With the order split armed the caller passes the aggregate placeable
        # ceiling (per-order cap x children), so a plan is only capped once the
        # whole split policy is exhausted rather than at one order's worth.
        max_qty = instrument.max_market_qty if market else instrument.max_limit_qty
        if aggregate_qty_cap is not None:
            max_qty = aggregate_qty_cap
        bounds = [(SIZING_MODE_RISK, qty_by_risk)]
        if shortfall:
            bounds.append((SIZING_MODE_BALANCE_FALLBACK, qty_by_funds))
        bounds.append((SIZING_MODE_MAX_QTY_CAP, max_qty))
        # min() keeps the first of equal bounds, so a tie reports the budget.
        mode, bound = min(bounds, key=lambda item: item[1])
        qty = self._floor_step(bound, instrument.qty_step)
        if qty < instrument.min_qty:
            raise SpotAccountError("quantity_below_minimum")
        if qty * entry < instrument.min_notional:
            raise SpotAccountError("notional_below_minimum")
        # A Spot BUY fee is charged in the base coin, so the inventory a stop
        # must protect is the filled quantity less that fee.  Bybit refuses a
        # stop below min_qty or below min_notional at its trigger; a plan whose
        # net inventory could never carry a native stop is not opened, whatever
        # the order type (a LIMIT's attached stop degrades to the same stop).
        protectable = self._floor_step(qty * (ONE - rates.taker), instrument.qty_step)
        if protectable < instrument.min_qty or protectable * stop < instrument.min_notional:
            raise SpotAccountError("protectable_quantity_below_exchange_minimum")
        if qty * spend_per_base > available_quote:
            raise SpotAccountError("insufficient_quote_balance")
        expected = expected_trade_cost(
            symbol=instrument.symbol,
            quantity=qty,
            entry=entry,
            stop=stop,
            rates=rates,
            slippage_rate=slippage_rate,
            exit_slippage_multiplier=exit_slippage_multiplier,
            impact_rate=impact_rate,
            impact_source=impact_source,
        )
        sizing = BuySizing(
            quantity=qty,
            sizing_mode=mode,
            requested_risk_quote=desired,
            actual_risk_quote=qty * loss_per_base,
            available_quote=available_quote,
            qty_by_risk=qty_by_risk,
            qty_by_funds=qty_by_funds,
            max_qty=max_qty,
            balance_shortfall=shortfall,
            balance_fallback_pct=balance_fallback_pct,
            max_total_cost_r=max_total_cost_r,
            expected_cost=expected,
        )
        if shortfall:
            # Reference parity (bybit_spot_python size_for_plan): when the
            # wallet cannot fund the risk budget, deploy the configured share of
            # the free balance.  Risk falls below the request; it never rises.
            LOGGER.info(
                "[sizing_balance_fallback] symbol=%s requested_risk=%s actual_risk=%s"
                " available_quote=%s pct=%s qty_by_risk=%s qty_by_funds=%s qty=%s"
                " sizing_mode=%s fee_rate_source=%s",
                instrument.symbol,
                _ratio(desired),
                _ratio(sizing.actual_risk_quote),
                available_quote,
                balance_fallback_pct,
                _ratio(qty_by_risk),
                _ratio(qty_by_funds),
                qty,
                mode,
                rates.source,
            )
        return sizing

    def validate_sell(self, instrument: Instrument, quantity: Decimal) -> Decimal:
        """Clamp a teardown quantity to the strategy-owned inventory.

        The requested quantity is a ceiling: the only quantity that may leave
        the wallet is identity-bound strategy inventory, floored to the
        exchange step so base-asset dust can never be oversold.  A request
        larger than inventory is clamped down; only a request that can resolve
        to nothing sellable is rejected.
        """

        if quantity <= 0:
            raise SpotAccountError("sell_quantity_invalid")
        available = self.available_strategy_quantity(instrument)
        qty = self._floor_step(min(quantity, available), instrument.qty_step)
        if qty <= 0 or dec(min(quantity, available)) < instrument.min_qty:
            raise SpotAccountError("sell_exceeds_strategy_inventory")
        # Wallet can be larger due to unrelated holdings; that does not increase
        # this limit. It may only reduce executable quantity if unexpectedly low.
        if qty > self.base_inventory(instrument):
            raise SpotAccountError("wallet_below_strategy_sell_quantity")
        return qty
