"""Split one sized Spot entry into the child orders Bybit will accept.

Bybit refuses a single Spot order above ``maxLimitOrderQty`` / ``maxMarketOrderQty``,
and an operator may want a tighter per-order notional than the exchange's.  The
reference system (``bybit_spot_python``) answers that by **capping** the order at
the exchange maximum, which silently executes less risk than the plan approved.
This module answers it by splitting instead: the approved quantity is placed as
several children that sum to it exactly, so the risk the plan sized is the risk
that reaches the book.

Everything here is pure arithmetic on ``Decimal``.  It never talks to Bybit, so
the same planner answers the sizing question ("how much is placeable at all?")
and the submission question ("as which orders?") from one definition.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from .models import Instrument

ORDER_SPLIT_SCHEMA_VERSION = "20260912_bybit_spot_order_split_v1"

# Why the per-order ceiling is what it is.  Reported with every plan so an
# operator can tell an exchange limit from their own configuration.
CAP_SOURCE_EXCHANGE = "exchange_max_order_qty"
CAP_SOURCE_CONFIGURED = "max_child_order_notional"

SPLIT_STATE_SINGLE = "SINGLE"
SPLIT_STATE_SPLIT = "SPLIT"
# One or more children were placed and a later child was refused: the exposure
# that exists is real and protected, but it is smaller than the plan sized.
SPLIT_STATE_PARTIAL = "PARTIAL"

ZERO = Decimal("0")


class OrderSplitError(ValueError):
    """The approved quantity cannot be expressed as acceptable child orders."""


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= ZERO:
        return value
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def _ceil_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= ZERO:
        return value
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def minimum_child_quantity(instrument: Instrument, reference_price: Decimal) -> Decimal:
    """The smallest quantity Bybit accepts as its own order on this symbol.

    Both the lot minimum and the minimum order amount must hold for *every*
    child, not merely for their sum: a split that satisfies the notional only in
    aggregate would be refused child by child.
    """

    minimum = instrument.min_qty
    if reference_price > ZERO and instrument.min_notional > ZERO:
        minimum = max(minimum, _ceil_step(instrument.min_notional / reference_price, instrument.qty_step))
    return minimum


def child_order_cap(
    instrument: Instrument,
    *,
    reference_price: Decimal,
    market: bool,
    max_child_notional: Decimal = ZERO,
) -> tuple[Decimal, str]:
    """The largest quantity one child order may carry, and what bounds it."""

    cap = instrument.max_market_qty if market else instrument.max_limit_qty
    source = CAP_SOURCE_EXCHANGE
    if max_child_notional > ZERO and reference_price > ZERO:
        configured = _floor_step(max_child_notional / reference_price, instrument.qty_step)
        if configured < cap:
            cap, source = configured, CAP_SOURCE_CONFIGURED
    return _floor_step(cap, instrument.qty_step), source


@dataclass(frozen=True)
class SplitCeiling:
    """How much of this symbol is placeable at all, under the split policy."""

    aggregate_qty: Decimal
    per_order_cap: Decimal
    cap_source: str
    max_children: int
    splittable: bool
    reason: str


def placeable_ceiling(
    instrument: Instrument,
    *,
    reference_price: Decimal,
    market: bool,
    max_child_notional: Decimal = ZERO,
    max_children: int = 1,
    enabled: bool = False,
) -> SplitCeiling:
    """The aggregate quantity the split policy can actually place.

    Sizing must use this, not the raw per-order maximum: with splitting armed
    the ceiling is ``cap x max_children``, and a plan is only capped once that
    whole ceiling is reached.
    """

    cap, source = child_order_cap(
        instrument, reference_price=reference_price, market=market, max_child_notional=max_child_notional
    )
    minimum = minimum_child_quantity(instrument, reference_price)
    if cap < minimum:
        # Not splittable and not placeable: reported here rather than guessed at
        # submission time, so sizing refuses the plan with a named reason.
        return SplitCeiling(ZERO, cap, source, 1, False, "child_order_cap_below_exchange_minimum")
    children = max(1, int(max_children))
    # Two children are only ever valid when each can still clear the per-child
    # minimum; below that the cap is the honest ceiling and the plan is capped.
    if not enabled or children <= 1 or cap < minimum * 2:
        if not enabled:
            reason = "order_split_disabled"
        elif children <= 1:
            reason = "order_split_max_children_is_one"
        else:
            reason = "order_split_cannot_meet_child_minimum"
        return SplitCeiling(cap, cap, source, 1, False, reason)
    return SplitCeiling(cap * children, cap, source, children, True, "order_split_armed")


@dataclass(frozen=True)
class SplitPlan:
    """The exact child quantities to submit, and the policy that produced them."""

    quantities: tuple[Decimal, ...]
    per_order_cap: Decimal
    cap_source: str
    max_children: int
    reason: str

    @property
    def child_count(self) -> int:
        return len(self.quantities)

    @property
    def split(self) -> bool:
        return self.child_count > 1

    @property
    def total(self) -> Decimal:
        return sum(self.quantities, ZERO)

    def as_row(self) -> dict[str, Any]:
        return {
            "order_split_schema_version": ORDER_SPLIT_SCHEMA_VERSION,
            "order_split_state": SPLIT_STATE_SPLIT if self.split else SPLIT_STATE_SINGLE,
            "order_split_reason": self.reason,
            "order_split_child_count": self.child_count,
            "order_split_child_quantities": [str(value) for value in self.quantities],
            "order_split_per_order_cap": str(self.per_order_cap),
            "order_split_cap_source": self.cap_source,
            "order_split_max_children": self.max_children,
        }


def plan_child_quantities(
    total: Decimal,
    *,
    instrument: Instrument,
    reference_price: Decimal,
    market: bool,
    max_child_notional: Decimal = ZERO,
    max_children: int = 1,
    enabled: bool = False,
) -> SplitPlan:
    """Express ``total`` as child quantities that sum to it exactly.

    The children are as equal as the lot step allows, so no child is close to
    either the per-order ceiling or the per-child minimum, and the leftover step
    is carried by the earliest children rather than left as a dust tail.
    """

    if total <= ZERO:
        raise OrderSplitError("order_split_quantity_invalid")
    ceiling = placeable_ceiling(
        instrument,
        reference_price=reference_price,
        market=market,
        max_child_notional=max_child_notional,
        max_children=max_children,
        enabled=enabled,
    )
    cap = ceiling.per_order_cap
    minimum = minimum_child_quantity(instrument, reference_price)
    if cap < minimum:
        raise OrderSplitError("child_order_cap_below_exchange_minimum")
    if total <= cap:
        return SplitPlan((total,), cap, ceiling.cap_source, ceiling.max_children, "within_single_order_cap")
    if not ceiling.splittable:
        raise OrderSplitError(f"quantity_exceeds_single_order_cap:{ceiling.reason}")
    step = instrument.qty_step
    children = int(_ceil_step(total / cap, Decimal("1")))
    if children > ceiling.max_children:
        raise OrderSplitError("order_split_exceeds_max_children")
    base = _floor_step(total / children, step)
    remainder = total - base * children
    extra = int(remainder / step) if step > ZERO else 0
    quantities = tuple(base + (step if index < extra else ZERO) for index in range(children))
    if sum(quantities, ZERO) != total:  # pragma: no cover - defended arithmetic
        raise OrderSplitError("order_split_quantities_do_not_sum_to_total")
    if any(value > cap or value < minimum for value in quantities):  # pragma: no cover
        raise OrderSplitError("order_split_child_outside_exchange_bounds")
    return SplitPlan(quantities, cap, ceiling.cap_source, ceiling.max_children, "split_to_respect_per_order_cap")
