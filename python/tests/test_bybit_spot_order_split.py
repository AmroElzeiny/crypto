"""Mission B WP-D: one approved entry, placed as the orders Bybit will accept.

``bybit_spot_python`` answers "the quantity is larger than one order may be" by
capping at ``maxOrderQty`` (execution.py:2068/2101), which executes less risk
than the plan approved and says nothing about it.  This service splits instead,
and these tests pin both halves: the arithmetic that produces the children, and
the submission path that places them -- including what happens when a child is
refused after an earlier one was accepted.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator, Mapping

import pytest

from bybit_spot.account import (
    SIZING_MODE_BALANCE_FALLBACK,
    SIZING_MODE_MAX_QTY_CAP,
    SIZING_MODE_RISK,
    BybitSpotAccount,
)
from bybit_spot.chunking import (
    CAP_SOURCE_CONFIGURED,
    CAP_SOURCE_EXCHANGE,
    ORDER_SPLIT_SCHEMA_VERSION,
    SPLIT_STATE_PARTIAL,
    SPLIT_STATE_SINGLE,
    SPLIT_STATE_SPLIT,
    OrderSplitError,
    child_order_cap,
    minimum_child_quantity,
    placeable_ceiling,
    plan_child_quantities,
)
from bybit_spot.execution import BybitSpotExecutionAdapter, ExecutionRejected, _order_link
from bybit_spot.models import Instrument
from bybit_spot.rest import BybitAPIError
from bybit_spot.state import BybitStateStore
from tests.test_bybit_spot_account_execution import (
    FakeRest,
    attached_protection_row,
    instrument,
    request,
    wallet,
)
from tests.test_bybit_spot_sizing_fallback import EXIT_MULT, MAX_COST_R, PCT


PRICE = Decimal("100")
# Risk large enough that the placeable ceiling, not the risk budget, is what
# binds -- otherwise these tests would measure sizing rather than splitting.
CEILING_BOUND_RISK = "4000"


def coin(
    *, step: str = "0.001", min_qty: str = "0.001", max_qty: str = "10", min_notional: str = "5"
) -> Instrument:
    return Instrument(
        symbol="BTCUSDT",
        base_coin="BTC",
        quote_coin="USDT",
        status="Trading",
        tick_size=Decimal("0.1"),
        qty_step=Decimal(step),
        min_qty=Decimal(min_qty),
        max_limit_qty=Decimal(max_qty),
        max_market_qty=Decimal(max_qty),
        min_notional=Decimal(min_notional),
    )


def plan(total: str, item: Instrument | None = None, **overrides: Any):
    arguments: dict[str, Any] = {
        "instrument": item or coin(),
        "reference_price": PRICE,
        "market": False,
        "max_child_notional": Decimal("0"),
        "max_children": 5,
        "enabled": True,
    }
    arguments.update(overrides)
    return plan_child_quantities(Decimal(total), **arguments)


# --- 1. every child must be a valid order in its own right -------------------


def test_the_per_child_minimum_is_the_exchange_minimum_not_an_aggregate_one() -> None:
    # 5 USDT of minimum notional at price 100 needs 0.05 base, far above the
    # 0.001 lot minimum -- so the notional is what binds, per child.
    assert minimum_child_quantity(coin(), PRICE) == Decimal("0.05")
    # With no minimum notional the lot step is the only bound.
    assert minimum_child_quantity(coin(min_notional="0"), PRICE) == Decimal("0.001")
    # The minimum is rounded UP to the step: 0.0501 is not placeable, 0.051 is.
    assert minimum_child_quantity(coin(min_notional="5.01"), PRICE) == Decimal("0.051")


# --- 2. what bounds one child, and the ceiling that follows from it ----------


def test_the_tighter_of_the_exchange_and_the_configured_cap_binds_and_is_named() -> None:
    assert child_order_cap(coin(), reference_price=PRICE, market=False) == (
        Decimal("10"),
        CAP_SOURCE_EXCHANGE,
    )
    # 250 USDT at price 100 is 2.5 base, tighter than the exchange's 10.
    assert child_order_cap(
        coin(), reference_price=PRICE, market=False, max_child_notional=Decimal("250")
    ) == (Decimal("2.5"), CAP_SOURCE_CONFIGURED)
    # A configured cap looser than the exchange's changes nothing, and the
    # exchange stays named as the authority.
    assert child_order_cap(
        coin(), reference_price=PRICE, market=False, max_child_notional=Decimal("99999")
    ) == (Decimal("10"), CAP_SOURCE_EXCHANGE)
    # Market and limit ceilings are separate fields of the instrument.
    assert child_order_cap(instrument(), reference_price=PRICE, market=True) == (
        Decimal("5"),
        CAP_SOURCE_EXCHANGE,
    )
    assert child_order_cap(instrument(), reference_price=PRICE, market=False)[0] == Decimal("10")


def test_the_placeable_ceiling_is_the_cap_times_the_children_only_when_armed() -> None:
    armed = placeable_ceiling(
        coin(), reference_price=PRICE, market=False, max_children=5, enabled=True
    )
    assert (armed.aggregate_qty, armed.per_order_cap, armed.splittable, armed.reason) == (
        Decimal("50"), Decimal("10"), True, "order_split_armed",
    )
    off = placeable_ceiling(
        coin(), reference_price=PRICE, market=False, max_children=5, enabled=False
    )
    assert (off.aggregate_qty, off.splittable, off.reason) == (
        Decimal("10"), False, "order_split_disabled",
    )
    one = placeable_ceiling(
        coin(), reference_price=PRICE, market=False, max_children=1, enabled=True
    )
    assert (one.aggregate_qty, one.splittable, one.reason) == (
        Decimal("10"), False, "order_split_max_children_is_one",
    )
    # A cap that cannot hold two valid children is the honest ceiling: halving
    # it would produce children Bybit refuses for minimum notional.
    tight = placeable_ceiling(
        coin(max_qty="0.08"), reference_price=PRICE, market=False, max_children=5, enabled=True
    )
    assert (tight.aggregate_qty, tight.splittable, tight.reason) == (
        Decimal("0.08"), False, "order_split_cannot_meet_child_minimum",
    )
    # A cap below even one valid child means nothing is placeable at all, and
    # sizing must hear that as zero rather than discover it at submission.
    unusable = placeable_ceiling(
        coin(max_qty="0.02"), reference_price=PRICE, market=False, max_children=5, enabled=True
    )
    assert (unusable.aggregate_qty, unusable.reason) == (
        Decimal("0"), "child_order_cap_below_exchange_minimum",
    )


# --- 3. the split arithmetic -------------------------------------------------


@pytest.mark.parametrize(
    ("total", "expected"),
    [
        ("0.05", ["0.05"]),  # the smallest placeable order
        ("10", ["10"]),  # exactly the cap is still one order
        ("10.001", ["5.001", "5.000"]),  # one step over: two near-equal children
        ("15", ["7.5", "7.5"]),
        ("20", ["10", "10"]),
        ("20.002", ["6.668", "6.667", "6.667"]),  # the leftover step leads
        ("50", ["10", "10", "10", "10", "10"]),  # the whole armed ceiling
    ],
)
def test_children_sum_to_the_total_exactly_and_stay_inside_every_bound(
    total: str, expected: list[str]
) -> None:
    result = plan(total)
    # The strings are what reaches Bybit as ``qty``; equal value is not enough,
    # the lot-step representation has to be right too.
    assert [str(value) for value in result.quantities] == expected
    assert result.total == Decimal(total)
    minimum = minimum_child_quantity(coin(), PRICE)
    assert all(minimum <= value <= result.per_order_cap for value in result.quantities)
    # Children differ by at most one lot step: no child is a dust tail that
    # could fall under the per-order minimum on a thinner symbol.
    assert max(result.quantities) - min(result.quantities) <= Decimal("0.001")
    assert result.split is (len(expected) > 1)
    assert result.child_count == len(expected)


def test_the_configured_notional_cap_produces_more_and_smaller_children() -> None:
    result = plan("10", max_child_notional=Decimal("250"))  # cap 2.5 base
    assert [str(value) for value in result.quantities] == ["2.5", "2.5", "2.5", "2.5"]
    assert result.cap_source == CAP_SOURCE_CONFIGURED
    assert result.per_order_cap == Decimal("2.5")


def test_a_split_that_cannot_be_expressed_is_refused_never_silently_truncated() -> None:
    # One step past cap x max_children.  Capping here is exactly what the
    # reference system does; this service refuses and names the limit instead.
    with pytest.raises(OrderSplitError, match="order_split_exceeds_max_children"):
        plan("50.001")
    with pytest.raises(
        OrderSplitError, match="quantity_exceeds_single_order_cap:order_split_disabled"
    ):
        plan("11", enabled=False)
    with pytest.raises(OrderSplitError, match="order_split_quantity_invalid"):
        plan("0")
    with pytest.raises(OrderSplitError, match="child_order_cap_below_exchange_minimum"):
        plan("0.01", coin(max_qty="0.02"))


def test_the_planned_shape_is_persistable_evidence() -> None:
    row = plan("20").as_row()
    assert row["order_split_schema_version"] == ORDER_SPLIT_SCHEMA_VERSION
    assert row["order_split_state"] == SPLIT_STATE_SPLIT
    assert row["order_split_child_count"] == 2
    assert row["order_split_child_quantities"] == ["10", "10"]
    assert row["order_split_reason"] == "split_to_respect_per_order_cap"
    assert row["order_split_cap_source"] == CAP_SOURCE_EXCHANGE
    assert row["order_split_per_order_cap"] == "10"
    assert json.loads(json.dumps(row)) == row  # persisted verbatim, no Decimals
    single = plan("5").as_row()
    assert single["order_split_state"] == SPLIT_STATE_SINGLE
    assert single["order_split_reason"] == "within_single_order_cap"


# --- 4. the submission path --------------------------------------------------


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def bybit_log() -> Iterator[list[str]]:
    # The service turns propagation off on this logger, so a root-level caplog
    # would see nothing; attach to the package logger itself.
    logger = logging.getLogger("po3.bybit")
    handler = _Lines()
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler.lines
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


def split_adapter(
    tmp_path: Path,
    *,
    usdt: str = "20000",
    enabled: bool = True,
    max_children: int = 5,
    **kwargs: Any,
) -> tuple[BybitStateStore, FakeRest, BybitSpotExecutionAdapter]:
    store = BybitStateStore(tmp_path / "state.sqlite", clock_ms=lambda: 1_000_000)
    account = BybitSpotAccount(store)
    rest = FakeRest()
    rest.wallet = wallet(usdt=usdt)
    account.update_wallet(rest.wallet)
    adapter = BybitSpotExecutionAdapter(
        rest,  # type: ignore[arg-type]
        store,
        account,
        {"BTCUSDT": instrument()},
        clock_ms=lambda: 1_000_000,
        exit_slippage_multiplier=EXIT_MULT,
        max_total_cost_r=MAX_COST_R,
        balance_fallback_pct=PCT,
        order_split_enabled=enabled,
        max_child_orders=max_children,
        **kwargs,
    )
    adapter.set_private_connected(True)
    assert adapter.reconcile()["complete"] is True
    return store, rest, adapter


def buys(rest: FakeRest) -> list[dict[str, Any]]:
    return [call for call in rest.place_calls if call.get("side") == "Buy"]


def entry_rows(store: BybitStateStore, execution_id: str) -> dict[str, str]:
    return {
        str(row["order_link_id"]): str(row["status"])
        for row in store.order_rows(execution_id)
        if row["role"] == "entry"
    }


def refuse_buy_number(rest: FakeRest, ordinal: int, code: int) -> None:
    """Refuse the ``ordinal``-th BUY create (1-based); let every other pass."""

    seen = {"count": 0}

    def hook(payload: Mapping[str, Any]) -> None:
        if payload.get("side") != "Buy":
            return
        seen["count"] += 1
        if seen["count"] == ordinal:
            raise BybitAPIError(code, "refused", retryable=False)

    rest.place_hook = hook


def test_the_split_lifts_sizing_from_one_order_to_the_whole_placeable_ceiling(
    tmp_path: Path, bybit_log: list[str]
) -> None:
    store, rest, adapter = split_adapter(tmp_path)
    response = adapter.submit_approved_plan(request("LIMIT", risk_money=CEILING_BOUND_RISK))
    execution_id = str(response["execution_id"])
    # The ceiling is 5 orders x 10, and the whole 50 is placed.  Capping at one
    # order -- the reference system's behaviour -- would have executed a fifth
    # of the risk the plan approved, silently.
    placed = buys(rest)
    assert [call["qty"] for call in placed] == ["10", "10", "10", "10", "10"]
    links = [call["orderLinkId"] for call in placed]
    assert links == [_order_link(f"c{index}", execution_id) for index in range(5)]
    assert len(set(links)) == 5 and all(len(link) <= 36 for link in links)
    # Every child is a complete, individually protected order.
    assert all(call["takeProfit"] == "120" and call["stopLoss"] == "90" for call in placed)
    trade = store.trade(execution_id)
    assert trade is not None
    assert trade["entry_split_state"] == SPLIT_STATE_SPLIT
    assert trade["entry_child_count"] == 5
    assert json.loads(trade["entry_child_links_json"]) == links
    assert trade["entry_order_link"] == links[0]
    assert trade["entry_order_id"] == "order-1"  # bound to the first child only
    assert Decimal(str(trade["requested_qty"])) == Decimal("50")
    expected = json.loads(trade["expected_cost_json"])
    assert expected["sizing_mode"] == SIZING_MODE_MAX_QTY_CAP
    assert Decimal(expected["quantity"]) == Decimal("50")
    assert json.loads(trade["entry_split_json"])["order_split_child_quantities"] == ["10"] * 5
    assert entry_rows(store, execution_id) == {link: "REST_ACK" for link in links}
    assert store.reserved_quote_notional("USDT") == Decimal("5000")
    line = next(item for item in bybit_log if item.startswith("[order_split]"))
    assert "children=5 quantities=10,10,10,10,10 total=50" in line
    assert "per_order_cap=10 cap_source=exchange_max_order_qty max_children=5" in line
    assert "action=planned" in line
    store.close()


def test_without_the_split_the_same_plan_is_capped_at_one_order(tmp_path: Path) -> None:
    store, rest, adapter = split_adapter(tmp_path, enabled=False)
    response = adapter.submit_approved_plan(request("LIMIT", risk_money=CEILING_BOUND_RISK))
    execution_id = str(response["execution_id"])
    assert [call["qty"] for call in buys(rest)] == ["10"]
    trade = store.trade(execution_id)
    assert trade is not None
    assert trade["entry_split_state"] == SPLIT_STATE_SINGLE and trade["entry_child_count"] == 1
    # The historical single-order identity is untouched when nothing splits.
    assert trade["entry_order_link"] == _order_link("e", execution_id)
    assert Decimal(str(trade["requested_qty"])) == Decimal("10")
    assert store.reserved_quote_notional("USDT") == Decimal("1000")
    store.close()


def test_one_configured_child_caps_exactly_as_a_disabled_split_does(tmp_path: Path) -> None:
    # max_children=1 is the documented way to disarm the split without turning
    # the feature off; it must not become a half-armed third behaviour.
    store, rest, adapter = split_adapter(tmp_path, max_children=1)
    response = adapter.submit_approved_plan(request("LIMIT", risk_money=CEILING_BOUND_RISK))
    execution_id = str(response["execution_id"])
    assert [call["qty"] for call in buys(rest)] == ["10"]
    trade = store.trade(execution_id)
    assert trade is not None
    assert trade["entry_split_state"] == SPLIT_STATE_SINGLE
    assert trade["entry_order_link"] == _order_link("e", execution_id)
    store.close()


def test_a_plan_inside_one_order_is_identical_to_the_unsplit_path(tmp_path: Path) -> None:
    store, rest, adapter = split_adapter(tmp_path, usdt="1000")
    response = adapter.submit_approved_plan(request("LIMIT"))
    execution_id = str(response["execution_id"])
    (call,) = buys(rest)
    assert call["qty"] == "0.479"
    assert call["orderLinkId"] == _order_link("e", execution_id)
    trade = store.trade(execution_id)
    assert trade is not None
    assert trade["entry_split_state"] == SPLIT_STATE_SINGLE
    assert json.loads(trade["expected_cost_json"])["sizing_mode"] == SIZING_MODE_RISK
    assert json.loads(trade["entry_split_json"])["order_split_reason"] == "within_single_order_cap"
    store.close()


def test_a_child_refused_after_an_accepted_one_keeps_the_exposure_that_exists(
    tmp_path: Path, bybit_log: list[str]
) -> None:
    store, rest, adapter = split_adapter(tmp_path)
    refuse_buy_number(rest, 3, 170193)
    response = adapter.submit_approved_plan(request("LIMIT", risk_money=CEILING_BOUND_RISK))
    execution_id = str(response["execution_id"])
    # Submission stops at the refusal.  It does not unwind what Bybit accepted
    # (that exposure is real and protected) and does not keep pushing children
    # at a venue that just refused one.
    assert [call["qty"] for call in buys(rest)] == ["10", "10", "10"]
    trade = store.trade(execution_id)
    assert trade is not None
    assert trade["status"] != "REJECTED"
    assert trade["entry_split_state"] == SPLIT_STATE_PARTIAL
    assert trade["entry_child_count"] == 2
    # The trade now claims exactly the exposure that exists, not what it planned.
    assert Decimal(str(trade["requested_qty"])) == Decimal("20")
    assert json.loads(trade["entry_child_links_json"]) == [
        _order_link("c0", execution_id), _order_link("c1", execution_id)
    ]
    assert entry_rows(store, execution_id) == {
        _order_link("c0", execution_id): "REST_ACK",
        _order_link("c1", execution_id): "REST_ACK",
        _order_link("c2", execution_id): "Rejected",
    }
    # A refused child reserves nothing; only the two live ones do.
    assert store.reserved_quote_notional("USDT") == Decimal("2000")
    line = next(item for item in bybit_log if "action=partial_after_child_refusal" in item)
    assert "children_planned=5 children_placed=2" in line
    assert "planned_qty=50 placed_qty=20 refused_code=170193" in line
    store.close()


def test_the_first_child_is_still_the_one_that_may_be_resized_and_resent(
    tmp_path: Path, bybit_log: list[str]
) -> None:
    store, rest, adapter = split_adapter(tmp_path)
    refuse_buy_number(rest, 1, 170131)
    rest.wallet = wallet(usdt="1500")  # the exchange truth behind the refusal
    response = adapter.submit_approved_plan(request("LIMIT", risk_money=CEILING_BOUND_RISK))
    execution_id = str(response["execution_id"])
    placed = buys(rest)
    # Nothing existed when the first child was refused, so the whole entry is
    # re-sized against the refreshed wallet and re-split under a disjoint link
    # family -- no link is ever reused for a different quantity.
    assert placed[0]["orderLinkId"] == _order_link("c0", execution_id)
    resent = placed[1:]
    assert [call["orderLinkId"] for call in resent] == [
        _order_link("d0", execution_id), _order_link("d1", execution_id)
    ]
    # 1500 x 0.99 / 100.2 = 14.820 base, which needs two children of the 10 cap.
    assert [call["qty"] for call in resent] == ["7.410", "7.410"]
    trade = store.trade(execution_id)
    assert trade is not None
    assert trade["entry_order_link"] == _order_link("d0", execution_id)
    assert trade["entry_order_id"] == "order-2"  # the refused create never existed
    assert Decimal(str(trade["requested_qty"])) == Decimal("14.820")
    assert trade["entry_split_state"] == SPLIT_STATE_SPLIT and trade["entry_child_count"] == 2
    expected = json.loads(trade["expected_cost_json"])
    assert expected["sizing_mode"] == SIZING_MODE_BALANCE_FALLBACK
    assert Decimal(expected["quantity"]) == Decimal("14.820")
    assert entry_rows(store, execution_id)[_order_link("c0", execution_id)] == "Rejected"
    assert store.reserved_quote_notional("USDT") == Decimal("1482")
    retry = next(
        item for item in bybit_log if item.startswith("[entry_insufficient_balance_retry]")
    )
    assert "old_qty=50 new_qty=14.820 refreshed_available_quote=1500" in retry
    assert "action=resubmitted_once" in retry
    store.close()


def test_a_per_child_cap_below_the_exchange_minimum_refuses_before_any_order(
    tmp_path: Path,
) -> None:
    # A 1 USDT per-child notional cannot hold this symbol's 5 USDT minimum, so
    # no child is placeable at all.  Sizing hears the ceiling as zero and the
    # plan is refused by name -- it never reaches Bybit to be refused there.
    store, rest, adapter = split_adapter(tmp_path, max_child_order_notional=Decimal("1"))
    with pytest.raises(ExecutionRejected, match="quantity_below_minimum"):
        adapter.submit_approved_plan(request("LIMIT"))
    assert buys(rest) == []
    assert store.reserved_quote_notional("USDT") == Decimal("0")
    store.close()


# --- 5. every child's exchange-attached protection belongs to the one trade --
#
# Bybit creates one attached TP/SL row per filled entry order (WP2-attach), and
# the row names no parent: only the approved TP/SL pair identifies its owner.  A
# split entry is several orders carrying the same pair, so it legitimately owns
# one such row per child, each protecting that child's fill.  Adopting only the
# first left every later row "foreign" -- a live Sell locking our own base, i.e.
# an encroachment that blocked all new entries -- and a single-row duplicate
# rule would have cancelled the protection of every child but one.


def _child_fill(
    rest: FakeRest,
    adapter: BybitSpotExecutionAdapter,
    call: Mapping[str, Any],
    index: int,
    fee: str = "0.01",
) -> None:
    order = next(row for row in rest.orders if row["orderLinkId"] == call["orderLinkId"])
    adapter.on_order({**order, "orderStatus": "Filled", "cumExecQty": "10"})
    adapter.on_execution(
        {
            "execId": f"child-fill-{index}",
            "orderId": order["orderId"],
            "orderLinkId": call["orderLinkId"],
            "side": "Buy",
            "execQty": "10",
            "execPrice": "100",
            "execFee": fee,
            "feeCurrency": "BTC",
            "execTime": 1_000_100 + index,
        }
    )


def _child_protection(index: int) -> dict[str, Any]:
    # 10 bought less the 0.01 base-coin fee: each row protects exactly what its
    # own child acquired, under an exchange-generated identity of its own.
    return {
        **attached_protection_row(order_id=f"attached-{index}", qty="9.99"),
        "orderLinkId": f"23021860066293{index:05d}",
    }


def _two_child_trade(tmp_path: Path) -> tuple[BybitStateStore, FakeRest, BybitSpotExecutionAdapter, str, list]:
    store, rest, adapter = split_adapter(tmp_path, max_children=2)
    response = adapter.submit_approved_plan(request("LIMIT", risk_money=CEILING_BOUND_RISK))
    children = buys(rest)
    assert [call["qty"] for call in children] == ["10", "10"]
    # The wallet the exchange reports once both children have filled.
    rest.wallet = wallet(usdt="18000", btc="19.98")
    adapter.account.update_wallet(rest.wallet)
    return store, rest, adapter, str(response["execution_id"]), children


def _protective(store: BybitStateStore, execution_id: str) -> list[str]:
    return sorted(
        str(row["order_id"])
        for row in store.order_rows(execution_id)
        if row["role"] == "protective"
    )


@pytest.mark.parametrize("interleaved", [False, True], ids=["rows_after_fills", "row_after_each_fill"])
def test_each_child_attached_protection_row_is_adopted_and_the_rows_add_up(
    tmp_path: Path, interleaved: bool
) -> None:
    store, rest, adapter, execution_id, children = _two_child_trade(tmp_path)
    observed = adapter.foreign_activity_observed
    if interleaved:
        for index, call in enumerate(children):
            _child_fill(rest, adapter, call, index)
            assert adapter.on_order(_child_protection(index)) is True
    else:
        for index, call in enumerate(children):
            _child_fill(rest, adapter, call, index)
        assert adapter.on_order(_child_protection(0)) is True
        assert adapter.on_order(_child_protection(1)) is True

    assert _protective(store, execution_id) == ["attached-0", "attached-1"]
    trade = store.trade(execution_id)
    assert trade is not None
    assert Decimal(str(trade["managed_open_qty"])) == Decimal("19.98")
    # Two rows of 9.99 protect the 19.98 held -- not the larger of the two.
    assert Decimal(str(trade["protected_qty"])) == Decimal("19.98")
    assert trade["protection_state"] in BybitSpotExecutionAdapter.PROTECTED_STATES
    assert trade["reconciliation_state"] == "RECONCILED"
    assert store.has_ambiguity() is False
    assert adapter.foreign_activity_observed == observed
    assert adapter._foreign_encroachment() == []
    # Neither child's protection was treated as a duplicate of the other.
    assert rest.cancel_calls == []
    store.close()


@pytest.mark.parametrize(
    ("row_qty", "covered"),
    [("9.989", True), ("9.988", False)],
    ids=["each_row_floored_under_one_step", "each_row_short_by_more_than_a_step"],
)
def test_each_row_may_fall_short_of_its_own_fill_by_under_one_step(
    tmp_path: Path, row_qty: str, covered: bool
) -> None:
    # A 0.0104 base fee leaves 9.9896 acquired per child, and Bybit floors each
    # row to the 0.001 step: 9.989.  Two such rows are 0.0012 short in total --
    # more than one step, but under one step per row -- which is full cover.
    # A row short of its own fill by more than a step is a real gap.
    store, rest, adapter, execution_id, children = _two_child_trade(tmp_path)
    for index, call in enumerate(children):
        _child_fill(rest, adapter, call, index, fee="0.0104")
        adapter.on_order({**_child_protection(index), "qty": row_qty, "leavesQty": row_qty})

    trade = store.trade(execution_id)
    assert trade is not None
    assert Decimal(str(trade["managed_open_qty"])) == Decimal("19.9792")
    assert Decimal(str(trade["protected_qty"])) == Decimal(row_qty) * 2
    if covered:
        assert trade["protection_state"] in BybitSpotExecutionAdapter.PROTECTED_STATES
        assert store.has_ambiguity() is False
    else:
        assert trade["protection_state"] == "UNPROTECTED"
        assert trade["ambiguity_reason"] == "protection_quantity_below_managed_inventory"
    assert rest.cancel_calls == []
    store.close()


def test_a_restart_rebinds_every_child_protection_row_from_the_listing(tmp_path: Path) -> None:
    store, rest, adapter, execution_id, children = _two_child_trade(tmp_path)
    for index, call in enumerate(children):
        _child_fill(rest, adapter, call, index)
    # What Bybit lists after the fills: the entries are history, the two
    # attached rows are the only open orders.
    for row in [row for row in rest.orders if row.get("side") == "Buy"]:
        rest.orders.remove(row)
        rest.history.append({**row, "orderStatus": "Filled", "cumExecQty": "10"})
    rest.orders.extend([_child_protection(0), _child_protection(1)])
    restarted = BybitSpotExecutionAdapter(
        rest,  # type: ignore[arg-type]
        store,
        adapter.account,
        {"BTCUSDT": instrument()},
        clock_ms=lambda: 1_000_000,
        exit_slippage_multiplier=EXIT_MULT,
        max_total_cost_r=MAX_COST_R,
        balance_fallback_pct=PCT,
        order_split_enabled=True,
        max_child_orders=2,
    )
    restarted.set_private_connected(True)

    result = restarted.reconcile()

    assert result["complete"] is True, result
    assert result["foreign_activity"]["orders"] == 0
    assert _protective(store, execution_id) == ["attached-0", "attached-1"]
    trade = store.trade(execution_id)
    assert trade is not None
    assert Decimal(str(trade["protected_qty"])) == Decimal("19.98")
    assert trade["protection_state"] in BybitSpotExecutionAdapter.PROTECTED_STATES
    assert rest.cancel_calls == []
    # Nothing was re-sent: a restart never duplicates an order or a protection.
    assert len(rest.place_calls) == 2
    # And a second pass over the same listing changes nothing.
    assert restarted.reconcile()["complete"] is True
    assert _protective(store, execution_id) == ["attached-0", "attached-1"]
    assert len(rest.place_calls) == 2 and rest.cancel_calls == []
    store.close()


def test_a_row_beyond_the_childrens_count_is_never_absorbed(tmp_path: Path) -> None:
    store, rest, adapter, execution_id, children = _two_child_trade(tmp_path)
    for index, call in enumerate(children):
        _child_fill(rest, adapter, call, index)
        adapter.on_order(_child_protection(index))

    # Two orders can create two attached rows, not three.  An unexplained third
    # Sell carrying the same pair is not ours to adopt: it stays foreign, and
    # because it would lock base the strategy owns, it blocks new entries.
    assert adapter.on_order(_child_protection(2)) is False
    assert _protective(store, execution_id) == ["attached-0", "attached-1"]
    assert adapter.reconciliation_complete is False
    assert adapter.reconciliation_reason == "foreign_inventory_encroachment"
    assert rest.cancel_calls == []
    store.close()


def test_an_identity_bound_extra_row_blocks_without_stripping_any_childs_protection(
    tmp_path: Path,
) -> None:
    store, rest, adapter, execution_id, children = _two_child_trade(tmp_path)
    for index, call in enumerate(children):
        _child_fill(rest, adapter, call, index)
        adapter.on_order(_child_protection(index))
    trade = store.trade(execution_id)
    assert trade is not None

    # A third protective row bound to the trade by its entry identity exceeds
    # what two orders can create.  Which of the three is the extra one is not
    # knowable, so nothing is cancelled -- cancelling "all but one" would strip
    # a real child's stop -- and the trade is blocked for reconciliation.
    extra = {**_child_protection(2), "parentOrderLinkId": str(trade["entry_order_link"])}
    adapter.on_order(extra)

    assert _protective(store, execution_id) == ["attached-0", "attached-1", "attached-2"]
    assert rest.cancel_calls == []
    blocked = store.trade(execution_id)
    assert blocked is not None
    assert blocked["ambiguity_reason"] == "duplicate_active_protection:protective"
    assert adapter.reconciliation_complete is False
    store.close()
