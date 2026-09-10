from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Any, Mapping

from .models import Balance, Instrument, dec
from .state import BybitStateStore


class SpotAccountError(RuntimeError):
    pass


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
            balance = Balance(
                coin=coin,
                wallet=dec(raw.get("walletBalance")),
                locked=dec(raw.get("locked")),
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
        for symbol in self.store.managed_symbols():
            if not symbol.endswith(self.quote):
                self.reconciled = False
                self.block_reason = f"managed_symbol_quote_mismatch:{symbol}"
                return
            base = symbol[: -len(self.quote)]
            wallet_qty = balances.get(base, Balance(base, Decimal("0"), Decimal("0"), Decimal("0"))).wallet
            managed = self.store.managed_open_quantity(symbol)
            if wallet_qty < managed:
                self.reconciled = False
                self.block_reason = f"wallet_below_managed_inventory:{symbol}"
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
        fee_rate: Decimal,
        slippage_rate: Decimal,
        market: bool,
    ) -> Decimal:
        if not self.reconciled:
            raise SpotAccountError("account_not_reconciled:" + self.block_reason)
        available_quote = self.available_quote_balance()
        if available_quote <= 0:
            raise SpotAccountError("insufficient_quote_balance")
        if entry <= 0 or stop <= 0 or stop >= entry:
            raise SpotAccountError("spot_buy_stop_geometry_invalid")
        pct = min(max(Decimal("0"), risk_pct), max_risk_pct)
        desired = risk_money if risk_money > 0 else available_quote * pct / Decimal("100")
        desired *= risk_multiplier
        if desired <= 0:
            raise SpotAccountError("risk_budget_zero")
        cost_per_base = entry * (fee_rate + slippage_rate)
        loss_per_base = entry - stop + cost_per_base
        if loss_per_base <= 0:
            raise SpotAccountError("risk_per_base_invalid")
        qty_by_risk = desired / loss_per_base
        qty_by_funds = available_quote / (entry * (Decimal("1") + fee_rate + slippage_rate))
        max_qty = instrument.max_market_qty if market else instrument.max_limit_qty
        qty = self._floor_step(min(qty_by_risk, qty_by_funds, max_qty), instrument.qty_step)
        if qty < instrument.min_qty:
            raise SpotAccountError("quantity_below_minimum")
        if qty * entry < instrument.min_notional:
            raise SpotAccountError("notional_below_minimum")
        if qty * entry * (Decimal("1") + fee_rate + slippage_rate) > available_quote:
            raise SpotAccountError("insufficient_quote_balance")
        return qty

    def validate_sell(self, instrument: Instrument, quantity: Decimal) -> Decimal:
        if quantity <= 0:
            raise SpotAccountError("sell_quantity_invalid")
        available = self.available_strategy_quantity(instrument)
        qty = self._floor_step(min(quantity, available), instrument.qty_step)
        if qty <= 0 or qty > available:
            raise SpotAccountError("sell_exceeds_strategy_inventory")
        # Wallet can be larger due to unrelated holdings; that does not increase
        # this limit. It may only reduce executable quantity if unexpectedly low.
        if qty > self.base_inventory(instrument):
            raise SpotAccountError("wallet_below_strategy_sell_quantity")
        return qty
