"""Weak-trade management (the MT5 PenaltyWatcher on Spot) and closed-trade records.

Three layers, each pinned on its own:

* ``bybit_spot.penalty`` -- the pure evaluator, checked against the MT5
  ``PenaltyWatcher::Tick`` semantics it ports;
* the execution adapter -- a reduction really cancels the protection, sells the
  planned quantity and re-protects the remainder, and a finished trade is
  recorded exactly once;
* the EA contract -- the request the EA writes carries the trade key and the
  exact management block Python validates.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

from bybit_spot import penalty
from bybit_spot.account import BybitSpotAccount
from bybit_spot.config import BybitConfig, startup_banner
from bybit_spot.execution import BybitSpotExecutionAdapter, ExecutionRejected
from bybit_spot.rest import BybitDeadlineExceeded
from bybit_spot.state import BybitStateStore
from tests.mql_sources import mql_include_root
from tests.test_bybit_spot_account_execution import (
    Clock,
    FakeRest,
    Quote,
    _fill_entry,
    _plain_sells,
    attached_protection_row,
    fill_market_entry,
    instrument,
    request,
    stop_payloads,
    wallet,
)


MINUTE = 60_000
ENTRY_FILL_MS = 1_000_100  # execTime of every entry fill in the shared harness
FAR_EXPIRY_MS = 10**13


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class KlineRest(FakeRest):
    """FakeRest plus the public kline read closed-bar confirmation uses."""

    def __init__(self) -> None:
        super().__init__()
        self.kline_rows: list[list[str]] = []
        self.kline_calls: list[dict[str, Any]] = []
        self.kline_error: Exception | None = None
        # Bybit acknowledges a cancel before it reports the order gone; while
        # set, a cancel is only recorded and the row stays live until
        # confirm_cancels() plays the exchange's own report.
        self.defer_cancels = False
        self.deferred: list[dict[str, Any]] = []

    def cancel_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not self.defer_cancels:
            return super().cancel_spot_order(payload)
        self.cancel_calls.append(dict(payload))
        self.deferred.append(dict(payload))
        return {"retCode": 0, "result": {}}

    def confirm_cancels(self, adapter: BybitSpotExecutionAdapter) -> None:
        pending, self.deferred = self.deferred, []
        self.defer_cancels = False
        for payload in pending:
            for row in [r for r in self.orders if str(r.get("orderId")) == str(payload.get("orderId"))]:
                self.orders.remove(row)
                cancelled = {**row, "orderStatus": "Cancelled"}
                self.history.append(cancelled)
                adapter.on_order(dict(cancelled))

    def klines(self, symbol: str, *, interval: str, limit: int, timeout_sec: float | None = None) -> list[list[str]]:
        self.kline_calls.append({"symbol": symbol, "interval": interval, "limit": limit, "timeout_sec": timeout_sec})
        if self.kline_error is not None:
            raise self.kline_error
        return [list(row) for row in self.kline_rows]


def build_stack(
    tmp_path: Path,
    *,
    clock: Clock,
    quote: Quote,
    rest: KlineRest | None = None,
    penalty_enabled: bool = True,
    with_outcome_dir: bool = True,
):
    store = BybitStateStore(tmp_path / "state.sqlite", clock_ms=clock)
    account = BybitSpotAccount(store)
    account.update_wallet(wallet())
    rest = rest or KlineRest()
    rest.clock_ms = clock
    adapter = BybitSpotExecutionAdapter(
        rest,  # type: ignore[arg-type]
        store,
        account,
        {"BTCUSDT": instrument()},
        clock_ms=clock,
        price_provider=quote,
        market_protection_mode="DEGRADED_SL_ONLY",
        protection_deadline_ms=15_000,
        unprotected_max_ms=300_000,
        penalty_enabled=penalty_enabled,
        outcome_dir=(tmp_path / "trade_outcomes") if with_outcome_dir else None,
    )
    adapter.set_private_connected(True)
    assert adapter.reconcile()["complete"] is True
    return store, account, rest, adapter


@pytest.fixture
def degraded(tmp_path: Path):
    clock, quote = Clock(), Quote()
    store, account, rest, adapter = build_stack(tmp_path, clock=clock, quote=quote)
    yield store, account, rest, adapter, clock, quote
    store.close()


def management(**overrides: Any) -> dict[str, Any]:
    """A management block exactly as ``_BybitManagementJson`` writes it."""

    block: dict[str, Any] = {
        "schema_version": "bybit_spot_management_v1",
        "family_group": "full_po3",
        "mae_trigger_r": -1.05,
        "giveback_trigger_r": 1.8,
        "giveback_floor_r": 0.6,
        "stuck_minutes": 120,
        "stuck_min_mfe_r": 0.35,
        "dr_invalid_cut_pct": 0.35,
        "fvg_invalid_cut_pct": 0.15,
        "close_strikes": 6,
        "cut_strikes": 3,
        "min_minutes_before_cuts": 30,
        "cooldown_minutes": 20,
        "retry_cooldown_sec": 30,
        "max_retries": 20,
        "invalid_eps_bps": 15,
        "thesis_policy": "PARTIAL_EXIT",
        "confirmation_mode": "CLOSED_M1_BAR",
        "entry_tf_minutes": 15,
        "persistence_seconds": 15,
        "spread_buffer_mult": 1.0,
        "dr_low": 0.0,
        "manip_low": 0.0,
        "swing_low": 0.0,
        "fvg_lower": 0.0,
        "fvg_structure_invalidated": False,
    }
    block.update(overrides)
    return block


def market_request(**management_overrides: Any) -> dict[str, Any]:
    payload = request("MARKET")
    payload["expires_at_ms"] = FAR_EXPIRY_MS
    payload["trade_key"] = "BYBIT_BTCUSDT|full_po3|1"
    if management_overrides.get("_without_block"):
        return payload
    payload["management"] = management(**management_overrides)
    return payload


def arm_market(parts, payload: Mapping[str, Any], *, qty: str = "0.501") -> str:
    """A degraded trade holding 0.5005 BTC under a verified 0.500 native stop."""

    store, _, rest, adapter, clock, _ = parts
    response = adapter.submit_approved_plan(dict(payload))
    fill_market_entry(rest, adapter, response, qty=qty)
    clock.advance(1_500)
    adapter.maintain()
    execution_id = str(response["execution_id"])
    assert store.trade(execution_id)["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    return execution_id


def at_minutes(clock: Clock, minutes: int) -> None:
    clock.now_ms = ENTRY_FILL_MS + minutes * MINUTE


def fill_exit(adapter: BybitSpotExecutionAdapter, rest: FakeRest, sell: Mapping[str, Any], *, qty: str, price: str, exec_id: str, at_ms: int) -> None:
    row = next(item for item in rest.orders if item["orderLinkId"] == sell["orderLinkId"])
    row.update({"orderStatus": "Filled", "cumExecQty": qty})
    adapter.on_order(dict(row))
    adapter.on_execution(
        {
            "execId": exec_id, "orderId": row["orderId"], "symbol": "BTCUSDT",
            "orderLinkId": sell["orderLinkId"], "side": "Sell", "execQty": qty,
            "execPrice": price, "execFee": "0.01", "feeCurrency": "USDT", "execTime": at_ms,
        }
    )


def track_of(store: BybitStateStore, execution_id: str) -> dict[str, Any]:
    return penalty.load_track(str(store.trade(execution_id)["penalty_json"] or "{}"))


def obs(*, bid: str, minutes: int, entry: str = "100", stop: str = "90", ask: str | None = None) -> penalty.Observation:
    return penalty.Observation(
        bid=Decimal(bid),
        ask=Decimal(ask if ask is not None else bid),
        entry=Decimal(entry),
        stop=Decimal(stop),
        opened_ms=0,
        now_ms=minutes * MINUTE,
    )


def no_bar(_minutes: int) -> Decimal | None:
    raise AssertionError("closed bar read without a raw thesis breach")


# ---------------------------------------------------------------------------
# 1. The evaluator: PenaltyWatcher::Tick parity
# ---------------------------------------------------------------------------


def test_stuck_without_mfe_queues_one_warning_cut_only_after_its_minutes() -> None:
    policy = penalty.ManagementPolicy()
    early = penalty.evaluate(penalty.load_track(""), policy, obs(bid="100.5", minutes=119), closed_bar_close=no_bar)
    assert early.desired_state == penalty.STATE_HEALTHY and not early.action_required
    assert penalty.submission_decision(early.track, policy, 119 * MINUTE) == penalty.IDLE

    due = penalty.evaluate(early.track, policy, obs(bid="100.5", minutes=120), closed_bar_close=no_bar)
    assert due.desired_state == penalty.STATE_WARNING and due.trigger_reason == "stuck_no_mfe"
    action = due.track["action"]
    assert action["requested_action"] == penalty.ACTION_PARTIAL_CLOSE
    assert Decimal(action["requested_cut_fraction"]) == Decimal("0.25")
    assert action["lifecycle"] == penalty.LIFECYCLE_ELIGIBLE
    assert action["action_id"] == f"WARNING:stuck_no_mfe:{120 * MINUTE}"
    assert penalty.submission_decision(due.track, policy, 120 * MINUTE) == penalty.SUBMIT

    # One action per episode: once it succeeded, the same breach never re-queues.
    penalty.record_action_outcome(due.track, succeeded=True, fully_closed=False, reason="ok", now_ms=120 * MINUTE)
    later = penalty.evaluate(due.track, policy, obs(bid="100.5", minutes=400), closed_bar_close=no_bar)
    assert later.track["strikes"] == 1
    assert later.track["action"]["action_id"] == action["action_id"]
    assert penalty.submission_decision(later.track, policy, 400 * MINUTE) == penalty.IDLE


def test_the_time_gate_holds_ordinary_breaches_and_a_severe_structural_gap_overrides_it() -> None:
    plain = penalty.ManagementPolicy()
    # -1.1R at minute 10: the MAE trigger is real but cuts wait for minute 30.
    held = penalty.evaluate(penalty.load_track(""), plain, obs(bid="89", minutes=10), closed_bar_close=no_bar)
    assert held.desired_state == penalty.STATE_HEALTHY and not held.action_required
    gated = penalty.evaluate(held.track, plain, obs(bid="89", minutes=30), closed_bar_close=no_bar)
    assert gated.desired_state == penalty.STATE_WARNING and gated.trigger_reason == "mae_trigger"

    structural = penalty.ManagementPolicy(swing_low=Decimal("98"), confirmation_mode=penalty.MODE_TICK)
    # 97.9 is below the swing low but by less than a quarter of the risk: not severe.
    mild = penalty.evaluate(penalty.load_track(""), structural, obs(bid="97.9", minutes=1), closed_bar_close=no_bar)
    assert not mild.thesis_raw and mild.desired_state == penalty.STATE_HEALTHY
    # 95 is 3 below the swing low, beyond 0.25 x 10 risk: severe, so no gate.
    severe = penalty.evaluate(penalty.load_track(""), structural, obs(bid="95", minutes=1), closed_bar_close=no_bar)
    assert severe.thesis_raw and severe.thesis_confirmed
    assert severe.desired_state == penalty.STATE_THESIS_INVALID
    assert severe.track["action"]["reason"] == "structural_invalid"
    assert Decimal(severe.track["action"]["requested_cut_fraction"]) == Decimal("0.35")


def test_closed_bar_confirmation_fails_closed_when_the_bar_cannot_be_read() -> None:
    policy = penalty.ManagementPolicy(swing_low=Decimal("98"))
    reads: list[int] = []

    def unreadable(minutes: int) -> Decimal | None:
        reads.append(minutes)
        return None

    blind = penalty.evaluate(penalty.load_track(""), policy, obs(bid="97", minutes=45), closed_bar_close=unreadable)
    assert reads == [1]
    assert blind.thesis_raw and not blind.thesis_confirmed
    assert blind.desired_state == penalty.STATE_HEALTHY and not blind.action_required

    # A closed M1 bar above the level minus the spread buffer still does not confirm.
    above = penalty.evaluate(blind.track, policy, obs(bid="97", ask="97.5", minutes=46), closed_bar_close=lambda _m: Decimal("97.6"))
    assert not above.thesis_confirmed
    below = penalty.evaluate(above.track, policy, obs(bid="97", ask="97.5", minutes=47), closed_bar_close=lambda _m: Decimal("97.4"))
    assert below.thesis_confirmed and below.desired_state == penalty.STATE_THESIS_INVALID

    entry_tf = penalty.ManagementPolicy(swing_low=Decimal("98"), confirmation_mode=penalty.MODE_CLOSED_ENTRY_TF_BAR, entry_tf_minutes=15)
    asked: list[int] = []
    penalty.evaluate(penalty.load_track(""), entry_tf, obs(bid="97", minutes=45), closed_bar_close=lambda m: asked.append(m) or None)
    assert asked == [15]


def test_persistence_mode_confirms_only_after_the_breach_has_lasted() -> None:
    policy = penalty.ManagementPolicy(swing_low=Decimal("98"), confirmation_mode=penalty.MODE_N_SECOND_PERSISTENCE, persistence_seconds=15)
    first = penalty.evaluate(penalty.load_track(""), policy, obs(bid="97", minutes=40), closed_bar_close=no_bar)
    assert not first.thesis_confirmed and first.track["first_breach_ms"] == 40 * MINUTE
    confirmed = penalty.evaluate(
        first.track,
        policy,
        penalty.Observation(bid=Decimal("97"), ask=Decimal("97"), entry=Decimal("100"), stop=Decimal("90"), opened_ms=0, now_ms=40 * MINUTE + 15_000),
        closed_bar_close=no_bar,
    )
    assert confirmed.thesis_confirmed
    # A recovery resets the clock: the next breach starts counting again.
    recovered = penalty.evaluate(first.track, policy, obs(bid="99", minutes=41), closed_bar_close=no_bar)
    assert recovered.track["first_breach_ms"] == 0


def test_full_exit_policy_and_the_close_strike_force_a_full_close() -> None:
    full = penalty.ManagementPolicy(swing_low=Decimal("98"), confirmation_mode=penalty.MODE_TICK, thesis_policy=penalty.POLICY_FULL_EXIT)
    thesis = penalty.evaluate(penalty.load_track(""), full, obs(bid="97", minutes=31), closed_bar_close=no_bar)
    assert thesis.track["action"]["requested_action"] == penalty.ACTION_FULL_CLOSE
    assert Decimal(thesis.track["action"]["requested_cut_fraction"]) == 1

    struck = penalty.load_track("")
    struck["strikes"] = 5  # the next reduction is strike 6 = close_strikes
    warning = penalty.evaluate(struck, penalty.ManagementPolicy(), obs(bid="100.5", minutes=120), closed_bar_close=no_bar)
    assert warning.desired_state == penalty.STATE_WARNING
    assert warning.track["action"]["requested_action"] == penalty.ACTION_FULL_CLOSE


def test_the_cut_escalates_with_strikes_exactly_like_scaled_cut_pct() -> None:
    base = Decimal("0.25")
    assert penalty.scaled_cut_fraction(base, 2, 3) == base
    assert penalty.scaled_cut_fraction(base, 3, 3) == Decimal("0.375")
    assert penalty.scaled_cut_fraction(base, 4, 3) == Decimal("0.5")
    assert penalty.scaled_cut_fraction(Decimal("0.6"), 5, 3) == 1
    assert penalty.scaled_cut_fraction(base, 9, 0) == base  # cut_strikes 0 disables escalation

    track = penalty.load_track("")
    track["strikes"] = 2  # this reduction is strike 3
    escalated = penalty.evaluate(track, penalty.ManagementPolicy(), obs(bid="100.5", minutes=120), closed_bar_close=no_bar)
    assert Decimal(escalated.track["action"]["requested_cut_fraction"]) == Decimal("0.375")


def test_original_sl_tp_only_records_the_breach_and_never_asks_for_a_broker_action() -> None:
    policy = penalty.ManagementPolicy(swing_low=Decimal("98"), confirmation_mode=penalty.MODE_TICK, thesis_policy=penalty.POLICY_ORIGINAL_SL_TP_ONLY)
    result = penalty.evaluate(penalty.load_track(""), policy, obs(bid="97", minutes=31), closed_bar_close=no_bar)
    assert result.desired_state == penalty.STATE_THESIS_INVALID
    assert result.track["action"]["requested_action"] == penalty.ACTION_NO_BROKER_ACTION
    assert result.track["action"]["lifecycle"] == penalty.LIFECYCLE_SUCCEEDED
    assert result.track["strikes"] == 0
    assert penalty.submission_decision(result.track, policy, 31 * MINUTE) == penalty.IDLE


def test_thesis_invalid_is_sticky_and_a_cleared_warning_supersedes_its_action() -> None:
    assert penalty.transition_allowed(penalty.STATE_THESIS_INVALID, penalty.STATE_HEALTHY) is False
    assert penalty.transition_allowed(penalty.STATE_THESIS_INVALID, penalty.STATE_EXITED) is True
    policy = penalty.ManagementPolicy()
    warned = penalty.evaluate(penalty.load_track(""), policy, obs(bid="89", minutes=30), closed_bar_close=no_bar)
    cleared = penalty.evaluate(warned.track, policy, obs(bid="100.5", minutes=31), closed_bar_close=no_bar)
    assert cleared.desired_state == penalty.STATE_HEALTHY
    assert cleared.track["action"]["lifecycle"] == penalty.LIFECYCLE_SUPERSEDED
    assert cleared.track["transition_reason"] == "trigger_cleared"


def test_retry_cooldown_retry_limit_and_reduction_cooldown() -> None:
    policy = penalty.ManagementPolicy(retry_cooldown_sec=30, max_retries=2, cooldown_minutes=20)
    track = penalty.evaluate(penalty.load_track(""), policy, obs(bid="89", minutes=30), closed_bar_close=no_bar).track
    now = 30 * MINUTE
    plan = penalty.CutPlan(penalty.ACTION_PARTIAL_CLOSE, Decimal("0.1"), False, "")

    penalty.begin_submission(track, plan, start_qty=Decimal("0.5"), policy=policy, now_ms=now)
    penalty.record_action_outcome(track, succeeded=False, fully_closed=False, reason="refused", now_ms=now)
    assert track["action"]["lifecycle"] == penalty.LIFECYCLE_FAILED_RETRYABLE
    assert penalty.submission_decision(track, policy, now + 29_999) == penalty.DEFERRED
    assert track["action"]["lifecycle"] == penalty.LIFECYCLE_DEFERRED_COOLDOWN
    assert penalty.submission_decision(track, policy, now + 30_000) == penalty.SUBMIT

    penalty.begin_submission(track, plan, start_qty=Decimal("0.5"), policy=policy, now_ms=now + 30_000)
    penalty.record_action_outcome(track, succeeded=False, fully_closed=False, reason="refused", now_ms=now + 30_000)
    assert penalty.submission_decision(track, policy, now + 60_000) == penalty.TERMINAL
    assert track["action"]["lifecycle"] == penalty.LIFECYCLE_FAILED_TERMINAL
    assert penalty.action_pending(track) is False

    reduced = penalty.load_track("")
    reduced["last_reduction_ms"] = now
    reduced = penalty.evaluate(reduced, policy, obs(bid="89", minutes=31), closed_bar_close=no_bar).track
    assert penalty.submission_decision(reduced, policy, 31 * MINUTE) == penalty.DEFERRED
    assert penalty.submission_decision(reduced, policy, now + 20 * MINUTE) == penalty.SUBMIT


def test_plan_cut_names_every_spot_deviation() -> None:
    common = dict(qty_step=Decimal("0.001"), min_qty=Decimal("0.001"), min_notional=Decimal("5"), bid=Decimal("100"), stop=Decimal("90"))
    plain = penalty.plan_cut(requested_action=penalty.ACTION_PARTIAL_CLOSE, fraction=Decimal("0.25"), managed=Decimal("0.5005"), **common)
    assert plain == penalty.CutPlan(penalty.ACTION_PARTIAL_CLOSE, Decimal("0.125"), False, "")
    raised = penalty.plan_cut(requested_action=penalty.ACTION_PARTIAL_CLOSE, fraction=Decimal("0.01"), managed=Decimal("0.5005"), **common)
    assert raised.quantity == Decimal("0.050") and raised.adjustment == "cut_raised_to_exchange_minimum"
    escalated = penalty.plan_cut(requested_action=penalty.ACTION_PARTIAL_CLOSE, fraction=Decimal("0.25"), managed=Decimal("0.08"), **common)
    assert escalated.full and escalated.quantity == Decimal("0.080")
    assert escalated.adjustment == "remainder_unprotectable_escalated_to_full_close"
    full = penalty.plan_cut(requested_action=penalty.ACTION_FULL_CLOSE, fraction=Decimal("1"), managed=Decimal("0.5005"), **common)
    assert full.full and full.quantity == Decimal("0.500")


# ---------------------------------------------------------------------------
# 2. The management contract
# ---------------------------------------------------------------------------


def test_a_request_without_a_block_uses_the_named_python_defaults() -> None:
    policy = penalty.parse_management({})
    assert policy.source == penalty.SOURCE_PYTHON_DEFAULTS
    assert policy == penalty.ManagementPolicy()


def test_a_valid_block_becomes_the_trades_policy() -> None:
    policy = penalty.parse_management({"management": management(swing_low=97.25, cut_strikes=0, thesis_policy="FULL_EXIT")})
    assert policy.source == penalty.SOURCE_EA_REQUEST
    assert policy.swing_low == Decimal("97.25") and policy.cut_strikes == 0
    assert policy.thesis_policy == penalty.POLICY_FULL_EXIT
    assert set(management()) == penalty.MANAGEMENT_KEYS


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda b: b.pop("stuck_minutes"), "management_field_missing:stuck_minutes"),
        (lambda b: b.update(extra=1), "management_fields_unknown:extra"),
        (lambda b: b.update(schema_version="bybit_spot_management_v0"), "management_schema_incompatible"),
        (lambda b: b.update(mae_trigger_r=True), "management_field_invalid:mae_trigger_r"),
        (lambda b: b.update(mae_trigger_r=0.5), "management_field_out_of_range:mae_trigger_r"),
        (lambda b: b.update(close_strikes=2.5), "management_field_out_of_range:close_strikes"),
        (lambda b: b.update(fvg_structure_invalidated="false"), "management_field_invalid:fvg_structure_invalidated"),
        (lambda b: b.update(thesis_policy="HOLD"), "management_thesis_policy_unsupported"),
        (lambda b: b.update(confirmation_mode="ASSET_CLASS_POLICY"), "management_confirmation_mode_unsupported"),
        (lambda b: b.update(confirmation_mode="CLOSED_ENTRY_TF_BAR", entry_tf_minutes=7), "management_entry_tf_unsupported"),
    ],
)
def test_a_malformed_block_is_refused_never_replaced_by_defaults(mutate, reason: str) -> None:
    block = management()
    mutate(block)
    with pytest.raises(penalty.ManagementContractError) as caught:
        penalty.parse_management({"management": block})
    assert str(caught.value) == reason


def test_the_adapter_refuses_a_malformed_block_or_trade_key_before_any_exposure(degraded) -> None:
    store, _, rest, adapter, _, _ = degraded
    bad = market_request(stuck_minutes=0)
    with pytest.raises(ExecutionRejected, match="management_field_out_of_range:stuck_minutes"):
        adapter.submit_approved_plan(bad)
    long_key = market_request()
    long_key["trade_key"] = "k" * 257
    with pytest.raises(ExecutionRejected, match="trade_key_invalid"):
        adapter.submit_approved_plan(long_key)
    assert rest.place_calls == []
    assert store.open_trades() == []


# ---------------------------------------------------------------------------
# 3. The adapter: real reductions through the strategy-exit machine
# ---------------------------------------------------------------------------


def test_a_stuck_degraded_trade_is_cut_once_and_its_remainder_re_protected(degraded) -> None:
    store, _, rest, adapter, clock, quote = degraded
    execution_id = arm_market(degraded, market_request())
    quote.set("99.5", "99.6")  # entry fill 99.6: never any favourable excursion

    at_minutes(clock, 119)
    adapter.maintain()
    assert _plain_sells(rest) == []
    assert store.trade(execution_id)["penalty_state"] in {"", penalty.STATE_HEALTHY}

    at_minutes(clock, 120)
    summary = adapter.maintain()
    assert summary["penalty_trades"] == 1
    assert [call.get("orderFilter") for call in rest.cancel_calls] == ["tpslOrder"]
    sells = _plain_sells(rest)
    assert len(sells) == 1
    assert sells[0]["side"] == "Sell" and sells[0]["orderType"] == "Market" and sells[0]["qty"] == "0.125"
    trade = store.trade(execution_id)
    assert trade["exit_state"] == "PENALTY_CUT:SELL_PENDING"
    assert trade["penalty_state"] == penalty.STATE_WARNING
    action = track_of(store, execution_id)["action"]
    assert action["lifecycle"] == penalty.LIFECYCLE_SUBMISSION_ATTEMPTED
    assert (action["start_qty"], action["cut_qty"], action["reason"]) == ("0.5005", "0.125", "stuck_no_mfe")

    fill_exit(adapter, rest, sells[0], qty="0.125", price="99.5", exec_id="cut-1", at_ms=clock.now_ms)
    clock.advance(2_000)
    adapter.maintain()
    clock.advance(2_000)
    adapter.maintain()

    trade = store.trade(execution_id)
    assert trade["exit_state"] == ""
    assert trade["managed_open_qty"] == "0.3755"
    track = track_of(store, execution_id)
    assert track["strikes"] == 1
    assert track["action"]["lifecycle"] == penalty.LIFECYCLE_SUCCEEDED
    assert track["executed_action_ids"] == [action["action_id"]]
    # The remainder is protected again by a native stop for what is held.
    assert stop_payloads(rest)[-1]["qty"] == "0.375"
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    assert trade["protected_qty"] == "0.375"

    # The same episode never cuts twice, cooldown or not.
    for minutes in (125, 150, 200):
        at_minutes(clock, minutes)
        adapter.maintain()
    assert len(_plain_sells(rest)) == 1
    assert track_of(store, execution_id)["strikes"] == 1


def test_an_attached_trade_is_switched_to_native_stop_plus_strategy_target_before_its_cut(tmp_path: Path) -> None:
    clock, quote = Clock(), Quote()
    store, _, rest, adapter = build_stack(tmp_path, clock=clock, quote=quote)
    payload = request("LIMIT")
    payload["expires_at_ms"] = FAR_EXPIRY_MS
    payload["management"] = management()
    response = adapter.submit_approved_plan(payload)
    execution_id = str(response["execution_id"])
    _fill_entry(rest, adapter, response, "0.5", "attached-fill")
    entry = next(row for row in rest.orders if row["orderId"] == str(response["order_id"]))
    entry.update({"orderStatus": "Filled", "cumExecQty": "0.5"})
    adapter.on_order(dict(entry))
    rest.orders.remove(entry)
    rest.history.append(dict(entry))
    protective = attached_protection_row()
    rest.orders.append(dict(protective))
    adapter.on_order(protective)
    trade = store.trade(execution_id)
    assert trade["protection_state"] == "VERIFIED_NATIVE_OCO"
    assert trade["protection_mode"] == BybitSpotExecutionAdapter.PROTECTION_MODE_ATTACHED

    rest.defer_cancels = True
    at_minutes(clock, 120)
    adapter.maintain()

    cancel = rest.cancel_calls[-1]
    assert cancel["orderId"] == protective["orderId"]
    assert cancel["orderFilter"] == "BidirectionalTpslOrder"
    # Cancel acknowledged, row still live: the trade is already in the degraded
    # shape, and that live attached row is its protection -- not a foreign stop.
    for _ in range(2):
        clock.advance(1_000)
        adapter.maintain()
    trade = store.trade(execution_id)
    assert _plain_sells(rest) == []
    assert trade["protection_mode"] == BybitSpotExecutionAdapter.PROTECTION_MODE_DEGRADED
    assert trade["exit_state"] == "PENALTY_CUT:CANCEL_PENDING"
    assert trade["protection_state"] == "STRATEGY_PENALTY_CUT_EXIT_IN_PROGRESS"
    assert trade["ambiguity_reason"] == ""
    assert trade["protected_qty"] == "0.4999"

    rest.confirm_cancels(adapter)
    clock.advance(1_000)
    adapter.maintain()
    sells = _plain_sells(rest)
    assert len(sells) == 1 and sells[0]["qty"] == "0.124"
    trade = store.trade(execution_id)
    assert trade["protection_mode"] == BybitSpotExecutionAdapter.PROTECTION_MODE_DEGRADED
    assert trade["take_profit_mode"] == BybitSpotExecutionAdapter.TAKE_PROFIT_STRATEGY
    assert trade["exit_state"] == "PENALTY_CUT:SELL_PENDING"
    assert trade["ambiguity_reason"] == ""

    fill_exit(adapter, rest, sells[0], qty="0.124", price="99.5", exec_id="attached-cut", at_ms=clock.now_ms)
    for _ in range(2):
        clock.advance(2_000)
        adapter.maintain()
    trade = store.trade(execution_id)
    assert trade["exit_state"] == "" and trade["ambiguity_reason"] == ""
    assert trade["managed_open_qty"] == "0.3759"
    assert stop_payloads(rest)[-1]["qty"] == "0.375"
    assert trade["protection_state"] == "VERIFIED_NATIVE_SL_ONLY"
    assert track_of(store, execution_id)["strikes"] == 1

    # The remainder keeps its target: the strategy take profit now owns it.
    quote.set("121", "121.1")
    clock.advance(2_000)
    adapter.maintain()
    assert store.trade(execution_id)["exit_state"] == "TAKE_PROFIT:SELL_PENDING"


def test_a_confirmed_thesis_break_under_full_exit_closes_and_is_recorded(degraded, tmp_path: Path) -> None:
    store, _, rest, adapter, clock, quote = degraded
    payload = market_request(swing_low=95.0, confirmation_mode="TICK", thesis_policy="FULL_EXIT")
    execution_id = arm_market(degraded, payload)

    at_minutes(clock, 31)
    quote.set("94", "94.1")
    adapter.maintain()
    sells = _plain_sells(rest)
    assert len(sells) == 1 and sells[0]["qty"] == "0.500"
    trade = store.trade(execution_id)
    assert trade["exit_state"] == "PENALTY_EXIT:SELL_PENDING"
    assert trade["penalty_state"] == penalty.STATE_THESIS_INVALID
    assert track_of(store, execution_id)["action"]["requested_action"] == penalty.ACTION_FULL_CLOSE

    fill_exit(adapter, rest, sells[0], qty="0.500", price="94", exec_id="full-exit", at_ms=clock.now_ms)
    clock.advance(2_000)
    adapter.maintain()
    clock.advance(BybitSpotExecutionAdapter.OUTCOME_SWEEP_INTERVAL_MS)
    adapter.maintain()

    trade = store.trade(execution_id)
    record = json.loads(str(trade["outcome_json"]))
    assert record["schema_version"] == "bybit_spot_trade_outcome_v1"
    assert record["trade_key"] == "BYBIT_BTCUSDT|full_po3|1"
    assert record["exit"]["strategy_exit_kinds"] == ["PENALTY_EXIT"]
    assert record["management"]["final_state"] == penalty.STATE_EXITED
    assert record["management"]["strikes"] == 1
    assert record["pnl_complete"] is True
    # 0.501 bought at 99.6, fee 0.0005 BTC; 0.500 sold at 94, fee 0.01 USDT;
    # the 0.0005 BTC residue is valued at the exit price.
    assert Decimal(record["net_pnl_quote"]) == Decimal("0.5") * 94 - Decimal("0.01") + Decimal("0.0005") * 94 - Decimal("0.501") * Decimal("99.6")
    track = penalty.load_track(json.dumps(record["management"] | {"action": track_of(store, execution_id)["action"]}))
    assert track["action"]["lifecycle"] == penalty.LIFECYCLE_SUCCEEDED
    written = json.loads((tmp_path / "trade_outcomes" / "mt5-request-1.json").read_text(encoding="utf-8"))
    assert written == record


def test_weak_trade_management_can_be_disabled(tmp_path: Path) -> None:
    clock, quote = Clock(), Quote()
    parts = (*build_stack(tmp_path, clock=clock, quote=quote, penalty_enabled=False), clock, quote)
    store, _, rest, adapter, _, _ = parts
    execution_id = arm_market(parts, market_request())
    at_minutes(clock, 300)
    summary = adapter.maintain()
    assert summary["penalty_trades"] == 0
    assert _plain_sells(rest) == []
    assert store.trade(execution_id)["penalty_json"] in {"", "{}"}
    store.close()


def test_a_trade_with_an_unreadable_stored_block_is_left_to_its_original_protection(degraded, caplog) -> None:
    store, _, rest, adapter, clock, _ = degraded
    execution_id = arm_market(degraded, market_request())
    # A ledger row whose stored request no longer parses (a later contract).
    # request_json is immutable through the store API, so edit the row directly.
    stored = json.loads(str(store.trade(execution_id)["request_json"]))
    stored["management"]["schema_version"] = "bybit_spot_management_v9"
    store._connection.execute(
        "UPDATE trades SET request_json=? WHERE execution_id=?", (json.dumps(stored), execution_id)
    )
    at_minutes(clock, 300)
    with caplog.at_level("ERROR"):
        adapter.maintain()
        adapter.maintain()
    assert _plain_sells(rest) == []
    assert sum("bybit_penalty_policy_invalid" in record.getMessage() for record in caplog.records) == 1


# ---------------------------------------------------------------------------
# 4. Closed-bar confirmation reads Bybit's own closed kline
# ---------------------------------------------------------------------------


def test_the_closed_bar_is_the_newest_closed_kline_and_never_a_forming_or_stale_one(degraded) -> None:
    _, _, rest, adapter, clock, _ = degraded
    clock.now_ms = 10 * MINUTE + 30_000  # half-way through the 10th minute
    rest.kline_rows = [
        [str(10 * MINUTE), "1", "1", "1", "50", "0"],  # still forming
        [str(9 * MINUTE), "1", "1", "1", "97.4", "0"],  # newest closed
        [str(8 * MINUTE), "1", "1", "1", "96", "0"],
    ]
    assert adapter._closed_bar_close("BTCUSDT", 1) == Decimal("97.4")
    assert rest.kline_calls[-1] == {"symbol": "BTCUSDT", "interval": "1", "limit": 3, "timeout_sec": 2.0}
    # Cached while that bar is still the newest closed one.
    assert adapter._closed_bar_close("BTCUSDT", 1) == Decimal("97.4")
    assert len(rest.kline_calls) == 1

    assert adapter._closed_bar_close("BTCUSDT", 7) is None  # not a Bybit interval
    assert len(rest.kline_calls) == 1

    clock.now_ms = 30 * MINUTE  # the series stopped updating 20 minutes ago
    assert adapter._closed_bar_close("BTCUSDT", 1) is None
    rest.kline_error = BybitDeadlineExceeded("kline_timeout")
    clock.advance(BybitSpotExecutionAdapter.CLOSED_BAR_REFRESH_MS)
    assert adapter._closed_bar_close("BTCUSDT", 1) is None
    calls = len(rest.kline_calls)
    assert adapter._closed_bar_close("BTCUSDT", 1) is None  # throttled, not re-read
    assert len(rest.kline_calls) == calls


def test_a_closed_m1_break_below_the_swing_low_cuts_the_trade(degraded) -> None:
    store, _, rest, adapter, clock, quote = degraded
    execution_id = arm_market(degraded, market_request(swing_low=98.0))
    at_minutes(clock, 45)
    quote.set("97", "97.1")
    rest.kline_error = OSError("public_kline_unreachable")
    adapter.maintain()
    assert _plain_sells(rest) == []  # unreadable bar: not confirmed

    rest.kline_error = None
    minute_start = (clock.now_ms // MINUTE - 1) * MINUTE
    rest.kline_rows = [[str(minute_start), "98", "98", "96.5", "96.9", "1"]]
    clock.advance(BybitSpotExecutionAdapter.CLOSED_BAR_REFRESH_MS)
    adapter.maintain()
    sells = _plain_sells(rest)
    assert len(sells) == 1
    # 0.35 of 0.5005 floored to the step.
    assert sells[0]["qty"] == "0.175"
    assert store.trade(execution_id)["penalty_state"] == penalty.STATE_THESIS_INVALID


# ---------------------------------------------------------------------------
# 5. The closed-trade record
# ---------------------------------------------------------------------------


def _close_by_take_profit(parts, execution_id: str) -> None:
    _, _, rest, adapter, clock, quote = parts
    quote.set("121", "121.1")
    clock.advance(2_000)
    adapter.maintain()
    sell = _plain_sells(rest)[-1]
    fill_exit(adapter, rest, sell, qty="0.500", price="121", exec_id="tp-exit", at_ms=clock.now_ms)
    clock.advance(2_000)
    adapter.maintain()


def test_a_take_profit_close_is_recorded_once_to_the_ledger_and_the_bus(degraded, tmp_path: Path) -> None:
    store, _, _, adapter, _, _ = degraded
    execution_id = arm_market(degraded, market_request())
    _close_by_take_profit(degraded, execution_id)

    trade = store.trade(execution_id)
    record = json.loads(str(trade["outcome_json"]))
    path = tmp_path / "trade_outcomes" / "mt5-request-1.json"
    assert json.loads(path.read_text(encoding="utf-8")) == record
    assert record["authority"] == "record_only"
    assert record["exit"]["strategy_exit_kinds"] == ["TAKE_PROFIT"]
    assert record["management"]["final_state"] == penalty.STATE_EXITED
    assert record["management"]["strikes"] == 0
    assert record["entry"]["qty"] == "0.501" and record["exit"]["qty"] == "0.500"
    expected = Decimal("0.5") * 121 - Decimal("0.01") + Decimal("0.0005") * 121 - Decimal("0.501") * Decimal("99.6")
    assert Decimal(record["net_pnl_quote"]) == expected.quantize(Decimal("0.00000001"))
    risk = Decimal("0.501") * (Decimal("99.6") - 90)
    assert Decimal(record["realized_r"]) == (expected / risk).quantize(Decimal("0.000001"))
    assert trade["penalty_state"] == penalty.STATE_EXITED
    assert store.trades_awaiting_outcome() == []

    # Idempotent: republishing never rewrites the ledger row; a lost file is
    # restored byte-for-byte from it.
    stored = str(trade["outcome_json"])
    assert adapter._publish_trade_outcome(execution_id) is True
    assert str(store.trade(execution_id)["outcome_json"]) == stored
    path.unlink()
    assert adapter._publish_trade_outcome(execution_id) is True
    assert json.loads(path.read_text(encoding="utf-8")) == record


def test_a_trade_closed_without_its_record_is_recorded_by_the_sweep_after_restart(tmp_path: Path) -> None:
    clock, quote = Clock(), Quote()
    first = build_stack(tmp_path, clock=clock, quote=quote, with_outcome_dir=False)
    parts = (*first, clock, quote)
    store = first[0]
    execution_id = arm_market(parts, market_request())
    _close_by_take_profit(parts, execution_id)
    # Simulate a crash between the close and the record.
    store.update_trade(execution_id, outcome_json="")
    assert store.trades_awaiting_outcome() == [execution_id]
    store.close()

    # Startup reconciliation replays the closed trade's fills and records it.
    restarted_store, _, _, restarted = build_stack(tmp_path, clock=clock, quote=quote, rest=first[2])
    assert restarted_store.trades_awaiting_outcome() == []
    path = tmp_path / "trade_outcomes" / "mt5-request-1.json"
    assert json.loads(path.read_text(encoding="utf-8"))["execution_id"] == execution_id

    # A record that still failed is retried by the periodic sweep, on its own clock.
    restarted_store.update_trade(execution_id, outcome_json="")
    path.unlink()
    clock.advance(1_000)
    assert restarted.maintain()["outcomes_published"] == 1
    assert restarted_store.trades_awaiting_outcome() == [] and path.exists()
    restarted_store.update_trade(execution_id, outcome_json="")
    clock.advance(1_000)
    assert restarted.maintain()["outcomes_published"] == 0
    clock.advance(BybitSpotExecutionAdapter.OUTCOME_SWEEP_INTERVAL_MS)
    assert restarted.maintain()["outcomes_published"] == 1
    restarted_store.close()


def test_a_pending_cut_overtaken_by_the_native_stop_is_recorded_as_superseded(degraded) -> None:
    store, _, rest, adapter, clock, quote = degraded
    execution_id = arm_market(degraded, market_request())
    at_minutes(clock, 120)
    track = penalty.evaluate(
        penalty.load_track(""),
        penalty.ManagementPolicy(),
        obs(bid="99.5", entry="99.6", minutes=120),
        closed_bar_close=no_bar,
    ).track
    assert penalty.action_pending(track)
    store.update_trade(execution_id, penalty_json=penalty.dump_track(track), penalty_state=penalty.STATE_WARNING)

    # The native stop fires and sells everything before the cut is submitted.
    stop = next(row for row in rest.orders if row.get("orderFilter") == "tpslOrder")
    stop.update({"orderStatus": "Filled", "cumExecQty": "0.500"})
    adapter.on_order(dict(stop))
    adapter.on_execution(
        {
            "execId": "stop-fill", "orderId": stop["orderId"], "orderLinkId": stop["orderLinkId"],
            "symbol": "BTCUSDT", "side": "Sell", "execQty": "0.500", "execPrice": "90",
            "execFee": "0.01", "feeCurrency": "USDT", "execTime": clock.now_ms,
        }
    )
    clock.advance(BybitSpotExecutionAdapter.OUTCOME_SWEEP_INTERVAL_MS)
    adapter.maintain()
    trade = store.trade(execution_id)
    record = json.loads(str(trade["outcome_json"]))
    assert record["exit"]["strategy_exit_kinds"] == []
    assert record["management"]["strikes"] == 0
    final = penalty.load_track(str(trade["penalty_json"]))
    assert final["action"]["lifecycle"] == penalty.LIFECYCLE_SUPERSEDED
    assert final["action"]["lifecycle_reason"] == "position_closed_by_other_authority"
    assert final["current_state"] == penalty.STATE_EXITED
    assert Decimal(record["realized_r"]) < 0


# ---------------------------------------------------------------------------
# 6. Configuration and the EA contract
# ---------------------------------------------------------------------------


def _bybit_env(**extra: str) -> dict[str, str]:
    base = {"EXECUTION_VENUE": "BYBIT", "BYBIT_API_KEY": "k", "BYBIT_API_SECRET": "s"}
    base.update(extra)
    return base


def test_weak_trade_management_is_armed_by_default_and_announced() -> None:
    armed = BybitConfig.from_env(_bybit_env(), load_file=False)
    assert armed.penalty_enabled is True
    assert "bybit_weak_trade_management_armed" in startup_banner(armed)
    disabled = BybitConfig.from_env(_bybit_env(BYBIT_PENALTY_ENABLED="false"), load_file=False)
    assert disabled.penalty_enabled is False
    assert "bybit_weak_trade_management_disabled" in startup_banner(disabled)
    example = (Path(__file__).resolve().parents[1] / "bybit_spot_env.example").read_text(encoding="utf-8")
    assert re.search(r"^BYBIT_PENALTY_ENABLED=true$", example, re.MULTILINE)


def _function(source: str, signature: str) -> str:
    start = source.index(signature)
    depth = 0
    for index in range(source.index("{", start), len(source)):
        depth += {"{": 1, "}": -1}.get(source[index], 0)
        if depth == 0:
            return source[start : index + 1]
    raise AssertionError(f"unterminated function: {signature}")


def test_the_ea_management_block_is_exactly_the_python_contract() -> None:
    engine = (mql_include_root() / "TradeEngine.mqh").read_text(encoding="utf-8-sig")
    body = _function(engine, "bool _BybitManagementJson(const TradePlan &p, string &json, string &reason)")
    emitted = re.findall(r'JsonKV(?:Str|Num|Int|Bool)\("([a-z0-9_]+)"', body)
    assert len(emitted) == len(set(emitted))
    assert set(emitted) == penalty.MANAGEMENT_KEYS
    assert f'"schema_version", "{penalty.MANAGEMENT_SCHEMA_VERSION}"' in body
    for policy in penalty.THESIS_POLICIES:
        assert f'"{policy}"' in body
    for mode in penalty.CONFIRMATION_MODES:
        assert f'"{mode}"' in body
    assert "bybit_invalidation_asset_class_policy_unsupported" in body

    place = _function(engine, "bool _PlaceBybitSpot(const TradePlan &p)")
    guard = place.index("if(!_BybitManagementJson(live, management_json, management_reason))")
    assert guard < place.index("m_bybit.QueueOpen(")
    assert "return _RejectPlacement(p, management_reason);" in place
    assert "live.trade_key, management_json" in re.sub(r"\s+", " ", place)


def test_the_bridge_writes_the_trade_key_and_the_block_into_the_request() -> None:
    bridge = (mql_include_root() / "BybitBridge.mqh").read_text(encoding="utf-8-sig")
    queue = _function(bridge, "bool QueueOpen(")
    signature = re.sub(r"\s+", " ", queue[: queue.index("{")])
    assert "const string trade_key, const string management_json, string &request_id, string &reason" in signature
    assert 'reason = "bybit_trade_key_invalid";' in queue
    assert 'reason = "bybit_management_block_missing";' in queue
    written = queue.index('JsonKVStr("trade_key", trade_key)')
    assert written < queue.index('"\\"management\\":" + management_json') < queue.index('"\\"risk\\":{"')
