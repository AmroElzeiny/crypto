"""Part 2 §4, §7 and §8: the realized cost of a closed trade, its error against
the expectation it was sized with, research records classified field by field,
and the managed-exposure lifecycle state published in the manifest.

Every number asserted here is recomputed in the test from the fills it was
given, never copied back out of the code under test.
"""

from __future__ import annotations

import ast
import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import pytest

from bybit_spot.account import BybitSpotAccount
from bybit_spot.cost import (
    FEE_SOURCE_ACCOUNT,
    FEE_SOURCE_FALLBACK,
    IMPACT_NOT_REQUESTED,
    IMPACT_ORDERBOOK,
    cost_error_from_expected_row,
    realized_trade_cost,
)
from bybit_spot.execution import BybitSpotExecutionAdapter
from bybit_spot.research import (
    AUTHORITATIVE,
    DERIVED,
    DIAGNOSTIC,
    FIELD_AUTHORITIES,
    RESEARCH_ONLY,
    RESEARCH_RECORD_SCHEMA_VERSION,
    STAGE_ENTRY_RESIZED,
    STAGE_ENTRY_SIZED,
    STAGE_TRADE_CLOSED,
    STAGES,
    ResearchFieldUnclassified,
    classify_payload,
    sizing_field_authority,
)
from bybit_spot.service import BybitSpotService
from bybit_spot.state import (
    MANAGED_EXPOSURE_ENTRY_WORKING,
    MANAGED_EXPOSURE_FLAT,
    MANAGED_EXPOSURE_HELD,
    MANAGED_EXPOSURE_HELD_AND_ENTRY_WORKING,
    MANAGED_EXPOSURE_STATES,
    BybitStateStore,
    managed_exposure_state,
)
from tests.test_bybit_spot_account_execution import (
    Clock,
    FakeRest,
    Quote,
    build_market_stack,
    fill_market_entry,
    instrument,
    request,
    wallet,
)
from tests.test_bybit_spot_end_to_end import EndToEndRest
from tests.test_bybit_spot_end_to_end import config as e2e_config

PACKAGE = Path(__file__).resolve().parents[1] / "bybit_spot"
EIGHT = Decimal("0.00000001")


def close_to(value: Any, expected: Decimal) -> bool:
    return abs(Decimal(str(value)) - expected) <= EIGHT


# --- §4: realized cost from real fills ----------------------------------------


def test_base_coin_fees_are_priced_at_their_own_leg_and_extra_fees_are_counted() -> None:
    realized = realized_trade_cost(
        symbol="btcusdt",
        base_coin="BTC",
        quote_coin="USDT",
        entry_fills=[
            {
                "qty": "1", "price": "101", "fee": "0.001", "fee_currency": "BTC",
                "extra_fees": [{"fee": "0.0005", "fee_currency": "BTC"}],
            }
        ],
        exit_fills=[
            {
                "qty": "0.9985", "price": "120", "fee": "0.11982", "fee_currency": "USDT",
                "extra_fees": [{"fee": "0.05", "fee_currency": "USDT"}],
            }
        ],
        planned_entry=Decimal("100"),
        planned_stop=Decimal("90"),
        planned_exit=Decimal("120"),
    )
    entry_fee = (Decimal("0.001") + Decimal("0.0005")) * Decimal("101")  # base coin, at the BUY's price
    exit_fee = Decimal("0.11982") + Decimal("0.05")
    entry_slip = (Decimal("101") - Decimal("100")) * Decimal("1")
    total = entry_fee + exit_fee + entry_slip
    assert realized.entry_fee_quote == entry_fee
    assert realized.exit_fee_quote == exit_fee
    assert realized.exit_slippage_quote == 0
    assert realized.total_quote == total
    assert close_to(realized.total_r, total / (Decimal("10") * Decimal("1")))
    assert close_to(realized.total_bps, total / Decimal("101") * Decimal("10000"))
    assert realized.fee_currencies == ("BTC", "USDT")
    # The whole net inventory (1 - 0.0015 BTC of fees) was sold: complete.
    assert realized.complete is True and realized.incomplete_reason == ""


@pytest.mark.parametrize(
    "exit_qty,complete,reason",
    [("0.999", True, ""), ("0.5", False, "exit_partial"), ("0.9989", False, "exit_partial")],
)
def test_a_close_is_complete_when_it_sells_the_inventory_the_buy_left(
    exit_qty: str, complete: bool, reason: str
) -> None:
    # A Spot BUY of 1 BTC with a 0.001 BTC fee leaves 0.999 BTC.  Selling all
    # of it is a full close; measuring against the gross 1 BTC would call
    # every fully closed Spot trade partial.
    realized = realized_trade_cost(
        symbol="BTCUSDT", base_coin="BTC", quote_coin="USDT",
        entry_fills=[{"qty": "1", "price": "100", "fee": "0.001", "fee_currency": "BTC"}],
        exit_fills=[{"qty": exit_qty, "price": "110", "fee": "0.1", "fee_currency": "USDT"}],
        planned_entry=Decimal("100"), planned_stop=Decimal("90"), planned_exit=Decimal("110"),
    )
    assert realized.complete is complete
    assert realized.incomplete_reason == reason


@pytest.mark.parametrize(
    "exit_qty,step,complete,residue",
    [
        ("0.9985", "0.001", True, "0.0005"),  # dust: less than one step left
        ("0.998", "0.001", False, "0.001"),  # a whole step is sellable: partial
        ("0.9985", "0", False, "0.0005"),  # no step known: nothing is excused
        ("0.999", "0.001", True, "0"),
    ],
)
def test_a_residue_below_one_quantity_step_is_complete_and_still_published(
    exit_qty: str, step: str, complete: bool, residue: str
) -> None:
    realized = realized_trade_cost(
        symbol="BTCUSDT", base_coin="BTC", quote_coin="USDT",
        entry_fills=[{"qty": "1", "price": "100", "fee": "0.001", "fee_currency": "BTC"}],
        exit_fills=[{"qty": exit_qty, "price": "110", "fee": "0.1", "fee_currency": "USDT"}],
        planned_entry=Decimal("100"), planned_stop=Decimal("90"), planned_exit=Decimal("110"),
        residue_tolerance=Decimal(step),
    )
    assert realized.complete is complete
    assert realized.incomplete_reason == ("" if complete else "exit_partial")
    assert realized.residue_quantity == Decimal(residue)
    assert Decimal(realized.as_row()["realized_residue_qty"]) == Decimal(residue)


def test_an_exit_without_a_planned_price_does_not_measure_slippage_against_the_stop() -> None:
    common: dict[str, Any] = dict(
        symbol="BTCUSDT", base_coin="BTC", quote_coin="USDT",
        entry_fills=[{"qty": "1", "price": "100", "fee": "0", "fee_currency": "USDT"}],
        exit_fills=[{"qty": "1", "price": "105", "fee": "0", "fee_currency": "USDT"}],
        planned_entry=Decimal("100"), planned_stop=Decimal("90"),
    )
    measured = realized_trade_cost(**common)
    unmeasured = realized_trade_cost(**common, measure_exit_slippage=False)
    # Measured against the stop, a sell at 105 would be a 15 quote "gain".
    assert measured.exit_slippage_quote == Decimal("-15")
    assert unmeasured.exit_slippage_quote == 0
    assert unmeasured.total_quote == 0


# --- §4: the error against the persisted expectation --------------------------


def _round_trip(entry_qty: str = "1", exit_qty: str | None = "1"):
    return realized_trade_cost(
        symbol="BTCUSDT", base_coin="BTC", quote_coin="USDT",
        entry_fills=[{"qty": entry_qty, "price": "100", "fee": "0.1", "fee_currency": "USDT"}],
        exit_fills=[] if exit_qty is None else [
            {"qty": exit_qty, "price": "100", "fee": "0.1", "fee_currency": "USDT"}
        ],
        planned_entry=Decimal("100"), planned_stop=Decimal("90"), planned_exit=Decimal("100"),
    )


EXPECTED_ROW = {
    "quantity": "2",
    "expected_total_cost_quote": "0.3",
    "expected_total_cost_bps": "15",
    "expected_total_cost_r": "0.015",
}


def test_the_quote_error_scales_the_expectation_to_the_filled_quantity() -> None:
    realized = _round_trip()
    error = cost_error_from_expected_row(EXPECTED_ROW, realized)
    # Planned for 2, filled 1: the expectation for what actually traded is 0.15.
    scaled = Decimal("0.3") * Decimal("1") / Decimal("2")
    assert close_to(error["expected_scaled_total_cost_quote"], scaled)
    assert close_to(error["cost_error_quote"], realized.total_quote - scaled)
    assert close_to(error["cost_error_bps"], realized.total_bps - Decimal("15"))
    assert close_to(error["cost_error_r"], realized.total_r - Decimal("0.015"))
    assert close_to(error["cost_error_ratio"], realized.total_quote / scaled)
    assert error["cost_error_classification"] == RESEARCH_ONLY
    assert error["cost_error_complete"] is True
    assert error["cost_error_incomplete_reason"] == ""


@pytest.mark.parametrize(
    "row,reason",
    [
        ({"quantity": "2"}, "expected_cost_missing:expected_total_cost_quote,expected_total_cost_bps,expected_total_cost_r"),
        ({**EXPECTED_ROW, "quantity": "0"}, "expected_cost_missing:quantity"),
        ({}, "expected_cost_missing:expected_total_cost_quote,expected_total_cost_bps,expected_total_cost_r,quantity"),
    ],
)
def test_a_missing_expectation_is_named_and_never_computed_as_zero(
    row: dict[str, str], reason: str
) -> None:
    error = cost_error_from_expected_row(row, _round_trip())
    assert error["cost_error_incomplete_reason"] == reason
    assert error["cost_error_complete"] is False
    for key in (
        "expected_scaled_total_cost_quote", "cost_error_quote", "cost_error_bps",
        "cost_error_r", "cost_error_ratio",
    ):
        assert error[key] == "", key


def test_an_incomplete_realized_cost_marks_the_error_incomplete_with_its_reason() -> None:
    error = cost_error_from_expected_row(EXPECTED_ROW, _round_trip(exit_qty=None))
    assert error["cost_error_complete"] is False
    assert error["cost_error_incomplete_reason"] == "realized_cost_incomplete:exit_not_filled"
    assert error["cost_error_quote"] != ""


# --- §8: the classification is closed and enforced ----------------------------


def test_the_authority_vocabulary_and_stages_are_closed() -> None:
    assert FIELD_AUTHORITIES == (AUTHORITATIVE, DERIVED, DIAGNOSTIC, RESEARCH_ONLY)
    assert set(FIELD_AUTHORITIES) == {"authoritative", "derived", "diagnostic", "research_only"}
    assert STAGES == ("entry_sized", "entry_resized_after_insufficient_balance", "trade_closed")


@pytest.mark.parametrize(
    "payload,authority,message",
    [
        ({"a": 1}, {}, "unclassified=a"),
        ({}, {"a": DERIVED}, "stale=a"),
        ({"a": 1}, {"a": "trusted"}, "invalid=a"),
    ],
)
def test_a_payload_that_cannot_be_classified_exactly_is_refused(
    payload: dict[str, Any], authority: dict[str, str], message: str
) -> None:
    with pytest.raises(ResearchFieldUnclassified, match=message):
        classify_payload(payload, authority)


def test_fee_dependent_figures_are_diagnostic_when_the_fee_rate_is_the_fallback() -> None:
    row = {
        "fee_rate_source": FEE_SOURCE_ACCOUNT,
        "impact_source": IMPACT_ORDERBOOK,
        "taker_fee_rate": "0.001",
        "expected_total_cost_r": "0.1",
        "qty_by_risk": "1",
        "expected_impact_quote": "0.01",
        "quantity": "1",
        "expected_entry_price": "100",
    }
    real = sizing_field_authority(row)
    assert real["taker_fee_rate"] == AUTHORITATIVE
    assert real["expected_total_cost_r"] == DERIVED
    assert real["qty_by_risk"] == DERIVED
    assert real["expected_impact_quote"] == DERIVED
    substitute = sizing_field_authority(
        {**row, "fee_rate_source": FEE_SOURCE_FALLBACK, "impact_source": IMPACT_NOT_REQUESTED}
    )
    for key in ("taker_fee_rate", "expected_total_cost_r", "qty_by_risk", "expected_impact_quote"):
        assert substitute[key] == DIAGNOSTIC, key
    # What was sent does not depend on the fee rate's provenance.
    assert substitute["quantity"] == AUTHORITATIVE
    assert substitute["expected_entry_price"] == AUTHORITATIVE


# --- the adapter, end to end through a real close -----------------------------


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def research_log() -> Iterator[list[str]]:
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


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[tuple[BybitStateStore, FakeRest, BybitSpotExecutionAdapter]]:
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
    yield store, rest, adapter
    store.close()


ENTRY_QTY = Decimal("0.5")
ENTRY_PRICE = Decimal("100")
ENTRY_FEE_BTC = Decimal("0.0001")
HELD = ENTRY_QTY - ENTRY_FEE_BTC


def _open_filled_and_protected(
    rest: FakeRest, adapter: BybitSpotExecutionAdapter, store: BybitStateStore
) -> dict[str, Any]:
    response = adapter.submit_approved_plan(request())
    order_id = str(response["order_id"])
    order = next(row for row in rest.orders if row["orderId"] == order_id)
    adapter.on_order({**order, "orderStatus": "PartiallyFilled", "cumExecQty": str(ENTRY_QTY)})
    adapter.on_execution(
        {
            "execId": "entry-fill", "orderId": order_id, "orderLinkId": str(response["order_link_id"]),
            "side": "Buy", "execQty": str(ENTRY_QTY), "execPrice": str(ENTRY_PRICE),
            "execFee": str(ENTRY_FEE_BTC), "feeCurrency": "BTC", "execTime": 1_000_100,
        }
    )
    trade = store.trade(str(response["execution_id"]))
    assert trade is not None
    for role, kind in (("tp", "TakeProfit"), ("sl", "StopLoss")):
        adapter.on_order(
            {
                "orderId": f"{role}-id", "orderLinkId": trade[f"{role}_order_link"],
                "parentOrderLinkId": trade["entry_order_link"], "stopOrderType": kind,
                "side": "Sell", "orderStatus": "New", "qty": str(HELD), "cumExecQty": "0",
            }
        )
    return trade


def _exit(adapter: BybitSpotExecutionAdapter, trade: dict[str, Any], role: str, exec_id: str,
          qty: Decimal, price: str, fee: str, *, extra: list[dict[str, str]] | None = None) -> bool:
    event: dict[str, Any] = {
        "execId": exec_id, "orderId": f"{role}-id", "orderLinkId": trade[f"{role}_order_link"],
        "side": "Sell", "execQty": str(qty), "execPrice": price, "execFee": fee,
        "feeCurrency": "USDT", "execTime": 1_000_200,
    }
    if extra is not None:
        event["extraFees"] = extra
    return adapter.on_execution(event)


def test_a_take_profit_close_persists_the_realized_cost_and_its_error(stack, research_log) -> None:
    store, rest, adapter = stack
    trade = _open_filled_and_protected(rest, adapter, store)
    execution_id = str(trade["execution_id"])
    expected_row = json.loads(trade["expected_cost_json"])
    assert store.trade(execution_id)["realized_cost_json"] == "{}"

    assert _exit(adapter, trade, "tp", "tp-fill", HELD, "120", "0.05") is True
    closed = store.trade(execution_id)
    assert closed["status"] == "CLOSED"
    realized = json.loads(closed["realized_cost_json"])
    error = json.loads(closed["cost_error_json"])

    entry_reference = Decimal(expected_row["expected_entry_price"])
    entry_fee = ENTRY_FEE_BTC * ENTRY_PRICE
    entry_slip = (ENTRY_PRICE - entry_reference) * ENTRY_QTY
    total = entry_fee + Decimal("0.05") + entry_slip  # a fill at the TP price: no exit slippage
    assert realized["entry_reference_price"] == expected_row["expected_entry_price"]
    assert realized["entry_reference_source"] == "sizing_entry_price"
    assert realized["exit_role"] == "tp"
    assert realized["exit_reference_source"] == "take_profit_limit_price"
    assert Decimal(realized["exit_reference_price"]) == Decimal("120")
    assert close_to(realized["realized_entry_fee_quote"], entry_fee)
    assert close_to(realized["realized_exit_slippage_quote"], Decimal("0"))
    assert close_to(realized["realized_total_cost_quote"], total)
    assert realized["realized_cost_complete"] is True
    assert realized["realized_fee_currencies"] == "BTC,USDT"
    assert (realized["entry_fill_count"], realized["exit_fill_count"]) == (1, 1)

    scaled = Decimal(expected_row["expected_total_cost_quote"]) * ENTRY_QTY / Decimal(expected_row["quantity"])
    assert close_to(error["expected_scaled_total_cost_quote"], scaled)
    assert close_to(error["cost_error_quote"], total - scaled)
    assert error["cost_error_classification"] == RESEARCH_ONLY
    assert error["cost_error_complete"] is True

    line = next(line for line in research_log if line.startswith("[trade_cost_realized]"))
    assert f"execution_id={execution_id}" in line and line.endswith("authority=research_only")

    records = {record["stage"]: record for record in store.research_records(execution_id=execution_id)}
    assert set(records) == {STAGE_ENTRY_SIZED, STAGE_TRADE_CLOSED}
    for record in records.values():
        assert record["schema_version"] == RESEARCH_RECORD_SCHEMA_VERSION
        assert set(record["field_authority"]) == set(record["payload"])
        assert set(record["field_authority"].values()) <= set(FIELD_AUTHORITIES)
    sized = records[STAGE_ENTRY_SIZED]
    assert sized["payload"] == expected_row
    closed_record = records[STAGE_TRADE_CLOSED]
    assert closed_record["payload"] == {**realized, **error}
    authority = closed_record["field_authority"]
    for key in (
        "cost_error_quote", "cost_error_bps", "cost_error_r", "cost_error_ratio",
        "expected_scaled_total_cost_quote", "expected_total_cost_bps", "expected_total_cost_r",
    ):
        assert authority[key] == RESEARCH_ONLY, key
    assert authority["realized_total_cost_quote"] == DERIVED
    assert authority["realized_fee_currencies"] == AUTHORITATIVE
    assert not any(line.startswith("[research_record_failed]") for line in research_log)


def test_the_real_sizing_row_is_fully_classified_and_its_fallback_fees_demoted(stack) -> None:
    store, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    execution_id = str(response["execution_id"])
    row = json.loads(store.trade(execution_id)["expected_cost_json"])
    authority = classify_payload(row, sizing_field_authority(row))  # no field left unlabelled
    assert set(authority) == set(row)
    # This adapter was built without an account fee book.
    assert row["fee_rate_source"] == FEE_SOURCE_FALLBACK
    for key in ("taker_fee_rate", "expected_total_cost_quote", "actual_risk_quote", "per_base_cost"):
        assert authority[key] == DIAGNOSTIC, key
    for key in ("quantity", "requested_risk_quote", "max_total_cost_r", "expected_entry_price", "expected_stop_price"):
        assert authority[key] == AUTHORITATIVE, key


def test_a_resized_entry_records_both_sizings_under_their_own_stage(tmp_path: Path) -> None:
    from tests.test_bybit_spot_order_split import CEILING_BOUND_RISK, refuse_buy_number, split_adapter

    store, rest, adapter = split_adapter(tmp_path)
    refuse_buy_number(rest, 1, 170131)
    rest.wallet = wallet(usdt="1500")
    response = adapter.submit_approved_plan(request("LIMIT", risk_money=CEILING_BOUND_RISK))
    execution_id = str(response["execution_id"])
    records = {record["stage"]: record for record in store.research_records(execution_id=execution_id)}
    assert set(records) == {STAGE_ENTRY_SIZED, STAGE_ENTRY_RESIZED}
    # The first record is the sizing that was refused, the second the one that
    # was resent -- and only the second is what the ledger now carries.
    assert Decimal(records[STAGE_ENTRY_SIZED]["payload"]["quantity"]) == Decimal("50")
    resized = records[STAGE_ENTRY_RESIZED]
    assert resized["payload"] == json.loads(store.trade(execution_id)["expected_cost_json"])
    assert Decimal(resized["payload"]["quantity"]) == Decimal("14.820")
    assert set(resized["field_authority"]) == set(resized["payload"])
    store.close()


def test_a_stop_close_measures_exit_slippage_against_the_stop_trigger(stack) -> None:
    store, rest, adapter = stack
    trade = _open_filled_and_protected(rest, adapter, store)
    assert _exit(adapter, trade, "sl", "sl-fill", HELD, "89.5", "0.04") is True
    realized = json.loads(store.trade(str(trade["execution_id"]))["realized_cost_json"])
    assert realized["exit_role"] == "sl"
    assert realized["exit_reference_source"] == "stop_trigger_price"
    assert close_to(realized["realized_exit_slippage_quote"], (Decimal("90") - Decimal("89.5")) * HELD)


def test_a_mixed_exit_is_not_measured_against_either_planned_price(stack) -> None:
    store, rest, adapter = stack
    trade = _open_filled_and_protected(rest, adapter, store)
    execution_id = str(trade["execution_id"])
    first = Decimal("0.2")
    assert _exit(adapter, trade, "tp", "tp-part", first, "120", "0.02") is True
    # Not closed yet: nothing is measured from half a round trip.
    assert store.trade(execution_id)["status"] == "EXIT_PARTIAL"
    assert store.trade(execution_id)["realized_cost_json"] == "{}"
    assert _exit(adapter, trade, "sl", "sl-rest", HELD - first, "89", "0.03") is True
    realized = json.loads(store.trade(execution_id)["realized_cost_json"])
    assert realized["exit_role"] == "sl,tp"
    assert realized["exit_reference_price"] == ""
    assert realized["exit_reference_source"] == "unmeasured_mixed_or_unattributed_exit"
    assert close_to(realized["realized_exit_slippage_quote"], Decimal("0"))
    assert realized["exit_fill_count"] == 2


def test_a_closed_trade_is_measured_once_and_a_replayed_fill_changes_nothing(stack, monkeypatch) -> None:
    store, rest, adapter = stack
    trade = _open_filled_and_protected(rest, adapter, store)
    execution_id = str(trade["execution_id"])
    assert _exit(adapter, trade, "tp", "tp-fill", HELD, "120", "0.05") is True
    first = store.trade(execution_id)
    assert _exit(adapter, trade, "tp", "tp-fill", HELD, "120", "0.05") is False  # duplicate execId
    reads: list[str] = []
    monkeypatch.setattr(store, "trade_fills", lambda eid: reads.append(eid) or [])
    adapter._record_realized_cost_if_closed(execution_id)
    assert reads == []  # the stored measurement is final; the fills are not re-read
    again = store.trade(execution_id)
    assert again["realized_cost_json"] == first["realized_cost_json"]
    assert again["cost_error_json"] == first["cost_error_json"]


def test_extra_fees_recorded_on_the_ledger_reach_the_realized_cost(stack) -> None:
    store, rest, adapter = stack
    trade = _open_filled_and_protected(rest, adapter, store)
    execution_id = str(trade["execution_id"])
    extra = [{"feeCoin": "USDT", "fee": "0.01", "feeType": "GST"}]
    assert _exit(adapter, trade, "tp", "tp-fill", HELD, "120", "0.05", extra=extra) is True
    fills = store.trade_fills(execution_id)
    assert fills[1]["extra_fees"] == [{"fee": "0.01", "fee_currency": "USDT"}]
    realized = json.loads(store.trade(execution_id)["realized_cost_json"])
    assert close_to(realized["realized_exit_fee_quote"], Decimal("0.06"))


def test_an_unclassified_field_is_refused_before_it_reaches_the_ledger(stack, research_log) -> None:
    store, rest, adapter = stack
    written = adapter._write_research(
        execution_id="exec-unlabelled", symbol="BTCUSDT", stage=STAGE_TRADE_CLOSED,
        payload={"new_field": "1"}, authority={},
    )
    assert written is False
    assert store.research_records(execution_id="exec-unlabelled") == []
    failure = next(line for line in research_log if line.startswith("[research_record_failed]"))
    assert "research_field_authority_invalid:unclassified=new_field" in failure


def test_a_research_write_failure_is_logged_and_never_blocks_the_entry(
    stack, research_log, monkeypatch
) -> None:
    store, rest, adapter = stack

    def refuse(**_kwargs: Any) -> None:
        raise RuntimeError("research store unavailable")

    monkeypatch.setattr(store, "record_research", refuse)
    response = adapter.submit_approved_plan(request())
    assert store.trade(str(response["execution_id"])) is not None
    assert any(call.get("side") == "Buy" for call in rest.place_calls)
    failure = next(line for line in research_log if line.startswith("[research_record_failed]"))
    assert "stage=entry_sized" in failure and "RuntimeError:research store unavailable" in failure


def test_a_measurement_failure_is_logged_and_never_breaks_fill_handling(
    stack, research_log, monkeypatch
) -> None:
    store, rest, adapter = stack
    trade = _open_filled_and_protected(rest, adapter, store)

    def broken(_execution_id: str) -> list[dict[str, Any]]:
        raise RuntimeError("fills unreadable")

    monkeypatch.setattr(store, "trade_fills", broken)
    assert _exit(adapter, trade, "tp", "tp-fill", HELD, "120", "0.05") is True
    closed = store.trade(str(trade["execution_id"]))
    assert closed["status"] == "CLOSED"
    assert store.managed_open_quantity("BTCUSDT") == 0
    assert closed["realized_cost_json"] == "{}"
    assert any(line.startswith("[trade_cost_realized_failed]") for line in research_log)


def test_a_child_reusing_the_entry_link_is_attributed_by_its_own_order_id(stack) -> None:
    # Bybit may give an exchange-created child its parent's orderLinkId.  The
    # link alone would call this SELL an entry fill; the order id says otherwise.
    store, rest, adapter = stack
    response = adapter.submit_approved_plan(request())
    execution_id = str(response["execution_id"])
    order_id = str(response["order_id"])
    order = next(row for row in rest.orders if row["orderId"] == order_id)
    adapter.on_order({**order, "orderStatus": "PartiallyFilled", "cumExecQty": "0.2"})
    adapter.on_execution({
        "execId": "shared-entry", "orderId": order_id, "orderLinkId": str(response["order_link_id"]),
        "side": "Buy", "execQty": "0.2", "execPrice": "100", "execFee": "0.0001",
        "feeCurrency": "BTC", "execTime": 1_000_100,
    })
    trade = store.trade(execution_id)
    adapter.on_order({
        "orderId": "shared-link-oco", "orderLinkId": trade["entry_order_link"],
        "orderFilter": "OcoOrder", "stopOrderType": "OcoOrder", "side": "Sell",
        "orderStatus": "New", "qty": "0.1999", "cumExecQty": "0", "takeProfit": "120", "stopLoss": "90",
    })
    assert adapter.on_execution({
        "execId": "shared-exit", "orderId": "shared-link-oco", "orderLinkId": trade["entry_order_link"],
        "side": "Sell", "execQty": "0.1999", "execPrice": "120", "execFee": "0", "feeCurrency": "USDT",
        "execTime": 1_000_200,
    }) is True
    fills = store.trade_fills(execution_id)
    assert [(fill["side"], fill["role"]) for fill in fills] == [("Buy", "entry"), ("Sell", "protective")]
    realized = json.loads(store.trade(execution_id)["realized_cost_json"])
    # An OCO child does not say which leg filled; that is recorded, not guessed.
    assert realized["exit_role"] == "protective"
    assert realized["exit_reference_source"] == "unmeasured_mixed_or_unattributed_exit"
    assert realized["realized_cost_complete"] is True


def test_trade_fills_attribute_each_fill_to_its_own_order_role(stack) -> None:
    store, rest, adapter = stack
    trade = _open_filled_and_protected(rest, adapter, store)
    _exit(adapter, trade, "tp", "tp-fill", HELD, "120", "0.05")
    fills = store.trade_fills(str(trade["execution_id"]))
    assert [(fill["side"], fill["role"]) for fill in fills] == [("Buy", "entry"), ("Sell", "tp")]
    assert fills[0]["fee_currency"] == "BTC" and fills[0]["extra_fees"] == []


# --- no authority path reads what research writes -----------------------------


def _exit_leaving_dust(tmp_path: Path, bid: str, exit_fee: str, *, order_first: bool = True):
    """Market entry of 0.501 BTC (fee 0.0005 BTC), then a sell of 0.500 fills.

    The sell is whatever the adapter has working at ``bid``: above the target
    the strategy's own take-profit market sell, below the stop the native stop
    it installed after the fill.  The 0.0005 BTC the buy fee left behind is
    below the 0.001 quantity step, so no order can sell it: the exit is
    complete but the status stays EXIT_PARTIAL, and only settling the dust
    ends the trade.
    """

    clock, quote = Clock(), Quote()
    store, _, rest, adapter = build_market_stack(tmp_path, clock=clock, quote=quote)
    response = adapter.submit_approved_plan(request("MARKET"))
    fill_market_entry(rest, adapter, response, qty="0.501")
    clock.advance(1_500)
    adapter.maintain()
    execution_id = str(response["execution_id"])
    quote.set(bid, str(Decimal(bid) + Decimal("0.1")))
    clock.advance(2_000)
    adapter.maintain()
    sell = rest.place_calls[-1]
    assert sell["side"] == "Sell" and sell["orderType"] == "Market" and sell["qty"] == "0.500"
    exit_row = next(row for row in rest.orders if row["orderLinkId"] == sell["orderLinkId"])

    def order_event() -> None:
        exit_row.update({"orderStatus": "Filled", "cumExecQty": "0.500"})
        adapter.on_order(dict(exit_row))

    if order_first:
        order_event()
    adapter.on_execution(
        {
            "execId": "strategy-exit", "orderId": exit_row["orderId"], "symbol": "BTCUSDT",
            "orderLinkId": sell["orderLinkId"], "side": "Sell", "execQty": "0.500",
            "execPrice": bid, "execFee": exit_fee, "feeCurrency": "USDT", "execTime": 1_005_000,
        }
    )
    if not order_first:
        return store, adapter, clock, execution_id, order_event
    return store, adapter, clock, execution_id


def _unmeasured(trade: dict[str, Any]) -> bool:
    return str(trade.get("realized_cost_json") or "{}") in {"", "{}"}


@pytest.mark.parametrize(
    "bid,exit_fee,role,source,reference,exit_slip",
    [
        # Strategy take-profit: priced by a decision that is not persisted.
        ("121", "0.06", "exit", "unmeasured_strategy_exit_decision_price_not_persisted", "", "0"),
        # Native stop: slipped (90 - 89) x 0.500 below its trigger.
        ("89", "0.0445", "sl", "stop_trigger_price", "90", "0.5"),
    ],
)
def test_an_exit_that_leaves_dust_is_measured_when_the_dust_settles(
    tmp_path: Path, research_log, bid: str, exit_fee: str, role: str, source: str,
    reference: str, exit_slip: str,
) -> None:
    store, adapter, clock, execution_id = _exit_leaving_dust(tmp_path, bid, exit_fee)
    try:
        # The fill event itself settles the dust (the stream re-verifies
        # protection), and settling it is what ends the trade.
        trade = store.trade(execution_id)
        assert trade["status"] == "EXIT_PARTIAL"  # Spot never sells the dust
        assert trade["protection_state"] == "DUST_BELOW_QTY_STEP"
        assert store.open_trades() == []

        realized = json.loads(trade["realized_cost_json"])
        assert Decimal(realized["realized_residue_qty"]) == Decimal("0.0005")
        assert realized["realized_cost_complete"] is True
        assert realized["realized_cost_incomplete_reason"] == ""
        assert realized["exit_role"] == role
        assert realized["exit_reference_source"] == source
        assert realized["exit_reference_price"] == reference
        assert Decimal(realized["realized_exit_slippage_quote"]) == Decimal(exit_slip)
        assert (realized["entry_fill_count"], realized["exit_fill_count"]) == (1, 1)

        expected = json.loads(trade["expected_cost_json"])
        assert realized["entry_reference_source"] == "sizing_entry_price"
        sizing_entry = Decimal(expected["expected_entry_price"])
        entry_fee = Decimal("0.0005") * Decimal("99.6")  # base-coin fee at the buy price
        entry_slip = (Decimal("99.6") - sizing_entry) * Decimal("0.501")
        total = entry_fee + Decimal(exit_fee) + entry_slip + Decimal(exit_slip)
        assert close_to(realized["realized_total_cost_quote"], total)

        error = json.loads(trade["cost_error_json"])
        assert error["cost_error_complete"] is True
        assert error["cost_error_classification"] == RESEARCH_ONLY

        closed = [
            record for record in store.research_records(execution_id=execution_id)
            if record["stage"] == STAGE_TRADE_CLOSED
        ]
        assert len(closed) == 1
        assert closed[0]["field_authority"]["realized_residue_qty"] == DERIVED
        assert any("[trade_cost_realized]" in line and "residue_qty=0.0005" in line
                   and "status=EXIT_PARTIAL" in line for line in research_log)

        # Measured once: a later maintenance pass changes nothing.
        before = trade["realized_cost_json"]
        clock.advance(2_000)
        adapter.maintain()
        assert store.trade(execution_id)["realized_cost_json"] == before
    finally:
        store.close()


@pytest.mark.parametrize("bid,exit_fee", [("121", "0.06"), ("89", "0.0445")])
def test_dust_settled_by_a_late_order_event_is_measured_by_that_event(
    tmp_path: Path, bid: str, exit_fee: str
) -> None:
    """The fill can land before its order's terminal state.

    Then the fill event leaves the exit order active, so the trade is still
    open and must not be measured; the late order event is what settles the
    dust, and no further fill event will ever arrive to measure it.
    """

    store, adapter, clock, execution_id, order_event = _exit_leaving_dust(
        tmp_path, bid, exit_fee, order_first=False
    )
    try:
        assert store.trade(execution_id)["status"] == "EXIT_PARTIAL"
        assert [row["execution_id"] for row in store.open_trades()] == [execution_id]
        assert _unmeasured(store.trade(execution_id))

        order_event()
        trade = store.trade(execution_id)
        assert trade["protection_state"] == "DUST_BELOW_QTY_STEP"
        assert store.open_trades() == []
        realized = json.loads(trade["realized_cost_json"])
        assert Decimal(realized["realized_residue_qty"]) == Decimal("0.0005")
        assert realized["realized_cost_complete"] is True
    finally:
        store.close()


def test_dust_that_is_still_open_is_not_measured(tmp_path: Path) -> None:
    """Dust with an unresolved identity is still in the open set: not over yet."""

    store, adapter, clock, execution_id = _exit_leaving_dust(tmp_path, "121", "0.06")
    try:
        clock.advance(2_000)
        adapter.maintain()
        assert not _unmeasured(store.trade(execution_id))

        store.update_trade(
            execution_id, realized_cost_json="{}", cost_error_json="{}", reconciliation_state="AMBIGUOUS"
        )
        assert [row["execution_id"] for row in store.open_trades()] == [execution_id]
        adapter._record_realized_cost_if_closed(execution_id)
        assert _unmeasured(store.trade(execution_id))

        store.update_trade(execution_id, reconciliation_state="RECONCILED")
        adapter._record_realized_cost_if_closed(execution_id)
        assert not _unmeasured(store.trade(execution_id))
    finally:
        store.close()


def _name_uses(names: set[str]) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []

    def visit(module: str, node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else scope
            if isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value in names:
                found.append((module, scope, child.value))
            elif isinstance(child, ast.keyword) and child.arg in names:
                found.append((module, scope, str(child.arg)))
            elif isinstance(child, ast.Attribute) and child.attr in names:
                found.append((module, scope, child.attr))
            visit(module, child, inner)

    for path in sorted(PACKAGE.glob("*.py")):
        visit(path.name, ast.parse(path.read_text(encoding="utf-8")), "<module>")
    return found


def test_realized_cost_columns_are_touched_only_by_the_ledger_and_the_measurement() -> None:
    uses = _name_uses({"realized_cost_json", "cost_error_json"})
    assert any(module == "execution.py" for module, _, _ in uses)
    outside = [use for use in uses if use[0] != "state.py"]
    assert outside and all(
        (module, scope) == ("execution.py", "_record_realized_cost_if_closed") for module, scope, _ in outside
    ), outside


def test_research_records_are_written_by_one_wrapper_and_read_by_nothing_in_the_package() -> None:
    writers = [use for use in _name_uses({"record_research"}) if use[0] != "state.py"]
    assert writers == [("execution.py", "_write_research", "record_research")]
    readers = [use for use in _name_uses({"research_records"}) if use[0] != "state.py"]
    assert readers == []


# --- §7: the managed-exposure lifecycle state ---------------------------------


@pytest.mark.parametrize(
    "held,working,state",
    [
        (False, False, MANAGED_EXPOSURE_FLAT),
        (False, True, MANAGED_EXPOSURE_ENTRY_WORKING),
        (True, False, MANAGED_EXPOSURE_HELD),
        (True, True, MANAGED_EXPOSURE_HELD_AND_ENTRY_WORKING),
    ],
)
def test_the_manifest_publishes_one_state_derived_from_the_two_ledger_facts(
    tmp_path: Path, monkeypatch, held: bool, working: bool, state: str
) -> None:
    assert managed_exposure_state(held, working) == state
    assert state in MANAGED_EXPOSURE_STATES and len(set(MANAGED_EXPOSURE_STATES)) == 4
    cfg = e2e_config(tmp_path)
    service = BybitSpotService(cfg, rest=EndToEndRest())  # type: ignore[arg-type]
    try:
        service.refresh_universe()
        path = cfg.bus_root / "bybit" / "active_universe.json"
        assert json.loads(path.read_text(encoding="utf-8"))["symbols"][0]["managed_exposure_state"] == (
            MANAGED_EXPOSURE_FLAT
        )
        monkeypatch.setattr(
            service.store,
            "exposure_by_symbol",
            lambda: {
                "BTCUSDT": {
                    "managed_qty": "0.1" if held else "0",
                    "has_managed_exposure": held,
                    "has_active_entry_order": working,
                }
            },
        )
        service.publish_manifest()
        row = json.loads(path.read_text(encoding="utf-8"))["symbols"][0]
        assert (row["has_managed_exposure"], row["has_active_entry_order"]) == (held, working)
        assert row["managed_exposure_state"] == state
    finally:
        service.close()
