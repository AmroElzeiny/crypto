"""Total expected and realized round-trip Spot trade cost.

Part 2 §3 replaces the legacy broker-spread authority with **one** total cost
model.  Everything the strategy calls "execution friction" is a term in the
single expression below, which is why nothing here is double counted:

    per-base cost = entry_fee + entry_slippage + entry_impact
                  + exit_fee  + exit_slippage

* **Fees** come from the account's real `/v5/account/fee-rate` table.  They are
  never hardcoded, and when the table has not been read the model says so
  (``FEE_SOURCE_FALLBACK``) instead of presenting the configured guess as fact.
* **Slippage** is the expected distance between the decision price and the
  executable price.  Bid/ask feeds this term — which is the only way a quote is
  allowed to influence approval — rather than acting as an independent gate.
* **Impact** is measured from real order-book depth for the quantity actually
  being sent.  When the book is too thin to answer, the impact term is marked
  unavailable and excluded; it is never estimated.

Part 2 §4 then defines the sizing identity this module exists to serve:

    worst-case planned loss = price-risk loss + expected total execution cost

so ``per_base_loss`` below is ``(entry - stop) + per_base_cost`` and the risk
budget is divided by it.  Cost is inside the risk limit, not beside it.

The same numbers are published four ways — quote currency, percent of notional,
basis points, and ``R`` — because different call sites compare against
different units and a conversion done at the call site is a conversion that can
disagree.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Mapping, Sequence

from .models import dec

TRADE_COST_MODEL_VERSION = "20260912_bybit_spot_total_trade_cost_v1"

ZERO = Decimal("0")
ONE = Decimal("1")
BPS = Decimal("10000")

#: Where a fee rate came from.  This travels with every cost figure: a cost
#: computed from the configured fallback is a *diagnostic*, not the account's
#: real cost, and §8 requires the distinction to survive into the ledger.
FEE_SOURCE_ACCOUNT = "account_fee_rate"
FEE_SOURCE_FALLBACK = "configured_fallback"

#: Impact availability.  ``IMPACT_UNAVAILABLE`` means the book could not answer
#: for this size; the term is then excluded and the state recorded, never
#: replaced by a guess (§1's "reliable and consistently available" rule and
#: §9's `correlation_data_insufficient`-style honesty applied to depth).
IMPACT_ORDERBOOK = "orderbook_walk"
IMPACT_UNAVAILABLE = "unavailable_insufficient_depth"
IMPACT_NOT_REQUESTED = "not_requested"

_RATE_Q = Decimal("0.00000001")
_MONEY_Q = Decimal("0.00000001")


def _q(value: Decimal, quantum: Decimal) -> Decimal:
    try:
        return value.quantize(quantum)
    except (InvalidOperation, ValueError):
        return value


@dataclass(frozen=True)
class FeeRates:
    """One symbol's actual maker/taker rates, with their provenance."""

    symbol: str
    maker: Decimal
    taker: Decimal
    source: str
    fetched_at_ms: int = 0

    @property
    def available(self) -> bool:
        return self.source == FEE_SOURCE_ACCOUNT

    def manifest_fields(self) -> dict[str, Any]:
        return {
            "maker_fee_rate": str(self.maker),
            "taker_fee_rate": str(self.taker),
            "fee_rate_source": self.source,
            "fee_rate_fetched_at_ms": self.fetched_at_ms,
        }


class FeeRateBook:
    """Cache of the account's Spot fee table, refreshed on an interval.

    The whole table is fetched in one authenticated call and indexed by symbol,
    because a per-symbol call inside the sizing path would put a network round
    trip between the approval and the order.

    A failed refresh does **not** clear what was already read: a stale-but-real
    rate is a better basis than the configured guess, and ``fault`` records the
    failure so the caller can report it rather than discover it.
    """

    def __init__(
        self,
        rest: Any,
        *,
        fallback_taker: Decimal,
        fallback_maker: Decimal | None = None,
        refresh_sec: int = 900,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.rest = rest
        self.fallback_taker = Decimal(fallback_taker)
        self.fallback_maker = Decimal(fallback_maker if fallback_maker is not None else fallback_taker)
        self.refresh_sec = max(1, int(refresh_sec))
        self._clock = clock
        self._rates: dict[str, FeeRates] = {}
        self._fetched_at_ms = 0
        self.fault = "fee_rate_never_fetched"

    @property
    def fetched_at_ms(self) -> int:
        return self._fetched_at_ms

    @property
    def available(self) -> bool:
        return bool(self._rates)

    @property
    def symbol_count(self) -> int:
        return len(self._rates)

    def due(self) -> bool:
        if not self._rates:
            return True
        return (int(self._clock() * 1000) - self._fetched_at_ms) >= self.refresh_sec * 1000

    def refresh(self, *, force: bool = False) -> bool:
        """Read the fee table.  Returns True when rates were updated."""

        if not force and not self.due():
            return False
        try:
            rows = self.rest.fee_rates()
        except Exception as exc:
            self.fault = f"fee_rate_unavailable:{type(exc).__name__}"
            return False
        parsed: dict[str, FeeRates] = {}
        now_ms = int(self._clock() * 1000)
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            symbol = str(row.get("symbol", "")).upper()
            maker = dec(row.get("makerFeeRate"), "-1")
            taker = dec(row.get("takerFeeRate"), "-1")
            # A negative rate is a maker rebate on some venues, but Bybit Spot
            # publishes none; treating an unparseable field as a rebate would
            # under-price every trade, so it is dropped instead.
            if not symbol or maker < ZERO or taker < ZERO:
                continue
            parsed[symbol] = FeeRates(
                symbol=symbol,
                maker=maker,
                taker=taker,
                source=FEE_SOURCE_ACCOUNT,
                fetched_at_ms=now_ms,
            )
        if not parsed:
            self.fault = "fee_rate_unavailable:empty_table"
            return False
        self._rates = parsed
        self._fetched_at_ms = now_ms
        self.fault = ""
        return True

    def rates(self, symbol: str) -> FeeRates:
        key = str(symbol).upper()
        found = self._rates.get(key)
        if found is not None:
            return found
        return FeeRates(
            symbol=key,
            maker=self.fallback_maker,
            taker=self.fallback_taker,
            source=FEE_SOURCE_FALLBACK,
            fetched_at_ms=0,
        )


def orderbook_impact_rate(
    levels: Sequence[Sequence[Any]],
    quantity: Decimal,
) -> tuple[Decimal, str]:
    """Walk one side of the book and return ``(impact_rate, source)``.

    ``impact_rate`` is the fractional distance between the size-weighted
    execution price and the touch.  When the visible depth cannot fill
    ``quantity`` the answer is ``(0, IMPACT_UNAVAILABLE)``: a partially walked
    book understates impact precisely when impact matters most, so reporting
    the shortfall is the only honest option.
    """

    if quantity <= ZERO:
        return ZERO, IMPACT_NOT_REQUESTED
    remaining = quantity
    notional = ZERO
    touch = ZERO
    for level in levels or ():
        try:
            price = dec(level[0], "-1")
            size = dec(level[1], "-1")
        except (IndexError, TypeError):
            return ZERO, IMPACT_UNAVAILABLE
        if price <= ZERO or size < ZERO:
            return ZERO, IMPACT_UNAVAILABLE
        if touch <= ZERO:
            touch = price
        take = min(remaining, size)
        notional += take * price
        remaining -= take
        if remaining <= ZERO:
            break
    if remaining > ZERO or touch <= ZERO or notional <= ZERO:
        return ZERO, IMPACT_UNAVAILABLE
    vwap = notional / quantity
    return _q(max(ZERO, (vwap - touch) / touch), _RATE_Q), IMPACT_ORDERBOOK


@dataclass(frozen=True)
class ExpectedTradeCost:
    """The total expected round-trip cost of one planned Spot trade.

    Field classification (§8): every money/rate field here is **derived** from
    authoritative inputs (fee table, plan prices, instrument metadata).
    ``fee_rate_source`` and ``impact_source`` are **diagnostic** — they say how
    much to trust the rest, and no authority path may read a cost figure
    without also reading them.
    """

    symbol: str
    model_version: str
    quantity: Decimal
    entry_price: Decimal
    stop_price: Decimal
    notional_quote: Decimal
    entry_fee_quote: Decimal
    exit_fee_quote: Decimal
    entry_slippage_quote: Decimal
    exit_slippage_quote: Decimal
    impact_quote: Decimal
    total_quote: Decimal
    total_pct_of_notional: Decimal
    total_bps: Decimal
    total_r: Decimal
    per_base_cost: Decimal
    per_base_loss: Decimal
    maker_fee_rate: Decimal
    taker_fee_rate: Decimal
    slippage_rate: Decimal
    exit_slippage_multiplier: Decimal
    impact_rate: Decimal
    fee_rate_source: str
    impact_source: str

    @property
    def fee_rate_available(self) -> bool:
        return self.fee_rate_source == FEE_SOURCE_ACCOUNT

    def as_row(self) -> dict[str, Any]:
        """Flat, string-valued row for the manifest, the bus and the ledger."""

        return {
            "cost_model_version": self.model_version,
            # The two prices the estimate was computed at.  The realized
            # measurement (§4) must use the same entry reference, or the
            # comparison mixes two different decision prices into one error.
            "expected_entry_price": str(self.entry_price),
            "expected_stop_price": str(self.stop_price),
            "expected_notional_quote": str(self.notional_quote),
            "expected_entry_fee_quote": str(self.entry_fee_quote),
            "expected_exit_fee_quote": str(self.exit_fee_quote),
            "expected_entry_slippage_quote": str(self.entry_slippage_quote),
            "expected_exit_slippage_quote": str(self.exit_slippage_quote),
            "expected_impact_quote": str(self.impact_quote),
            "expected_total_cost_quote": str(self.total_quote),
            "expected_total_cost_pct": str(self.total_pct_of_notional),
            "expected_total_cost_bps": str(self.total_bps),
            "expected_total_cost_r": str(self.total_r),
            "maker_fee_rate": str(self.maker_fee_rate),
            "taker_fee_rate": str(self.taker_fee_rate),
            "expected_slippage_rate": str(self.slippage_rate),
            "exit_slippage_multiplier": str(self.exit_slippage_multiplier),
            "expected_impact_rate": str(self.impact_rate),
            "fee_rate_source": self.fee_rate_source,
            "impact_source": self.impact_source,
        }


def per_base_cost(
    *,
    entry: Decimal,
    stop: Decimal,
    taker_fee_rate: Decimal,
    slippage_rate: Decimal,
    exit_slippage_multiplier: Decimal = ONE,
    impact_rate: Decimal = ZERO,
) -> Decimal:
    """Expected round-trip cost of **one base unit**, in quote currency.

    The exit leg is priced at the stop, not at the target: sizing must survive
    the worst planned outcome, and the stop is that outcome.  Both legs cross
    the book (the entry is a marketable IOC limit, the exit is a native stop
    that triggers to market), so both pay the taker rate.
    """

    entry_leg = entry * (taker_fee_rate + slippage_rate + impact_rate)
    exit_leg = stop * (taker_fee_rate + slippage_rate * exit_slippage_multiplier)
    return entry_leg + exit_leg


def expected_trade_cost(
    *,
    symbol: str,
    quantity: Decimal,
    entry: Decimal,
    stop: Decimal,
    rates: FeeRates,
    slippage_rate: Decimal,
    exit_slippage_multiplier: Decimal = ONE,
    impact_rate: Decimal = ZERO,
    impact_source: str = IMPACT_NOT_REQUESTED,
) -> ExpectedTradeCost:
    if entry <= ZERO or stop <= ZERO or stop >= entry:
        raise ValueError("spot_cost_geometry_invalid")
    if quantity < ZERO:
        raise ValueError("spot_cost_quantity_invalid")
    if impact_source != IMPACT_ORDERBOOK:
        # Only a measured walk may contribute impact.  Anything else is zero
        # *and labelled*, so a consumer can tell "no impact" from "not known".
        impact_rate = ZERO
    notional = quantity * entry
    entry_fee = notional * rates.taker
    exit_fee = quantity * stop * rates.taker
    entry_slip = notional * slippage_rate
    exit_slip = quantity * stop * slippage_rate * exit_slippage_multiplier
    impact = notional * impact_rate
    total = entry_fee + exit_fee + entry_slip + exit_slip + impact
    unit_cost = per_base_cost(
        entry=entry,
        stop=stop,
        taker_fee_rate=rates.taker,
        slippage_rate=slippage_rate,
        exit_slippage_multiplier=exit_slippage_multiplier,
        impact_rate=impact_rate,
    )
    price_risk = entry - stop
    return ExpectedTradeCost(
        symbol=str(symbol).upper(),
        model_version=TRADE_COST_MODEL_VERSION,
        quantity=quantity,
        entry_price=entry,
        stop_price=stop,
        notional_quote=_q(notional, _MONEY_Q),
        entry_fee_quote=_q(entry_fee, _MONEY_Q),
        exit_fee_quote=_q(exit_fee, _MONEY_Q),
        entry_slippage_quote=_q(entry_slip, _MONEY_Q),
        exit_slippage_quote=_q(exit_slip, _MONEY_Q),
        impact_quote=_q(impact, _MONEY_Q),
        total_quote=_q(total, _MONEY_Q),
        total_pct_of_notional=_q(total / notional * Decimal(100), _RATE_Q) if notional > ZERO else ZERO,
        total_bps=_q(total / notional * BPS, _RATE_Q) if notional > ZERO else ZERO,
        # Cost in R is the cost expressed in the strategy's own risk unit: one
        # R is the price-risk distance, so this is directly comparable with the
        # R-denominated gates the engine already applies.
        total_r=_q(unit_cost / price_risk, _RATE_Q) if price_risk > ZERO else ZERO,
        per_base_cost=unit_cost,
        per_base_loss=price_risk + unit_cost,
        maker_fee_rate=rates.maker,
        taker_fee_rate=rates.taker,
        slippage_rate=slippage_rate,
        exit_slippage_multiplier=exit_slippage_multiplier,
        impact_rate=impact_rate,
        fee_rate_source=rates.source,
        impact_source=impact_source,
    )


@dataclass(frozen=True)
class RealizedTradeCost:
    """What the round trip actually cost, measured from fills and fee rows.

    Research and calibration only (§4, §8).  Nothing here may silently change
    trading authority; the comparison against the expectation is recorded so a
    human can retune the model, not so the model can retune itself.
    """

    symbol: str
    model_version: str
    entry_quantity: Decimal
    exit_quantity: Decimal
    entry_avg_price: Decimal
    exit_avg_price: Decimal
    entry_fee_quote: Decimal
    exit_fee_quote: Decimal
    entry_slippage_quote: Decimal
    exit_slippage_quote: Decimal
    total_quote: Decimal
    total_bps: Decimal
    total_r: Decimal
    fee_currencies: tuple[str, ...]
    complete: bool
    incomplete_reason: str
    #: Held inventory the exits did not sell (net of base-coin fees).
    residue_quantity: Decimal = ZERO

    def as_row(self) -> dict[str, Any]:
        return {
            "cost_model_version": self.model_version,
            "realized_entry_qty": str(self.entry_quantity),
            "realized_exit_qty": str(self.exit_quantity),
            "realized_residue_qty": str(self.residue_quantity),
            "realized_entry_avg_price": str(self.entry_avg_price),
            "realized_exit_avg_price": str(self.exit_avg_price),
            "realized_entry_fee_quote": str(self.entry_fee_quote),
            "realized_exit_fee_quote": str(self.exit_fee_quote),
            "realized_entry_slippage_quote": str(self.entry_slippage_quote),
            "realized_exit_slippage_quote": str(self.exit_slippage_quote),
            "realized_total_cost_quote": str(self.total_quote),
            "realized_total_cost_bps": str(self.total_bps),
            "realized_total_cost_r": str(self.total_r),
            "realized_fee_currencies": ",".join(self.fee_currencies),
            "realized_cost_complete": self.complete,
            "realized_cost_incomplete_reason": self.incomplete_reason,
        }


def _aggregate_fills(fills: Iterable[Mapping[str, Any]]) -> tuple[Decimal, Decimal, list[tuple[Decimal, str]]]:
    qty = ZERO
    notional = ZERO
    fees: list[tuple[Decimal, str]] = []
    for fill in fills or ():
        if not isinstance(fill, Mapping):
            continue
        fill_qty = dec(fill.get("qty") or fill.get("execQty"))
        fill_price = dec(fill.get("price") or fill.get("execPrice"))
        if fill_qty <= ZERO or fill_price <= ZERO:
            continue
        qty += fill_qty
        notional += fill_qty * fill_price
        fee = dec(fill.get("fee") or fill.get("execFee"))
        currency = str(fill.get("fee_currency") or fill.get("feeCurrency") or "").upper()
        if fee != ZERO:
            fees.append((fee, currency))
        # Bybit reports some charges beside the main fee (``extraFees``); the
        # ledger keeps them and so must the realized total.
        for extra in fill.get("extra_fees") or ():
            if not isinstance(extra, Mapping):
                continue
            amount = dec(extra.get("fee"))
            if amount != ZERO:
                fees.append((amount, str(extra.get("fee_currency") or extra.get("feeCoin") or "").upper()))
    return qty, notional, fees


def realized_trade_cost(
    *,
    symbol: str,
    base_coin: str,
    quote_coin: str,
    entry_fills: Iterable[Mapping[str, Any]],
    exit_fills: Iterable[Mapping[str, Any]],
    planned_entry: Decimal,
    planned_stop: Decimal,
    planned_exit: Decimal | None = None,
    measure_exit_slippage: bool = True,
    residue_tolerance: Decimal = ZERO,
) -> RealizedTradeCost:
    """Measure the actual cost from actual fills and actual Bybit fee rows.

    Spot charges a BUY's fee in the **base** coin and a SELL's fee in the
    **quote** coin (proven on demo, MIGRATION_CONTRACT §4.1).  A base-coin fee
    is therefore converted at that leg's own average fill price; converting it
    at any other price would mix two different exchange rates into one number.

    ``measure_exit_slippage=False`` is for an exit that had no planned price --
    a strategy market sell decided at exit time.  Its slippage has no reference
    to be measured against, so the term is zero and the caller records why,
    rather than measuring it against the stop and calling the gap a cost.

    ``residue_tolerance`` is the instrument's quantity step.  A remainder
    smaller than one step is dust the venue will not let anyone sell, so an
    exit that leaves only that is complete; the remainder is still published
    as ``residue_quantity`` rather than hidden.
    """

    base = str(base_coin).upper()
    quote = str(quote_coin).upper()
    entry_qty, entry_notional, entry_fees = _aggregate_fills(entry_fills)
    exit_qty, exit_notional, exit_fees = _aggregate_fills(exit_fills)
    entry_avg = entry_notional / entry_qty if entry_qty > ZERO else ZERO
    exit_avg = exit_notional / exit_qty if exit_qty > ZERO else ZERO

    def _fee_quote(rows: list[tuple[Decimal, str]], price: Decimal) -> tuple[Decimal, list[str]]:
        total = ZERO
        currencies: list[str] = []
        for amount, currency in rows:
            currencies.append(currency or quote)
            if currency == base:
                total += amount * price
            else:
                total += amount
        return total, currencies

    entry_fee_quote, entry_currencies = _fee_quote(entry_fees, entry_avg)
    exit_fee_quote, exit_currencies = _fee_quote(exit_fees, exit_avg)

    # Adverse-positive convention: a BUY filled above its plan and a SELL
    # filled below its reference both produce a positive cost.
    entry_slip = (entry_avg - planned_entry) * entry_qty if entry_qty > ZERO and planned_entry > ZERO else ZERO
    exit_reference = planned_exit if planned_exit and planned_exit > ZERO else planned_stop
    exit_slip = (
        (exit_reference - exit_avg) * exit_qty
        if measure_exit_slippage and exit_qty > ZERO and exit_reference > ZERO
        else ZERO
    )

    total = entry_fee_quote + exit_fee_quote + entry_slip + exit_slip
    price_risk = planned_entry - planned_stop
    notional = entry_notional

    # A Spot BUY pays its fee in the base coin, so the inventory it leaves is
    # the filled quantity minus that fee -- the ledger's own rule in
    # ``BybitStateStore.record_execution``.  An exit that sells all of that
    # inventory is a complete exit; comparing it with the gross filled
    # quantity would call every fully closed Spot trade partial.
    acquired = entry_qty - sum((amount for amount, currency in entry_fees if currency == base), ZERO)
    released = exit_qty + sum((amount for amount, currency in exit_fees if currency == base), ZERO)
    residue = acquired - released

    incomplete = ""
    if entry_qty <= ZERO:
        incomplete = "no_entry_fill"
    elif exit_qty <= ZERO:
        incomplete = "exit_not_filled"
    elif residue > ZERO and not residue < residue_tolerance:
        incomplete = "exit_partial"

    return RealizedTradeCost(
        symbol=str(symbol).upper(),
        model_version=TRADE_COST_MODEL_VERSION,
        entry_quantity=entry_qty,
        exit_quantity=exit_qty,
        entry_avg_price=_q(entry_avg, _MONEY_Q),
        exit_avg_price=_q(exit_avg, _MONEY_Q),
        entry_fee_quote=_q(entry_fee_quote, _MONEY_Q),
        exit_fee_quote=_q(exit_fee_quote, _MONEY_Q),
        entry_slippage_quote=_q(entry_slip, _MONEY_Q),
        exit_slippage_quote=_q(exit_slip, _MONEY_Q),
        total_quote=_q(total, _MONEY_Q),
        total_bps=_q(total / notional * BPS, _RATE_Q) if notional > ZERO else ZERO,
        total_r=_q(total / (price_risk * entry_qty), _RATE_Q)
        if price_risk > ZERO and entry_qty > ZERO
        else ZERO,
        fee_currencies=tuple(sorted({c for c in entry_currencies + exit_currencies if c})),
        complete=not incomplete,
        incomplete_reason=incomplete,
        residue_quantity=residue if residue > ZERO else ZERO,
    )


def cost_prediction_error(expected: ExpectedTradeCost, realized: RealizedTradeCost) -> dict[str, Any]:
    """Signed error, research-only.  Positive means the trade cost more than planned."""

    error_quote = realized.total_quote - expected.total_quote
    return {
        "cost_error_quote": str(error_quote),
        "cost_error_bps": str(realized.total_bps - expected.total_bps),
        "cost_error_r": str(realized.total_r - expected.total_r),
        "cost_error_ratio": str(
            _q(realized.total_quote / expected.total_quote, _RATE_Q)
            if expected.total_quote > ZERO
            else ZERO
        ),
        "cost_error_classification": "research_only",
        "cost_error_complete": realized.complete,
    }


_EXPECTED_TOTAL_FIELDS = (
    "expected_total_cost_quote",
    "expected_total_cost_bps",
    "expected_total_cost_r",
    "quantity",
)


def cost_error_from_expected_row(expected: Mapping[str, Any], realized: RealizedTradeCost) -> dict[str, Any]:
    """Signed realized-minus-expected error from the *persisted* sizing row.

    Research-only (§4, §8): the trade ledger keeps the expectation as the flat
    ``expected_cost_json`` row it was sized against, so this is computed from
    exactly that row rather than from a re-derived estimate.

    Units are kept comparable on purpose.  Basis points and R are already
    per-unit measures.  The quote figure is not: the plan was sized for
    ``quantity`` and may have filled less, so the expectation is scaled to the
    filled entry quantity before subtracting, and the scaled figure is published
    beside the error.  Note the expectation prices the exit at the *stop* (the
    worst planned outcome) while a take-profit exit sells higher, so a winning
    trade's exit fee can legitimately exceed its expectation.

    When the row lacks a total the error is not computed at all -- the numeric
    fields are empty and ``cost_error_incomplete_reason`` names what is missing.
    """

    missing = [field for field in _EXPECTED_TOTAL_FIELDS if str(expected.get(field, "") or "") == ""]
    planned_qty = dec(expected.get("quantity"))
    if not missing and planned_qty <= ZERO:
        missing = ["quantity"]
    if missing:
        return {
            "expected_total_cost_bps": "",
            "expected_total_cost_r": "",
            "expected_scaled_total_cost_quote": "",
            "cost_error_quote": "",
            "cost_error_bps": "",
            "cost_error_r": "",
            "cost_error_ratio": "",
            "cost_error_classification": "research_only",
            "cost_error_complete": False,
            "cost_error_incomplete_reason": "expected_cost_missing:" + ",".join(missing),
        }
    expected_quote = dec(expected.get("expected_total_cost_quote"))
    expected_bps = dec(expected.get("expected_total_cost_bps"))
    expected_r = dec(expected.get("expected_total_cost_r"))
    scaled = _q(expected_quote * realized.entry_quantity / planned_qty, _MONEY_Q)
    reason = "" if realized.complete else "realized_cost_incomplete:" + realized.incomplete_reason
    return {
        "expected_total_cost_bps": str(expected_bps),
        "expected_total_cost_r": str(expected_r),
        "expected_scaled_total_cost_quote": str(scaled),
        "cost_error_quote": str(_q(realized.total_quote - scaled, _MONEY_Q)),
        "cost_error_bps": str(_q(realized.total_bps - expected_bps, _RATE_Q)),
        "cost_error_r": str(_q(realized.total_r - expected_r, _RATE_Q)),
        "cost_error_ratio": str(_q(realized.total_quote / scaled, _RATE_Q)) if scaled > ZERO else "",
        "cost_error_classification": "research_only",
        "cost_error_complete": not reason,
        "cost_error_incomplete_reason": reason,
    }
