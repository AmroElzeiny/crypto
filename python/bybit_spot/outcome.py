"""The closed-trade record of one Bybit Spot trade (bybit_spot_trade_outcome_v1).

Built once, from the ledger's own facts only: the approved request, every
recorded fill with its fee row, and the weak-trade management track.  Nothing
here is estimated.  A fee charged in a coin that is neither the base nor the
quote cannot be converted without a price this record does not own, so such a
record is published with ``pnl_complete=false`` and the reason, never with a
guessed number.

It is a record, not an authority: no sizing, gating or protection path reads
it back.  It is published to ``<bus>/bybit/trade_outcomes/<request_id>.json``
and kept in ``trades.outcome_json``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable, Mapping

from .models import dec


TRADE_OUTCOME_SCHEMA_VERSION = "bybit_spot_trade_outcome_v1"
ZERO = Decimal("0")
_MONEY = Decimal("0.00000001")
_RATIO = Decimal("0.000001")


def _q(value: Decimal, quantum: Decimal = _MONEY) -> str:
    return str(value.quantize(quantum))


def _leg(fills: Iterable[Mapping[str, Any]], base: str, quote: str) -> dict[str, Any]:
    qty = ZERO
    notional = ZERO
    base_fees = ZERO
    quote_fees = ZERO
    foreign: list[str] = []
    rows: list[dict[str, Any]] = []
    for fill in fills:
        fill_qty, price = dec(fill.get("qty")), dec(fill.get("price"))
        if fill_qty <= 0 or price <= 0:
            continue
        qty += fill_qty
        notional += fill_qty * price
        charges = [(dec(fill.get("fee")), str(fill.get("fee_currency") or "").upper())]
        charges.extend(
            (dec(extra.get("fee")), str(extra.get("fee_currency") or "").upper())
            for extra in fill.get("extra_fees") or ()
            if isinstance(extra, Mapping)
        )
        for amount, currency in charges:
            if amount == 0:
                continue
            if currency == base:
                base_fees += amount
            elif currency in {quote, ""}:
                quote_fees += amount
            else:
                foreign.append(currency)
        rows.append(
            {
                "exec_id": str(fill.get("exec_id", "")),
                "role": str(fill.get("role", "")),
                "qty": str(fill_qty),
                "price": str(price),
                "fee": str(fill.get("fee", "0")),
                "fee_currency": str(fill.get("fee_currency", "")),
                "exec_time_ms": int(fill.get("exec_time_ms") or 0),
            }
        )
    return {
        "qty": qty,
        "notional": notional,
        "avg_price": notional / qty if qty > 0 else ZERO,
        "base_fees": base_fees,
        "quote_fees": quote_fees,
        "foreign_fee_currencies": sorted(set(foreign)),
        "fills": rows,
    }


def build_trade_outcome(
    trade: Mapping[str, Any],
    request: Mapping[str, Any],
    fills: list[Mapping[str, Any]],
    *,
    penalty_track: Mapping[str, Any],
    exit_kinds: list[str],
    closed_at_ms: int,
) -> dict[str, Any]:
    base = str(trade["base_coin"]).upper()
    quote = str(trade["quote_coin"]).upper()
    entry = _leg([fill for fill in fills if fill.get("side") == "Buy"], base, quote)
    exit_ = _leg([fill for fill in fills if fill.get("side") == "Sell"], base, quote)
    stop = dec(request.get("stop_loss"))
    acquired = entry["qty"] - entry["base_fees"]
    released = exit_["qty"] + exit_["base_fees"]
    residue = acquired - released
    exit_avg = exit_["avg_price"]
    residue_value = residue * exit_avg if residue > 0 else ZERO
    cash_out = entry["notional"] + entry["quote_fees"]
    cash_in = exit_["notional"] - exit_["quote_fees"]
    net_pnl = cash_in + residue_value - cash_out
    initial_risk = entry["qty"] * (entry["avg_price"] - stop) if entry["qty"] > 0 and stop > 0 else ZERO
    incomplete = ""
    foreign = sorted(set(entry["foreign_fee_currencies"] + exit_["foreign_fee_currencies"]))
    if entry["qty"] <= 0:
        incomplete = "no_entry_fill"
    elif exit_["qty"] <= 0:
        incomplete = "no_exit_fill"
    elif foreign:
        incomplete = "fee_currency_not_convertible:" + ",".join(foreign)
    elif initial_risk <= 0:
        incomplete = "initial_risk_not_positive"
    entry_times = [row["exec_time_ms"] for row in entry["fills"] if row["exec_time_ms"] > 0]
    exit_times = [row["exec_time_ms"] for row in exit_["fills"] if row["exec_time_ms"] > 0]
    opened_at_ms = min(entry_times) if entry_times else 0
    closed_ms = max(exit_times) if exit_times else int(closed_at_ms)
    exit_roles = sorted({row["role"] or "unknown" for row in exit_["fills"]})
    return {
        "schema_version": TRADE_OUTCOME_SCHEMA_VERSION,
        "venue": "BYBIT",
        "category": "spot",
        "side": "BUY",
        "execution_id": str(trade["execution_id"]),
        "request_id": str(trade["request_id"]),
        "system_request_id": str(request.get("system_request_id", "")),
        "candidate_hash": str(request.get("candidate_hash", "")),
        "execution_fingerprint": str(request.get("execution_fingerprint", "")),
        "trade_key": str(request.get("trade_key", "")),
        "mt5_symbol": str(request.get("mt5_symbol", "")),
        "bybit_symbol": str(trade["symbol"]),
        "base_coin": base,
        "quote_coin": quote,
        "order_type": str(trade["order_type"]),
        "protection_mode": str(trade.get("protection_mode", "")),
        "take_profit_mode": str(trade.get("take_profit_mode", "")),
        "planned": {
            "entry": str(request.get("entry", "")),
            "stop_loss": str(request.get("stop_loss", "")),
            "take_profit": str(request.get("take_profit", "")),
        },
        "opened_at_ms": opened_at_ms,
        "closed_at_ms": closed_ms,
        "duration_sec": max(0, (closed_ms - opened_at_ms) // 1000) if opened_at_ms else 0,
        "entry": {
            "qty": str(entry["qty"]),
            "avg_price": _q(entry["avg_price"]),
            "notional_quote": _q(entry["notional"]),
            "fee_base": str(entry["base_fees"]),
            "fee_quote": _q(entry["quote_fees"]),
            "fills": entry["fills"],
        },
        "exit": {
            "qty": str(exit_["qty"]),
            "avg_price": _q(exit_avg),
            "notional_quote": _q(exit_["notional"]),
            "fee_base": str(exit_["base_fees"]),
            "fee_quote": _q(exit_["quote_fees"]),
            "roles": exit_roles,
            "strategy_exit_kinds": sorted(set(exit_kinds)),
            "fills": exit_["fills"],
        },
        "residue_qty": str(residue),
        "residue_valued_at": "exit_avg_price" if residue > 0 else "",
        "initial_risk_quote": _q(initial_risk),
        "net_pnl_quote": _q(net_pnl),
        "realized_r": _q(net_pnl / initial_risk, _RATIO) if initial_risk > 0 and not incomplete else "",
        "pnl_complete": not incomplete,
        "pnl_incomplete_reason": incomplete,
        "management": {
            "final_state": str(penalty_track.get("current_state", "")),
            "strikes": int(penalty_track.get("strikes") or 0),
            "mfe_price": str(penalty_track.get("mfe_price", "0")),
            "mae_price": str(penalty_track.get("mae_price", "0")),
            "mfe_r": str(penalty_track.get("mfe_r", "0")),
            "mae_r": str(penalty_track.get("mae_r", "0")),
            "events": list(penalty_track.get("events") or []),
        },
        "authority": "record_only",
    }
