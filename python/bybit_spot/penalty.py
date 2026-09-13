"""Weak-trade management for Bybit Spot: the MT5 PenaltyWatcher, ported.

The EA's ``PenaltyWatcher::Tick`` is the reference semantics.  This module is
the pure half of the port: it reads a trade's management policy, advances the
trade's persisted penalty track from one best-bid observation, and decides
whether a reduction is due.  It places nothing.  The execution adapter owns the
exchange side (cancel protection, sell, re-protect the remainder) and reports
each outcome back through :func:`record_action_outcome`.

Parity with the MT5 watcher, long side only (Spot is long-only):

* price is the best bid; MFE/MAE are persisted price extremes, in R of the
  distance between the average entry fill and the approved stop;
* the triggers, their order, their cut fractions and reasons are the same:
  ``structural_invalid`` / ``fvg_and_structural_invalid`` /
  ``dr_and_structural_invalid`` (cut), ``mae_trigger`` / ``stuck_no_mfe`` /
  ``giveback`` (warning, 25 %);
* the time gate (``min_minutes_before_cuts`` unless the breach is severe), the
  thesis confirmation modes, the HEALTHY/WARNING/THESIS_INVALID state machine
  and its allowed transitions, the one-action-per-episode identity, the strike
  escalation (``_ScaledCutPct``), the forced full close at ``close_strikes``,
  the reduction cooldown, the retry cooldown and the retry limit.

Named Spot differences, each deliberate:

* a cut the exchange would refuse (below ``min_qty`` / ``min_notional``) is
  raised to the smallest sellable quantity, and a cut whose remainder could not
  carry a native stop or be sold is escalated to a full close -- MT5 retries a
  volume it cannot normalize; on Spot such a remainder would be unprotectable;
* ``CLOSED_M1_BAR`` / ``CLOSED_ENTRY_TF_BAR`` confirmation reads the last
  closed Bybit kline; when it cannot be read the breach is not confirmed
  (fail closed, exactly as an unreadable MT5 policy);
* the per-asset-class invalidation policy file is an MT5 artifact; a request
  that asks for it is refused rather than silently confirmed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal, InvalidOperation
from typing import Any, Callable, Mapping

from .models import dec


MANAGEMENT_SCHEMA_VERSION = "bybit_spot_management_v1"
PENALTY_TRACK_SCHEMA_VERSION = "bybit_spot_penalty_track_v1"

SOURCE_EA_REQUEST = "ea_request"
SOURCE_PYTHON_DEFAULTS = "python_defaults"

STATE_HEALTHY = "HEALTHY"
STATE_WARNING = "WARNING"
STATE_THESIS_INVALID = "THESIS_INVALID"
STATE_EXITED = "EXITED"

POLICY_PARTIAL_EXIT = "PARTIAL_EXIT"
POLICY_FULL_EXIT = "FULL_EXIT"
POLICY_ORIGINAL_SL_TP_ONLY = "ORIGINAL_SL_TP_ONLY"
THESIS_POLICIES = frozenset({POLICY_PARTIAL_EXIT, POLICY_FULL_EXIT, POLICY_ORIGINAL_SL_TP_ONLY})

MODE_CLOSED_M1_BAR = "CLOSED_M1_BAR"
MODE_CLOSED_ENTRY_TF_BAR = "CLOSED_ENTRY_TF_BAR"
MODE_N_SECOND_PERSISTENCE = "N_SECOND_PERSISTENCE"
MODE_PRICE_SPREAD_BUFFER = "PRICE_SPREAD_BUFFER"
MODE_TICK = "TICK"
CONFIRMATION_MODES = frozenset(
    {
        MODE_CLOSED_M1_BAR,
        MODE_CLOSED_ENTRY_TF_BAR,
        MODE_N_SECOND_PERSISTENCE,
        MODE_PRICE_SPREAD_BUFFER,
        MODE_TICK,
    }
)
#: Bybit kline intervals a closed-bar confirmation may read, in minutes.
KLINE_INTERVAL_MINUTES = frozenset({1, 3, 5, 15, 30, 60, 120, 240, 360, 720})

ACTION_FULL_CLOSE = "FULL_CLOSE"
ACTION_PARTIAL_CLOSE = "PARTIAL_CLOSE"
ACTION_NO_BROKER_ACTION = "NO_BROKER_ACTION"

LIFECYCLE_DETECTED = "DETECTED"
LIFECYCLE_ELIGIBLE = "ELIGIBLE"
LIFECYCLE_DEFERRED_COOLDOWN = "DEFERRED_COOLDOWN"
LIFECYCLE_SUBMISSION_ATTEMPTED = "SUBMISSION_ATTEMPTED"
LIFECYCLE_FAILED_RETRYABLE = "FAILED_RETRYABLE"
LIFECYCLE_SUCCEEDED = "SUCCEEDED"
LIFECYCLE_FAILED_TERMINAL = "FAILED_TERMINAL"
LIFECYCLE_SUPERSEDED = "SUPERSEDED"
PENDING_LIFECYCLES = frozenset(
    {
        LIFECYCLE_DETECTED,
        LIFECYCLE_ELIGIBLE,
        LIFECYCLE_DEFERRED_COOLDOWN,
        LIFECYCLE_SUBMISSION_ATTEMPTED,
        LIFECYCLE_FAILED_RETRYABLE,
    }
)

#: MT5 ``PenaltyWatcher`` constants that are not inputs.
WARNING_CUT_FRACTION = Decimal("0.25")
SEVERE_GAP_RISK_FRACTION = Decimal("0.25")
SEVERE_CURRENT_R = Decimal("-1.05")
MIN_CUT_FRACTION = Decimal("0.01")
MAX_EVENTS = 64

ZERO = Decimal("0")
ONE = Decimal("1")


class ManagementContractError(ValueError):
    """A management block that is present but not a valid contract."""


@dataclass(frozen=True)
class ManagementPolicy:
    """The effective penalty profile of one trade.

    The EA sends the values ``_ApplyFamilyPenaltyProfile`` already clamped for
    this plan; without a block the Config.mqh input defaults apply and the
    source says so.
    """

    source: str = SOURCE_PYTHON_DEFAULTS
    family_group: str = ""
    mae_trigger_r: Decimal = Decimal("-1.05")
    giveback_trigger_r: Decimal = Decimal("1.8")
    giveback_floor_r: Decimal = Decimal("0.6")
    stuck_minutes: int = 120
    stuck_min_mfe_r: Decimal = Decimal("0.35")
    dr_invalid_cut_pct: Decimal = Decimal("0.35")
    fvg_invalid_cut_pct: Decimal = Decimal("0.15")
    close_strikes: int = 6
    cut_strikes: int = 3
    min_minutes_before_cuts: int = 30
    cooldown_minutes: int = 20
    retry_cooldown_sec: int = 30
    max_retries: int = 20
    invalid_eps_bps: Decimal = Decimal("15")
    thesis_policy: str = POLICY_PARTIAL_EXIT
    confirmation_mode: str = MODE_CLOSED_M1_BAR
    entry_tf_minutes: int = 0
    persistence_seconds: int = 15
    spread_buffer_mult: Decimal = Decimal("1.0")
    dr_low: Decimal = ZERO
    manip_low: Decimal = ZERO
    swing_low: Decimal = ZERO
    fvg_lower: Decimal = ZERO
    fvg_structure_invalidated: bool = False

    def as_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {}
        for key, value in self.__dict__.items():
            row[key] = str(value) if isinstance(value, Decimal) else value
        return row


_DECIMAL_FIELDS = {
    "mae_trigger_r": (Decimal("-100"), Decimal("-0.000001")),
    "giveback_trigger_r": (Decimal("0.000001"), Decimal("100")),
    "giveback_floor_r": (Decimal("-100"), Decimal("100")),
    "stuck_min_mfe_r": (ZERO, Decimal("100")),
    "dr_invalid_cut_pct": (Decimal("0.000001"), ONE),
    "fvg_invalid_cut_pct": (Decimal("0.000001"), ONE),
    "invalid_eps_bps": (ZERO, Decimal("10000")),
    "spread_buffer_mult": (ZERO, Decimal("100")),
    "dr_low": (ZERO, None),
    "manip_low": (ZERO, None),
    "swing_low": (ZERO, None),
    "fvg_lower": (ZERO, None),
}
_INT_FIELDS = {
    "stuck_minutes": (1, 525_600),
    "close_strikes": (1, 1_000),
    "cut_strikes": (0, 1_000),
    "min_minutes_before_cuts": (0, 525_600),
    "cooldown_minutes": (0, 525_600),
    "retry_cooldown_sec": (1, 86_400),
    "max_retries": (1, 1_000),
    "entry_tf_minutes": (0, 1_440),
    "persistence_seconds": (0, 86_400),
}
_STRING_FIELDS = {"schema_version", "family_group", "thesis_policy", "confirmation_mode"}
_BOOL_FIELDS = {"fvg_structure_invalidated"}
MANAGEMENT_KEYS = frozenset(set(_DECIMAL_FIELDS) | set(_INT_FIELDS) | _STRING_FIELDS | _BOOL_FIELDS)


def _strict_decimal(key: str, value: Any) -> Decimal:
    if isinstance(value, bool) or value is None or value == "":
        raise ManagementContractError(f"management_field_invalid:{key}")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ManagementContractError(f"management_field_invalid:{key}") from exc
    if not number.is_finite():
        raise ManagementContractError(f"management_field_invalid:{key}")
    return number


def parse_management(request: Mapping[str, Any]) -> ManagementPolicy:
    """The trade's policy: the EA's block, validated strictly, else defaults."""

    raw = request.get("management")
    if raw is None:
        return ManagementPolicy()
    if not isinstance(raw, Mapping):
        raise ManagementContractError("management_block_not_object")
    unknown = sorted(set(map(str, raw)) - MANAGEMENT_KEYS)
    if unknown:
        raise ManagementContractError("management_fields_unknown:" + ",".join(unknown))
    if raw.get("schema_version") != MANAGEMENT_SCHEMA_VERSION:
        raise ManagementContractError("management_schema_incompatible")
    values: dict[str, Any] = {"source": SOURCE_EA_REQUEST}
    for key, (low, high) in _DECIMAL_FIELDS.items():
        if key not in raw:
            raise ManagementContractError(f"management_field_missing:{key}")
        number = _strict_decimal(key, raw[key])
        if number < low or (high is not None and number > high):
            raise ManagementContractError(f"management_field_out_of_range:{key}")
        values[key] = number
    for key, (low, high) in _INT_FIELDS.items():
        if key not in raw:
            raise ManagementContractError(f"management_field_missing:{key}")
        number = _strict_decimal(key, raw[key])
        if number != number.to_integral_value() or not low <= number <= high:
            raise ManagementContractError(f"management_field_out_of_range:{key}")
        values[key] = int(number)
    for key in ("family_group", "thesis_policy", "confirmation_mode"):
        if not isinstance(raw.get(key), str):
            raise ManagementContractError(f"management_field_invalid:{key}")
        values[key] = str(raw[key])
    if not isinstance(raw.get("fvg_structure_invalidated"), bool):
        raise ManagementContractError("management_field_invalid:fvg_structure_invalidated")
    values["fvg_structure_invalidated"] = bool(raw["fvg_structure_invalidated"])
    if values["thesis_policy"] not in THESIS_POLICIES:
        raise ManagementContractError("management_thesis_policy_unsupported")
    if values["confirmation_mode"] not in CONFIRMATION_MODES:
        # Includes the MT5 asset-class policy file, which only MT5 can read.
        raise ManagementContractError("management_confirmation_mode_unsupported")
    if (
        values["confirmation_mode"] == MODE_CLOSED_ENTRY_TF_BAR
        and values["entry_tf_minutes"] not in KLINE_INTERVAL_MINUTES
    ):
        raise ManagementContractError("management_entry_tf_unsupported")
    return ManagementPolicy(**values)


def scaled_cut_fraction(base: Decimal, strikes: int, cut_strikes: int) -> Decimal:
    """``PenaltyWatcher::_ScaledCutPct``."""

    out = base
    if cut_strikes > 0 and strikes >= cut_strikes:
        multiplier = ONE + Decimal("0.5") * Decimal(strikes - cut_strikes + 1)
        out = min(ONE, base * multiplier)
    return out


def transition_allowed(current: str, desired: str) -> bool:
    """``PenaltyWatcher::_TransitionAllowed``."""

    if current == desired:
        return True
    if current == STATE_HEALTHY:
        return desired in {STATE_WARNING, STATE_THESIS_INVALID, STATE_EXITED}
    if current == STATE_WARNING:
        return desired in {STATE_HEALTHY, STATE_THESIS_INVALID, STATE_EXITED}
    if current == STATE_THESIS_INVALID:
        return desired == STATE_EXITED
    return False


def _action_strength(action: str) -> int:
    return {ACTION_NO_BROKER_ACTION: 0, ACTION_PARTIAL_CLOSE: 1, ACTION_FULL_CLOSE: 2}.get(action, -1)


def load_track(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except json.JSONDecodeError:
        value = {}
    track = value if isinstance(value, dict) else {}
    track.setdefault("schema_version", PENALTY_TRACK_SCHEMA_VERSION)
    track.setdefault("current_state", STATE_HEALTHY)
    track.setdefault("previous_state", "")
    track.setdefault("transition_ms", 0)
    track.setdefault("transition_reason", "")
    track.setdefault("mfe_price", "0")
    track.setdefault("mae_price", "0")
    track.setdefault("mfe_r", "0")
    track.setdefault("mae_r", "0")
    track.setdefault("strikes", 0)
    track.setdefault("last_reduction_ms", 0)
    track.setdefault("first_breach_ms", 0)
    track.setdefault("confirmed_ms", 0)
    track.setdefault("executed_action_ids", [])
    track.setdefault("action", {})
    track.setdefault("events", [])
    return track


def dump_track(track: Mapping[str, Any]) -> str:
    return json.dumps(track, sort_keys=True, separators=(",", ":"), allow_nan=False)


def action_pending(track: Mapping[str, Any]) -> bool:
    action = track.get("action") or {}
    return bool(action.get("action_id")) and str(action.get("lifecycle", "")) in PENDING_LIFECYCLES


def _event(track: dict[str, Any], now_ms: int, event_name: str, /, **fields: Any) -> None:
    events = list(track.get("events") or [])
    events.append({"at_ms": int(now_ms), "event": event_name, **fields})
    track["events"] = events[-MAX_EVENTS:]


def set_lifecycle(track: dict[str, Any], lifecycle: str, reason: str, now_ms: int) -> None:
    action = dict(track.get("action") or {})
    if not action:
        return
    action["lifecycle"] = lifecycle
    action["lifecycle_reason"] = reason
    action["lifecycle_ms"] = int(now_ms)
    track["action"] = action
    _event(
        track,
        now_ms,
        "action_lifecycle",
        action_id=action.get("action_id", ""),
        lifecycle=lifecycle,
        reason=reason,
    )


def _queue_action(
    track: dict[str, Any], action_id: str, requested: str, fraction: Decimal, reason: str, now_ms: int
) -> None:
    current = track.get("action") or {}
    if action_pending(track) and current.get("action_id") == action_id and current.get("requested_action") == requested:
        return
    if action_pending(track):
        set_lifecycle(track, LIFECYCLE_SUPERSEDED, "stronger_or_newer_management_action:" + reason, now_ms)
    track["action"] = {
        "action_id": action_id,
        "requested_action": requested,
        "requested_cut_fraction": str(max(ZERO, min(ONE, fraction))),
        "reason": reason,
        "retry_count": 0,
        "next_retry_ms": 0,
        "start_qty": "0",
        "cut_qty": "0",
        "lifecycle": "",
    }
    set_lifecycle(track, LIFECYCLE_DETECTED, reason, now_ms)
    set_lifecycle(track, LIFECYCLE_ELIGIBLE, reason, now_ms)


@dataclass(frozen=True)
class Observation:
    bid: Decimal
    ask: Decimal
    entry: Decimal
    stop: Decimal
    opened_ms: int
    now_ms: int


@dataclass(frozen=True)
class Evaluation:
    track: dict[str, Any]
    changed: bool
    current_r: Decimal
    desired_state: str
    trigger_reason: str
    thesis_raw: bool
    thesis_confirmed: bool
    action_required: bool


def evaluate(
    track_in: Mapping[str, Any],
    policy: ManagementPolicy,
    observation: Observation,
    *,
    closed_bar_close: Callable[[int], Decimal | None],
) -> Evaluation:
    """One ``PenaltyWatcher::Tick`` for one long Spot trade.

    ``closed_bar_close(interval_minutes)`` returns the close of the last closed
    kline, or ``None`` when it cannot be read; it is called only while a raw
    thesis breach is being confirmed by a closed-bar mode.
    """

    before = dump_track(track_in)
    track = load_track(before)
    px = observation.bid
    now = int(observation.now_ms)
    entry = observation.entry
    risk = entry - observation.stop
    if px <= 0 or entry <= 0 or risk <= 0:
        raise ValueError("penalty_observation_invalid")

    mfe_price = dec(track["mfe_price"])
    mae_price = dec(track["mae_price"])
    mfe_price = px if mfe_price <= 0 else max(mfe_price, px)
    mae_price = px if mae_price <= 0 else min(mae_price, px)
    current_r = (px - entry) / risk
    mfe_r = max(dec(track["mfe_r"]), max(ZERO, (mfe_price - entry) / risk))
    mae_r = max(dec(track["mae_r"]), max(ZERO, (entry - mae_price) / risk))
    track["mfe_price"], track["mae_price"] = str(mfe_price), str(mae_price)
    track["mfe_r"], track["mae_r"] = str(_q(mfe_r)), str(_q(mae_r))
    mfe_r = dec(track["mfe_r"])

    eps = policy.invalid_eps_bps / Decimal("10000") * px
    dr_invalid = policy.dr_low > 0 and px < policy.dr_low
    fvg_invalid = (policy.fvg_lower > 0 and px < policy.fvg_lower - eps) or policy.fvg_structure_invalidated
    levels = [level for level in (policy.manip_low, policy.swing_low) if level > 0]
    structural_level = min(levels) if levels else ZERO
    structural_invalid = structural_level > 0 and px < structural_level - eps
    severe = False
    trigger_level = ZERO
    if structural_invalid:
        trigger_level = structural_level
        severe = px < structural_level - max(eps, risk * SEVERE_GAP_RISK_FRACTION) or current_r <= SEVERE_CURRENT_R
    minutes_open = max(0, (now - int(observation.opened_ms)) // 60_000)
    time_ok = minutes_open >= policy.min_minutes_before_cuts or severe

    trigger_cut = False
    warning = False
    cut = ZERO
    reason = ""
    if structural_invalid and time_ok:
        trigger_cut, cut, reason = True, policy.dr_invalid_cut_pct, "structural_invalid"
    if fvg_invalid and structural_invalid and time_ok:
        trigger_cut, cut, reason = True, max(cut, policy.fvg_invalid_cut_pct), "fvg_and_structural_invalid"
    if dr_invalid and structural_invalid and time_ok:
        trigger_cut, cut, reason = True, max(cut, policy.dr_invalid_cut_pct), "dr_and_structural_invalid"
    if time_ok and current_r <= policy.mae_trigger_r:
        trigger_cut = warning = True
        cut = max(cut, WARNING_CUT_FRACTION)
        reason = reason or "mae_trigger"
    if time_ok and minutes_open >= policy.stuck_minutes and mfe_r < policy.stuck_min_mfe_r:
        trigger_cut = warning = True
        cut = max(cut, WARNING_CUT_FRACTION)
        reason = reason or "stuck_no_mfe"
    if time_ok and mfe_r >= policy.giveback_trigger_r and current_r <= policy.giveback_floor_r:
        trigger_cut = warning = True
        cut = max(cut, WARNING_CUT_FRACTION)
        reason = reason or "giveback"

    thesis_raw = structural_invalid and time_ok
    thesis_confirmed = False
    if not thesis_raw:
        track["first_breach_ms"] = 0
        track["confirmed_ms"] = 0
    else:
        if int(track["first_breach_ms"]) <= 0:
            track["first_breach_ms"] = now
        buffer = max(ZERO, observation.ask - observation.bid) * policy.spread_buffer_mult
        mode = policy.confirmation_mode
        if mode in {MODE_CLOSED_M1_BAR, MODE_CLOSED_ENTRY_TF_BAR}:
            interval = 1 if mode == MODE_CLOSED_M1_BAR else policy.entry_tf_minutes
            close = closed_bar_close(interval)
            thesis_confirmed = close is not None and trigger_level > 0 and close < trigger_level - buffer
        elif mode == MODE_N_SECOND_PERSISTENCE:
            thesis_confirmed = now - int(track["first_breach_ms"]) >= policy.persistence_seconds * 1000
        elif mode == MODE_PRICE_SPREAD_BUFFER:
            thesis_confirmed = trigger_level > 0 and px < trigger_level - buffer
        else:
            thesis_confirmed = True
        if thesis_confirmed and int(track["confirmed_ms"]) <= 0:
            track["confirmed_ms"] = now

    desired = STATE_THESIS_INVALID if thesis_confirmed else (STATE_WARNING if warning else STATE_HEALTHY)
    current = str(track["current_state"])
    if desired != current and not transition_allowed(current, desired):
        desired = current
    state_changed = desired != current
    if thesis_confirmed and int(track["confirmed_ms"]) > 0:
        evidence_ms = int(track["confirmed_ms"])
    elif state_changed or int(track["transition_ms"]) <= 0:
        evidence_ms = now
    else:
        evidence_ms = int(track["transition_ms"])
    transition_reason = "trigger_cleared" if desired == STATE_HEALTHY else reason
    if state_changed:
        track["previous_state"] = current
        track["current_state"] = desired
        track["transition_ms"] = now
        track["transition_reason"] = transition_reason
        _event(
            track,
            now,
            "transition",
            from_state=current,
            to_state=desired,
            reason=transition_reason,
            price=str(px),
            cur_r=str(_q(current_r)),
            mfe_r=track["mfe_r"],
            mae_r=track["mae_r"],
            raw_thesis_breach=thesis_raw,
            confirmed=thesis_confirmed,
            confirmation_mode=policy.confirmation_mode,
        )
        if desired == STATE_HEALTHY and action_pending(track):
            set_lifecycle(track, LIFECYCLE_SUPERSEDED, "management_trigger_cleared_before_execution", now)

    strikes = int(track["strikes"])
    action_required = desired in {STATE_WARNING, STATE_THESIS_INVALID} and (
        trigger_cut or thesis_confirmed or (desired == STATE_THESIS_INVALID and action_pending(track))
    )
    executed = list(track.get("executed_action_ids") or [])
    if action_required:
        existing = track.get("action") or {}
        if action_pending(track) and not state_changed:
            action_id = str(existing["action_id"])
        else:
            action_id = f"{desired}:{transition_reason}:{evidence_ms}"
        if policy.thesis_policy == POLICY_ORIGINAL_SL_TP_ONLY and desired == STATE_THESIS_INVALID:
            if action_id not in executed:
                _queue_action(track, action_id, ACTION_NO_BROKER_ACTION, ZERO, "original_sl_tp_only_policy", now)
                executed.append(action_id)
                track["executed_action_ids"] = executed[-MAX_EVENTS:]
                set_lifecycle(track, LIFECYCLE_SUCCEEDED, "policy_requires_no_broker_intervention", now)
        else:
            force_full = desired == STATE_THESIS_INVALID and policy.thesis_policy == POLICY_FULL_EXIT
            if strikes + 1 >= policy.close_strikes:
                force_full = True
            requested = ACTION_FULL_CLOSE if force_full else ACTION_PARTIAL_CLOSE
            fraction = (
                ONE
                if force_full
                else scaled_cut_fraction(max(MIN_CUT_FRACTION, cut), strikes + 1, policy.cut_strikes)
            )
            need_new = (
                not existing.get("action_id")
                or (existing.get("action_id") != action_id and action_id not in executed)
                or (action_pending(track) and _action_strength(requested) > _action_strength(str(existing.get("requested_action", ""))))
                or (state_changed and existing.get("action_id") != action_id)
            )
            if need_new and action_id not in executed:
                _queue_action(track, action_id, requested, fraction, transition_reason, now)
    elif action_pending(track) and desired == str(track["current_state"]):
        set_lifecycle(track, LIFECYCLE_SUPERSEDED, "management_action_no_longer_applicable", now)

    return Evaluation(
        track=track,
        changed=dump_track(track) != before,
        current_r=current_r,
        desired_state=desired,
        trigger_reason=reason,
        thesis_raw=thesis_raw,
        thesis_confirmed=thesis_confirmed,
        action_required=action_required,
    )


SUBMIT = "submit"
DEFERRED = "deferred"
TERMINAL = "terminal"
IDLE = "idle"


def submission_decision(track: dict[str, Any], policy: ManagementPolicy, now_ms: int) -> str:
    """``PenaltyWatcher::_ProcessPendingAction`` up to the broker call."""

    if not action_pending(track):
        return IDLE
    action = track["action"]
    if str(action.get("action_id")) in (track.get("executed_action_ids") or []):
        return IDLE
    last = int(track.get("last_reduction_ms") or 0)
    cooldown_until = last + policy.cooldown_minutes * 60_000 if last > 0 else 0
    retry_at = max(cooldown_until, int(action.get("next_retry_ms") or 0))
    if retry_at > now_ms:
        action["next_retry_ms"] = retry_at
        if action.get("lifecycle") != LIFECYCLE_DEFERRED_COOLDOWN:
            set_lifecycle(track, LIFECYCLE_DEFERRED_COOLDOWN, "management_retry_cooldown_active", now_ms)
        return DEFERRED
    if int(action.get("retry_count") or 0) >= max(1, policy.max_retries):
        set_lifecycle(track, LIFECYCLE_FAILED_TERMINAL, "management_retry_limit_exhausted", now_ms)
        return TERMINAL
    return SUBMIT


@dataclass(frozen=True)
class CutPlan:
    requested_action: str
    quantity: Decimal
    full: bool
    adjustment: str


def plan_cut(
    *,
    requested_action: str,
    fraction: Decimal,
    managed: Decimal,
    qty_step: Decimal,
    min_qty: Decimal,
    min_notional: Decimal,
    bid: Decimal,
    stop: Decimal,
) -> CutPlan:
    """The Spot quantity a management action sells, and whether it is final."""

    sellable = _floor(managed, qty_step)
    if requested_action == ACTION_FULL_CLOSE:
        return CutPlan(ACTION_FULL_CLOSE, sellable, True, "")
    cut = _floor(managed * fraction, qty_step)
    adjustment = ""
    floor_qty = max(min_qty, _ceil(min_notional / bid, qty_step) if bid > 0 else min_qty)
    if cut < floor_qty:
        cut, adjustment = _ceil(floor_qty, qty_step), "cut_raised_to_exchange_minimum"
    remainder = managed - cut
    if cut >= sellable or remainder < min_qty or remainder * stop < min_notional:
        return CutPlan(ACTION_FULL_CLOSE, sellable, True, "remainder_unprotectable_escalated_to_full_close")
    return CutPlan(ACTION_PARTIAL_CLOSE, cut, False, adjustment)


def begin_submission(track: dict[str, Any], plan: CutPlan, *, start_qty: Decimal, policy: ManagementPolicy, now_ms: int) -> None:
    action = dict(track["action"])
    action["retry_count"] = int(action.get("retry_count") or 0) + 1
    action["last_attempt_ms"] = int(now_ms)
    action["next_retry_ms"] = int(now_ms) + max(1, policy.retry_cooldown_sec) * 1000
    action["start_qty"] = str(start_qty)
    action["cut_qty"] = str(plan.quantity)
    action["submitted_action"] = plan.requested_action
    action["quantity_adjustment"] = plan.adjustment
    track["action"] = action
    set_lifecycle(track, LIFECYCLE_SUBMISSION_ATTEMPTED, "management_close_submitted_to_exchange", now_ms)


def record_action_outcome(track: dict[str, Any], *, succeeded: bool, fully_closed: bool, reason: str, now_ms: int) -> None:
    if not action_pending(track):
        return
    action = track["action"]
    if succeeded:
        executed = list(track.get("executed_action_ids") or [])
        executed.append(str(action.get("action_id")))
        track["executed_action_ids"] = executed[-MAX_EVENTS:]
        track["strikes"] = int(track.get("strikes") or 0) + 1
        track["last_reduction_ms"] = int(now_ms)
        set_lifecycle(track, LIFECYCLE_SUCCEEDED, reason, now_ms)
        if fully_closed:
            previous = str(track.get("current_state", STATE_HEALTHY))
            track["previous_state"] = previous
            track["current_state"] = STATE_EXITED
            track["transition_ms"] = int(now_ms)
            track["transition_reason"] = "management_full_close_verified"
            _event(track, now_ms, "transition", from_state=previous, to_state=STATE_EXITED, reason=track["transition_reason"])
    else:
        set_lifecycle(track, LIFECYCLE_FAILED_RETRYABLE, reason, now_ms)


def supersede_for_foreign_close(track: dict[str, Any], now_ms: int) -> None:
    if action_pending(track):
        set_lifecycle(track, LIFECYCLE_SUPERSEDED, "position_closed_by_other_authority", now_ms)


def _floor(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("quantity_step_missing")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def _ceil(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("quantity_step_missing")
    return (value / step).to_integral_value(rounding=ROUND_UP) * step


def _q(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.000001"))
