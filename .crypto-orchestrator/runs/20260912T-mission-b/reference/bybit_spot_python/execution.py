from __future__ import annotations

from copy import deepcopy
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from .analytics import (
    derive_volatility_profile,
    derive_policy_bucket,
    derive_subtype_key,
    export_diagnosis_report,
    export_expectancy_report,
    export_fvg_efficiency_report,
    export_overfitting_report,
    export_snapshot_vision_feature_report,
    export_stop_efficiency_report,
    export_strategy_governance_reports,
    export_subtype_backtest_report,
    export_target_efficiency_report,
    scorecard_model_score,
)
from .config import RuntimeConfig
from .diagnosis import DiagnosisEngine, attach_diagnosis_to_payload
from .exchange import BybitExchangeAdapter
from .models import Candle, ChildOrder, OrderIntent, SymbolSpec, TradeEnvelope, TradePlan, TradeResult
from .process_log import bot_info, num, plan_brief, short_text
from .state import StateStore
from .utils import floor_notional_qty, now_ts, risk_multiple, round_price, safe_div, short_order_link_id, timeframe_to_seconds


LOGGER = logging.getLogger(__name__)

TERMINAL_ORDER_STATUSES = {"Filled", "Cancelled", "Rejected", "Deactivated"}
EXECUTION_FUNNEL_COUNTER_KEYS = (
    "market_attempts",
    "pending_orders_placed",
    "pending_fills",
    "pending_expiries",
    "trades_opened",
)

ACTIVE_ENVELOPE_STATUSES = {
    "pending_entry",
    "open",
    "open_partial",
    "open_protected",
    "open_exchange_protected",
    "flattening",
    "reducing",
    "opening",
    "position_open",
    "protecting_position",
    "tp1_reduce_pending",
    "partial_reduced",
    "closing",
    "liquidation_risk",
    "protection_failed",
}

TRADE_RESULT_SCHEMA_DEFAULTS: dict[str, Any] = {
    "product_mode": "spot",
    "product_category": "spot",
    "order_intent": "",
    "position_side": "",
    "position_idx": 0,
    "leverage": 0.0,
    "leverage_retry_attempts": 0,
    "leverage_retry_final": 0.0,
    "leverage_retry_error": "",
    "leverage_retry_history": [],
    "margin_mode": "",
    "risk_model_used": "spot_inventory",
    "position_value": 0.0,
    "initial_margin": 0.0,
    "maintenance_margin": 0.0,
    "liquidation_price": 0.0,
    "liquidation_distance_r": 0.0,
    "funding_paid": 0.0,
    "funding_received": 0.0,
    "funding_net": 0.0,
    "funding_rate": 0.0,
    "next_funding_time": 0,
    "minutes_to_funding": 0.0,
    "mark_price_entry": 0.0,
    "mark_price_exit": 0.0,
    "index_price_entry": 0.0,
    "index_price_exit": 0.0,
    "mark_last_deviation_pct": 0.0,
    "tp_sl_mode": "",
    "tp_trigger_by": "",
    "sl_trigger_by": "",
    "reduce_only_exit_ok": True,
    "anti_flip_guard_ok": True,
    "anti_flip_guard_reason": "",
    "reversal_two_step_required": False,
    "position_tpsl_verified": False,
    "position_tpsl_verify_error": "",
    "position_tpsl_fallback_used": False,
    "position_tpsl_attach_retry_count": 0,
    "reduce_only_qty_clamped": False,
    "reduce_only_original_qty": 0.0,
    "reduce_only_final_qty": 0.0,
    "po3_type": "",
    "po3_subtype": "",
    "po3_state": "",
    "po3_state_reason": "",
    "po3_discovery_tier": "",
    "po3_execution_tier": "",
    "source_t_sweep": 0,
    "source_t_disp": 0,
    "source_t_bos": 0,
    "lineage_root_id": "",
    "setup_id": "",
    "candidate_id": "",
    "parent_po3_context_id": "",
    "fvg_id": "",
    "fvg_subtype": "",
    "fvg_execution_class": "",
    "fvg_touch_state": "",
    "fvg_touch_depth_frac": 0.0,
    "fvg_mitigation_quality": "",
    "stop_model": "",
    "stop_source": "",
    "stop_quality_category": "",
    "structural_invalidation_price": 0.0,
    "structural_invalidation_source": "",
    "target_source": "",
    "target_object": {},
    "target_ladder": [],
    "target_capped": False,
    "regime_bucket": "",
    "market_regime": "",
    "volatility_profile": "",
    "event_risk_class": "none",
    "ai_decision_source": "",
    "ai_rejection_codes": [],
    "ai_missing_confirmations": [],
    "ai_invalidation_risks": [],
    "final_action": "",
    "final_action_reason": "",
    "planned_rr2": 0.0,
    "live_rr2": 0.0,
    "realized_r": 0.0,
    "fill_slippage_r": 0.0,
    "drift_r": 0.0,
    "drift_direction": "",
    "drift_reason": "",
    "rr_degradation_reason": "",
    "management_impact_r": 0.0,
    "spread_abs": 0.0,
    "spread_ticks": 0.0,
    "spread_r": 0.0,
    "top_book_notional": 0.0,
    "book_to_order_ratio": 0.0,
    "management_profile": "",
    "be_trigger_reason": "",
    "be_block_reason": "",
    "trailing_source": "",
    "trailing_reason": "",
    "concept_integrity_summary": {},
    "concept_integrity_summary_text": "",
    "strategy_version": "",
    "config_hash": "",
    "code_version": "",
    "exploration_mode": "",
    "exploration_reason": "",
    "evidence_sample_count": 0,
    "conflicting_context_summary": {},
}


class ExecutionManager:
    def __init__(self, config: RuntimeConfig, exchange: BybitExchangeAdapter, state: StateStore):
        self.config = config
        self.exchange = exchange
        self.state = state
        self._order_link_nonce = 0
        self._native_oco_disabled_reason = ""
        self._funnel_counters: dict[str, int] = {key: 0 for key in EXECUTION_FUNNEL_COUNTER_KEYS}

    def _bump_funnel_counter(self, key: str, amount: int = 1) -> None:
        if key not in self._funnel_counters or amount <= 0:
            return
        self._funnel_counters[key] += amount

    def consume_funnel_counters(self) -> dict[str, int]:
        counters = dict(self._funnel_counters)
        self._funnel_counters = {key: 0 for key in EXECUTION_FUNNEL_COUNTER_KEYS}
        return counters

    def _is_derivatives(self) -> bool:
        return bool(self.config.is_derivatives)

    def _mark_block(self, plan: TradePlan, code: str) -> None:
        plan.deterministic_block_reason = code
        if code not in plan.deterministic_block_codes:
            plan.deterministic_block_codes.append(code)

    def _entry_side(self, plan: TradePlan) -> str:
        return "Buy" if plan.is_buy else "Sell"

    def _exit_side(self, plan: TradePlan) -> str:
        return "Sell" if plan.is_buy else "Buy"

    def _position_side(self, plan: TradePlan) -> str:
        return "Long" if plan.is_buy else "Short"

    def _position_idx_for_plan(self, plan: TradePlan) -> int:
        if not self._is_derivatives():
            return 0
        if self.config.derivatives_position_mode == "hedge":
            return 1 if plan.is_buy else 2
        return 0

    def _order_intent_for_plan(self, plan: TradePlan) -> OrderIntent:
        if self._is_derivatives():
            return OrderIntent.OPEN_LONG if plan.is_buy else OrderIntent.OPEN_SHORT
        return OrderIntent.SPOT_BUY if plan.is_buy else OrderIntent.SPOT_SELL

    def _apply_product_fields(self, plan: TradePlan) -> None:
        profile = self.config.product_profile()
        plan.product_mode = profile.mode.value
        plan.product_category = profile.category
        open_intents = {OrderIntent.SPOT_BUY.value, OrderIntent.SPOT_SELL.value, OrderIntent.OPEN_LONG.value, OrderIntent.OPEN_SHORT.value}
        if not plan.order_intent or plan.order_intent in open_intents:
            plan.order_intent = self._order_intent_for_plan(plan).value
        plan.position_idx = self._position_idx_for_plan(plan)
        plan.position_side = self._position_side(plan) if self._is_derivatives() else ("Long" if plan.is_buy else "")
        plan.reduce_only = bool(plan.reduce_only)
        plan.close_on_trigger = bool(plan.close_on_trigger)
        if self._is_derivatives():
            configured_leverage = float(self.config.derivatives_buy_leverage if plan.is_buy else self.config.derivatives_sell_leverage)
            if configured_leverage <= 0:
                configured_leverage = float(self.config.derivatives_leverage)
            lowered_leverage = float(plan.leverage_retry_final or 0.0)
            if lowered_leverage <= 0 and 0 < float(plan.leverage or 0.0) < configured_leverage:
                lowered_leverage = float(plan.leverage)
            plan.leverage = lowered_leverage if lowered_leverage > 0 else configured_leverage
            plan.margin_mode = self.config.derivatives_margin_mode
            plan.trigger_by = self.config.derivatives_sl_trigger_by
            plan.tp_trigger_by = self.config.derivatives_tp_trigger_by
            plan.sl_trigger_by = self.config.derivatives_sl_trigger_by
            plan.tp_sl_mode = self.config.derivatives_tpsl_mode
            plan.risk_model_used = "derivatives_margin_liquidation_funding"
        else:
            plan.leverage = 0.0
            plan.margin_mode = ""
            plan.risk_model_used = "spot_inventory"

    @staticmethod
    def _position_row_size(row: dict[str, Any]) -> float:
        try:
            return abs(float(row.get("size", 0.0) or 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _query_live_derivatives_positions(self, symbol: str | None = None) -> tuple[list[dict[str, Any]], bool]:
        if getattr(self.exchange, "private_ready", True) is False:
            return [], False
        getter = getattr(self.exchange, "get_positions", None)
        if not callable(getter):
            return [], False
        try:
            return list(getter(symbol) or []), True
        except Exception as exc:
            LOGGER.warning("Failed to query derivatives positions for %s: %s", symbol or "all", exc)
            return [], False

    def _live_derivatives_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        rows, _ = self._query_live_derivatives_positions(symbol)
        return rows

    def _matching_live_position_with_lookup(self, plan: TradePlan) -> tuple[dict[str, Any] | None, bool]:
        target_side = "Buy" if plan.is_buy else "Sell"
        target_idx = self._position_idx_for_plan(plan)
        rows, lookup_ok = self._query_live_derivatives_positions(plan.symbol)
        for row in rows:
            if self._position_row_size(row) <= 0:
                continue
            row_side = str(row.get("side", "") or "")
            row_idx = int(float(row.get("positionIdx", 0) or 0))
            if row_side == target_side and row_idx == target_idx:
                return row, lookup_ok
        return None, lookup_ok

    def _matching_live_position(self, plan: TradePlan) -> dict[str, Any] | None:
        position, _ = self._matching_live_position_with_lookup(plan)
        return position

    def _opposite_live_position_exists(self, plan: TradePlan) -> bool:
        target_side = "Buy" if plan.is_buy else "Sell"
        for row in self._live_derivatives_positions(plan.symbol):
            if self._position_row_size(row) <= 0:
                continue
            if str(row.get("side", "") or "") != target_side:
                return True
        return False

    def _active_statuses(self) -> set[str]:
        return ACTIVE_ENVELOPE_STATUSES

    def _envelope_notional(self, envelope: TradeEnvelope) -> float:
        plan = envelope.plan
        explicit = float(plan.notional_value or 0.0)
        if explicit > 0:
            return explicit
        price = plan.filled_entry or plan.entry_est
        return max(0.0, price) * max(0.0, envelope.remaining_qty or envelope.base_qty or plan.initial_volume)

    def _active_notional(self, envelopes: list[TradeEnvelope], *, symbol: str | None = None) -> float:
        total = 0.0
        for envelope in envelopes:
            if envelope.status not in self._active_statuses():
                continue
            if symbol and envelope.symbol != symbol:
                continue
            total += self._envelope_notional(envelope)
        return total

    def _estimate_liquidation_price(self, plan: TradePlan, entry: float) -> float:
        if not self._is_derivatives() or entry <= 0:
            return 0.0
        leverage = max(1.0, float(plan.leverage or self.config.derivatives_leverage or 1.0))
        buffer = 0.80 / leverage
        return entry * (1.0 - buffer) if plan.is_buy else entry * (1.0 + buffer)

    def _update_liquidation_fields(self, plan: TradePlan, entry: float) -> None:
        risk = abs(entry - plan.sl)
        has_filled_position = bool(plan.filled_entry > 0 or plan.entry_filled_qty > 0)
        liq = plan.liquidation_price_est if has_filled_position and plan.liquidation_price_est > 0 else self._estimate_liquidation_price(plan, entry)
        plan.liquidation_price_est = liq
        plan.liquidation_distance_pct = abs(entry - liq) / entry if entry > 0 and liq > 0 else 0.0
        plan.liquidation_distance_r = abs(entry - liq) / risk if risk > 0 and liq > 0 else 0.0

    def _derivatives_liquidation_block(self, plan: TradePlan, entry: float) -> str:
        self._update_liquidation_fields(plan, entry)
        if plan.liquidation_price_est <= 0:
            return ""
        if plan.liquidation_distance_r < float(self.config.derivatives_min_liquidation_distance_r):
            return "liquidation_too_close"
        if plan.liquidation_distance_pct < float(self.config.derivatives_min_liquidation_distance_pct):
            return "liquidation_too_close"
        if plan.is_buy and plan.sl <= plan.liquidation_price_est:
            return "liquidation_before_stop"
        if (not plan.is_buy) and plan.sl >= plan.liquidation_price_est:
            return "liquidation_before_stop"
        return ""

    def _minutes_to_funding(self, next_funding_time: int) -> float:
        if next_funding_time <= 0:
            return 0.0
        return (int(next_funding_time) - now_ts()) / 60.0

    def _derivatives_funding_block(self, plan: TradePlan) -> str:
        if not self.config.derivatives_funding_filter_enable:
            return ""
        funding_rate = float(plan.funding_rate or 0.0)
        minutes_to_funding = self._minutes_to_funding(int(plan.next_funding_time or 0))
        plan.minutes_to_funding = minutes_to_funding
        adverse = (plan.is_buy and funding_rate > 0) or ((not plan.is_buy) and funding_rate < 0)
        if adverse and abs(funding_rate) >= float(self.config.derivatives_max_adverse_funding_rate):
            if 0 <= minutes_to_funding <= float(self.config.derivatives_funding_block_minutes_before):
                plan.funding_risk_score = min(1.0, abs(funding_rate) / max(float(self.config.derivatives_max_adverse_funding_rate), 1e-12))
                return "adverse_funding_window"
        if -float(self.config.derivatives_funding_block_minutes_after) <= minutes_to_funding < 0:
            plan.funding_risk_score = max(plan.funding_risk_score, 0.5)
            return "post_funding_noise_window"
        return ""

    def _derivatives_market_block(self, plan: TradePlan) -> str:
        if self.config.derivatives_use_mark_price_for_risk and plan.mark_last_deviation_pct > self.config.derivatives_max_mark_last_deviation_pct:
            return "mark_last_deviation_too_high"
        return ""

    def _derivatives_integrity_block(self, plan: TradePlan, envelopes: list[TradeEnvelope]) -> str:
        if not self._is_derivatives():
            if not plan.is_buy:
                return "product_mode_integrity_failed"
            return ""
        plan.anti_flip_guard_ok = True
        plan.anti_flip_guard_reason = ""
        plan.reversal_two_step_required = False
        if not plan.position_side or plan.position_idx not in {0, 1, 2}:
            plan.anti_flip_guard_ok = False
            plan.anti_flip_guard_reason = "position_mode_mismatch"
            return "derivatives_position_mode_mismatch"
        if (not plan.is_buy) and not self.config.derivatives_allow_shorts:
            plan.anti_flip_guard_ok = False
            plan.anti_flip_guard_reason = "shorts_disabled"
            return "derivatives_short_disabled"
        for envelope in envelopes:
            if envelope.status not in self._active_statuses() or envelope.symbol != plan.symbol:
                continue
            if bool(envelope.plan.is_buy) != bool(plan.is_buy):
                plan.anti_flip_guard_ok = False
                plan.reversal_two_step_required = bool(self.config.derivatives_allow_reversal)
                plan.anti_flip_guard_reason = "opposite_internal_position_exists"
                return "derivatives_opposite_position_exists" if self.config.derivatives_allow_reversal else "anti_flip_guard_blocked"
        if self._opposite_live_position_exists(plan):
            plan.anti_flip_guard_ok = False
            plan.reversal_two_step_required = bool(self.config.derivatives_allow_reversal)
            plan.anti_flip_guard_reason = "opposite_live_position_exists"
            return "derivatives_opposite_position_exists" if self.config.derivatives_allow_reversal else "anti_flip_guard_blocked"
        return ""

    def _is_live_derivatives_production(self) -> bool:
        return bool(self._is_derivatives() and not self.config.bybit.testnet and not self.config.bybit.demo and not self.config.dry_run)

    def _latest_product_smoke_test(self) -> dict[str, Any]:
        state_payload = self.state.get_value("product_smoke_test_latest") or {}
        export_payload: dict[str, Any] = {}
        try:
            path = Path(self.config.storage.exports_dir) / "product_smoke_test.json"
            if path.exists():
                export_payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            export_payload = {}
        if not state_payload:
            return export_payload
        if not export_payload:
            return state_payload
        return state_payload if int(state_payload.get("completed_at", 0) or 0) >= int(export_payload.get("completed_at", 0) or 0) else export_payload

    def _derivatives_entry_readiness_block(self) -> str:
        if not self._is_derivatives() or getattr(self.exchange, "is_historical_replay", False):
            return ""
        verified_state = self.state.get_value("derivatives_configuration_verified") or {}
        readiness = self.state.get_value("derivatives_readiness_latest") or {}
        if verified_state and not bool(verified_state.get("verified")):
            return "derivatives_startup_config_not_verified"
        if readiness:
            if not bool(readiness.get("ready_for_new_entries")):
                reason = str(readiness.get("blocking_reason", "") or "")
                if reason == "open_orders_or_positions_present":
                    return "derivatives_startup_config_not_verified"
                if reason in {"derivatives_position_mode_mismatch", "derivatives_partial_tpsl_not_supported"}:
                    return reason
                return "derivatives_not_ready_for_new_entries"
        elif not self.config.dry_run:
            return "derivatives_not_ready_for_new_entries"
        if self._is_live_derivatives_production():
            if not self.config.derivatives_live_ack:
                return "live_derivatives_ack_missing"
            if readiness and not bool(readiness.get("ready_for_new_entries")):
                return "derivatives_not_ready_for_new_entries"
            if self.config.derivatives_require_smoke_test:
                smoke = self._latest_product_smoke_test()
                smoke_age = now_ts() - int(smoke.get("completed_at", 0) or 0)
                if not bool(smoke.get("passed")) or smoke_age < 0 or smoke_age > 24 * 60 * 60:
                    return "live_derivatives_smoke_test_missing"
        return ""

    def _annotate_snapshot_product_fields(self, plan: TradePlan, snapshot: dict[str, float] | None = None) -> None:
        self._apply_product_fields(plan)
        if not snapshot:
            return
        plan.mark_price_at_signal = float(snapshot.get("mark_price", 0.0) or 0.0)
        plan.index_price_at_signal = float(snapshot.get("index_price", 0.0) or 0.0)
        plan.funding_rate = float(snapshot.get("funding_rate", 0.0) or 0.0)
        plan.next_funding_time = int(snapshot.get("next_funding_time", 0.0) or 0)
        plan.mark_last_deviation_pct = float(snapshot.get("mark_last_deviation_pct", 0.0) or 0.0)

    @staticmethod
    def _rr_degradation_reason(plan: TradePlan) -> str:
        reasons: list[str] = []
        if abs(float(plan.drift_r or 0.0)) > 0.05:
            reasons.append("entry_drift")
        if abs(float(plan.fill_slippage_r or 0.0)) > 0.05 or abs(float(plan.slippage_penalty_r or 0.0)) > 0.05:
            reasons.append("slippage")
        if plan.be_moved_at > 0 or plan.trailing_stop_improved or str(plan.exit_path or "").startswith(("tp1", "penalty", "breakeven", "be")):
            reasons.append("management")
        if plan.realized_r <= 0 and plan.mfe_r > 0:
            reasons.append("target_not_reached")
        return ",".join(reasons) if reasons else "none"

    def _complete_trade_result_schema(self, payload: dict[str, Any]) -> dict[str, Any]:
        filled: list[str] = []
        for key, default in TRADE_RESULT_SCHEMA_DEFAULTS.items():
            if key not in payload:
                payload[key] = deepcopy(default)
                filled.append(key)
        payload["schema_complete"] = True
        payload["schema_defaults_filled"] = filled
        payload["trade_result_schema_version"] = "trade_result_v2"
        return payload

    def _plan_rr2(self, plan: TradePlan) -> float:
        risk = abs(plan.entry_est - plan.sl)
        if risk <= 0:
            return 0.0
        return abs(plan.tp2 - plan.entry_est) / risk

    def _effective_rr2_floor(self, plan: TradePlan) -> float:
        symbol_floor = self._plan_threshold(plan, "min_live_rr2", self.config.min_live_rr2)
        return max(float(symbol_floor), float(plan.required_rr2 or 0.0), float(plan.required_rr2_by_branch or 0.0))

    @staticmethod
    def _plan_threshold(plan: TradePlan, key: str, default: Any) -> Any:
        value = plan.symbol_thresholds.get(key) if isinstance(plan.symbol_thresholds, dict) else None
        if value is None:
            return default
        try:
            if isinstance(default, int) and not isinstance(default, bool):
                return int(value)
            if isinstance(default, float):
                return float(value)
        except (TypeError, ValueError):
            return default
        return value

    def _liquidity_rr(self, plan: TradePlan) -> float:
        risk = abs(plan.entry_est - plan.sl)
        if risk <= 0 or plan.po3.liquidity_target <= 0:
            return 0.0
        reward = plan.po3.liquidity_target - plan.entry_est if plan.is_buy else plan.entry_est - plan.po3.liquidity_target
        return reward / risk if reward > 0 else 0.0

    def _po3_subtype(self, plan: TradePlan) -> str:
        if getattr(plan, "po3_subtype", ""):
            return plan.po3_subtype
        if plan.po3.po3_subtype:
            return plan.po3.po3_subtype
        if plan.po3_type:
            return plan.po3_type
        parts = ["bull" if plan.is_buy else "bear"]
        if plan.po3.sweep_running:
            parts.append("running")
        if plan.po3.has_sweep:
            parts.append("sweep")
        if plan.po3.has_displacement:
            parts.append("disp")
        if plan.po3.has_bos:
            parts.append("bos")
        if plan.po3.in_killzone:
            parts.append("killzone")
        return "_".join(parts)

    def _fvg_subtype(self, plan: TradePlan) -> str:
        width = abs(plan.fvg.upper - plan.fvg.lower)
        if width <= 0:
            width_bucket = "flat"
        elif width <= max(abs(plan.entry_est) * 0.002, 1e-12):
            width_bucket = "tight"
        elif width <= max(abs(plan.entry_est) * 0.006, 1e-12):
            width_bucket = "normal"
        else:
            width_bucket = "wide"
        quality = "clean" if plan.fvg.cleanliness_score >= 6 else "mixed"
        return f"{'bull' if plan.fvg.bullish else 'bear'}_{width_bucket}_{quality}"

    def _regime_bucket(self, plan: TradePlan) -> str:
        if plan.news_risk >= 1.0:
            return "news_risk"
        if plan.expansion_score >= self.config.expansion_ratio_max:
            return "shock_expansion"
        if plan.trend_strength >= max(self.config.trend_strength_min, 0.8) and plan.adx_value >= max(self.config.adx_min, 25.0):
            return "strong_trend"
        if plan.expansion_score <= self.config.expansion_ratio_min:
            return "compression"
        return "balanced"

    def _trade_risk_money(self, envelope: TradeEnvelope) -> float:
        entry = envelope.plan.filled_entry or envelope.plan.entry_est
        qty = max(envelope.plan.entry_filled_qty, envelope.base_qty)
        return abs(entry - envelope.plan.sl) * qty

    def _pending_entry_anchor_ts(self, envelope: TradeEnvelope) -> int:
        return max(
            int(envelope.last_event_at or 0),
            int(envelope.plan.planned_at or 0),
            int(envelope.plan.created_at or 0),
        )

    def _pending_expiry_minutes(self, envelope: TradeEnvelope) -> int:
        explicit = max(0, int(self._plan_threshold(envelope.plan, "pending_expiry", self.config.pending_order_expiry_min) or 0))
        if explicit > 0:
            return explicit
        tf_seconds = timeframe_to_seconds(envelope.plan.htf or self.config.htf)
        if tf_seconds >= 86400:
            return max(0, int(self.config.pending_order_expiry_d1_min))
        if tf_seconds >= 14400:
            return max(0, int(self.config.pending_order_expiry_h4_min))
        return max(0, int(self.config.pending_order_expiry_h1_min))

    def _pending_entry_is_expired(self, envelope: TradeEnvelope) -> bool:
        expiry_min = self._pending_expiry_minutes(envelope)
        if expiry_min <= 0:
            return False
        anchor_ts = self._pending_entry_anchor_ts(envelope)
        if anchor_ts <= 0:
            return False
        return now_ts() >= anchor_ts + (expiry_min * 60)

    def _cancel_expired_pending_entry(self, envelope: TradeEnvelope, reason: str = "pending_entry_expired") -> bool:
        if envelope.entry_order_link_id or envelope.entry_order_id:
            try:
                self.exchange.cancel_order(
                    envelope.symbol,
                    order_id=envelope.entry_order_id,
                    order_link_id=envelope.entry_order_link_id,
                )
            except Exception as exc:
                if not self._is_missing_order_error(exc):
                    LOGGER.warning(
                        "%s pending entry expired but cancel failed; keeping it active for retry: %s",
                        envelope.trade_key,
                        exc,
                    )
                    return False
                LOGGER.debug("%s pending entry already absent while expiring", envelope.trade_key)
        envelope.status = "cancelled"
        envelope.notes = reason
        envelope.plan.pending_deletion_reason = "expiry_reached" if "expired" in reason else reason
        envelope.plan.invalidation_severity = envelope.plan.invalidation_severity or "soft"
        envelope.plan.invalidation_level = envelope.plan.invalidation_level or ("low" if envelope.plan.invalidation_severity == "soft" else "high")
        envelope.last_event_at = max(envelope.last_event_at, now_ts())
        self.state.delete_penalty_state(envelope.symbol, envelope.entry_order_id or envelope.trade_key)
        self.state.upsert_trade_envelope(envelope)
        self._bump_funnel_counter("pending_expiries")
        return True

    def _sync_fee_totals(self, plan: TradePlan) -> None:
        plan.fees_paid = plan.entry_fee + plan.exit_fee

    def _next_order_link_id(self, trade_key: str, role: str) -> str:
        # Bybit requires orderLinkId values to stay globally unique, even across
        # later rebuilds of the same exit graph.
        self._order_link_nonce += 1
        stamp = f"{int(time.time() * 1000):x}{self._order_link_nonce:x}"
        magic = str(self.config.bot_magic_number or "").strip()
        namespaced_key = f"{magic}-{trade_key}" if magic and not str(trade_key).startswith(f"{magic}-") else trade_key
        return short_order_link_id(f"{namespaced_key}-{stamp}", role)

    def _target_prefers_story(self, plan: TradePlan) -> bool:
        return plan.po3.target_model in {
            "narrative_liquidity",
            "session_liquidity",
            "htf_liquidity",
            "trend_projection",
            "weekly_liquidity",
            "daily_liquidity",
            "equal_high_low_liquidity",
            "session_expansion",
        }

    def _stop_trading_active(self, *, wallet_balance: float, equity: float) -> bool:
        if self.config.stop_trading_enable:
            if self.config.stop_at_equity_below > 0 and equity < self.config.stop_at_equity_below:
                return True
            if self.config.stop_at_balance_below > 0 and wallet_balance < self.config.stop_at_balance_below:
                return True
        if self.config.daily_risk_circuit_enable and self._daily_risk_circuit_state(wallet_balance=wallet_balance, equity=equity).get("active"):
            return True
        return False

    @staticmethod
    def _trading_day_start_ts(ts: int) -> int:
        stamp = max(0, int(ts or 0))
        return stamp - (stamp % 86400)

    def _daily_risk_circuit_state(self, *, wallet_balance: float, equity: float) -> dict[str, Any]:
        current_ts = now_ts()
        day_start_ts = self._trading_day_start_ts(current_ts)
        anchor = self.state.get_value("daily_risk_anchor") or {}
        if int(anchor.get("day_start_ts", 0) or 0) != day_start_ts:
            anchor = {
                "day_start_ts": day_start_ts,
                "wallet_balance": float(wallet_balance),
                "equity": float(equity),
                "updated_at": current_ts,
            }
            self.state.set_value("daily_risk_anchor", anchor)
        records = [result.payload for result in self.state.load_trade_results(limit=1000)]
        today = [
            row
            for row in records
            if int(row.get("closed_at", 0) or row.get("created_at", 0) or 0) >= day_start_ts
        ]
        daily_realized_pnl = sum(float(row.get("realized_pnl", 0.0) or 0.0) for row in today)
        cap_candidates = []
        if self.config.daily_loss_cap_money > 0:
            cap_candidates.append(float(self.config.daily_loss_cap_money))
        anchor_equity = max(
            float(anchor.get("equity", 0.0) or 0.0),
            float(anchor.get("wallet_balance", 0.0) or 0.0),
            float(equity or 0.0),
            float(wallet_balance or 0.0),
        )
        if self.config.daily_loss_cap_pct > 0 and anchor_equity > 0:
            cap_candidates.append(anchor_equity * (self.config.daily_loss_cap_pct / 100.0))
        effective_loss_cap = min(cap_candidates) if cap_candidates else 0.0
        ordered_today = sorted(
            today,
            key=lambda row: int(row.get("closed_at", 0) or row.get("created_at", 0) or 0),
            reverse=True,
        )
        consecutive_losses = 0
        for row in ordered_today:
            if float(row.get("realized_pnl", 0.0) or 0.0) < 0 or float(row.get("realized_r", 0.0) or 0.0) < 0:
                consecutive_losses += 1
                continue
            break
        bad_slippage_count = sum(
            1
            for row in today
            if float(row.get("fill_slippage_r", 0.0) or 0.0) >= float(self.config.daily_bad_slippage_r)
        )
        reasons: list[str] = []
        if effective_loss_cap > 0 and daily_realized_pnl <= -effective_loss_cap:
            reasons.append("daily_loss_cap")
        if self.config.daily_max_consecutive_losses > 0 and consecutive_losses >= self.config.daily_max_consecutive_losses:
            reasons.append("consecutive_losses")
        if self.config.daily_bad_slippage_count > 0 and bad_slippage_count >= self.config.daily_bad_slippage_count:
            reasons.append("bad_slippage_mode")
        behavioral_reasons = [reason for reason in reasons if reason in {"consecutive_losses", "bad_slippage_mode"}]
        cooldown_until = 0
        cooldown = self.state.get_value("behavioral_stop_cooldown") or {}
        if isinstance(cooldown, dict):
            cooldown_until = int(cooldown.get("until_ts", 0) or 0)
        if behavioral_reasons and self.config.daily_behavioral_cooldown_min > 0:
            cooldown_until = max(cooldown_until, current_ts + self.config.daily_behavioral_cooldown_min * 60)
            self.state.set_value(
                "behavioral_stop_cooldown",
                {
                    "reason": ",".join(behavioral_reasons),
                    "until_ts": cooldown_until,
                    "updated_at": current_ts,
                },
            )
        elif cooldown_until > current_ts and "behavioral_cooldown" not in reasons:
            reasons.append("behavioral_cooldown")
        elif cooldown_until and cooldown_until <= current_ts:
            self.state.delete_value("behavioral_stop_cooldown")
        payload = {
            "active": bool(reasons),
            "reason": ",".join(reasons),
            "day_start_ts": day_start_ts,
            "daily_realized_pnl": daily_realized_pnl,
            "daily_loss_cap_money": effective_loss_cap,
            "consecutive_losses": consecutive_losses,
            "bad_slippage_count": bad_slippage_count,
            "behavioral_cooldown_until_ts": cooldown_until if cooldown_until > current_ts else 0,
            "updated_at": current_ts,
        }
        self.state.set_value("daily_risk_state", payload)
        return payload

    def _execution_quality_ok(
        self,
        plan: TradePlan,
        spec: SymbolSpec,
        *,
        market_order: bool,
        qty: float,
        best_bid: float,
        best_ask: float,
        bid_size: float,
        ask_size: float,
        turnover24h: float,
        volume24h: float,
    ) -> bool:
        if qty <= 0:
            return False
        spread = 0.0
        if best_bid > 0 and best_ask > 0 and best_ask >= best_bid:
            spread = best_ask - best_bid
        plan.spread_abs = spread
        planned_risk = abs(plan.entry_est - plan.sl)
        plan.spread_ticks = spread / spec.tick_size if spread > 0 and spec.tick_size > 0 else 0.0
        plan.spread_r = spread / planned_risk if spread > 0 and planned_risk > 0 else 0.0
        if spread > 0:
            max_spread_ticks = self._plan_threshold(plan, "max_spread_ticks", self.config.max_spread_ticks)
            if max_spread_ticks > 0 and spec.tick_size > 0 and (spread / spec.tick_size) > max_spread_ticks:
                return False
            if market_order and planned_risk > 0 and self.config.max_spread_risk_frac > 0 and (spread / planned_risk) > self.config.max_spread_risk_frac:
                return False
        slippage_ticks = float(self.config.execution_active_slippage_ticks)
        if plan.expansion_score > self.config.expansion_ratio_max or plan.news_risk >= 1.0:
            slippage_ticks = float(self.config.execution_shock_slippage_ticks)
        elif plan.po3.session_name == "OFF_HOURS":
            slippage_ticks = float(self.config.execution_offhours_slippage_ticks)
        if plan.runner:
            slippage_ticks += float(self.config.execution_runner_extra_slippage_ticks)
        slippage = max(0.0, slippage_ticks) * spec.tick_size
        fee_bps = self.config.fee_reserve_bps_for_product(plan.product_mode or self.config.product_mode)
        commission = max(0.0, plan.entry_est) * fee_bps / 10000.0 * 2.0
        execution_cost_price = spread + slippage + commission
        plan.estimated_execution_cost_price = execution_cost_price
        plan.slippage_penalty_r = slippage / planned_risk if planned_risk > 0 else 0.0
        plan.commission_cost_r = commission / planned_risk if planned_risk > 0 else 0.0
        plan.execution_cost_r = execution_cost_price / planned_risk if planned_risk > 0 else 0.0
        plan.live_execution_cost_r = plan.execution_cost_r
        plan.live_effective_rr = plan.live_rr2 - plan.execution_cost_r if plan.live_rr2 > 0 else 0.0
        if planned_risk > 0 and self.config.execution_max_cost_r > 0 and plan.execution_cost_r > self.config.execution_max_cost_r:
            return False
        if planned_risk > 0 and self.config.execution_max_cost_rr_frac > 0:
            rr2 = self._plan_rr2(plan)
            if rr2 > 0 and plan.execution_cost_r > rr2 * self.config.execution_max_cost_rr_frac:
                return False
        if self.config.execution_min_turnover24h > 0 and turnover24h > 0 and turnover24h < self.config.execution_min_turnover24h:
            return False
        if self.config.execution_min_volume24h > 0 and volume24h > 0 and volume24h < self.config.execution_min_volume24h:
            return False
        top_book_qty = ask_size if plan.is_buy else bid_size
        top_book_notional = max(0.0, top_book_qty) * max(plan.entry_est, best_ask, best_bid, 0.0)
        plan.top_book_notional = top_book_notional
        plan.book_to_order_ratio = top_book_qty / max(qty, 1e-12) if top_book_qty > 0 else 0.0
        if self.config.execution_min_top_book_notional > 0:
            if top_book_notional <= 0 or top_book_notional < self.config.execution_min_top_book_notional:
                return False
        if self.config.execution_min_book_to_order_ratio > 0:
            if top_book_qty <= 0:
                return False
            if plan.book_to_order_ratio < self.config.execution_min_book_to_order_ratio:
                return False
        return True

    def _level_for_liquidity_kind(self, plan: TradePlan, kind: str) -> float:
        mapping = {
            "session_high": plan.po3.session_high,
            "session_low": plan.po3.session_low,
            "asia_session_high": plan.po3.asia_high,
            "asia_session_low": plan.po3.asia_low,
            "london_session_high": plan.po3.london_high,
            "london_session_low": plan.po3.london_low,
            "newyork_session_high": plan.po3.newyork_high,
            "newyork_session_low": plan.po3.newyork_low,
            "prev_day_high": plan.po3.prev_day_high,
            "prev_day_low": plan.po3.prev_day_low,
            "prev_week_high": plan.po3.prev_week_high,
            "prev_week_low": plan.po3.prev_week_low,
            "equal_high_cluster": plan.po3.liquidity_target if plan.po3.liquidity_kind == "equal_high_cluster" else 0.0,
            "equal_low_cluster": plan.po3.liquidity_target if plan.po3.liquidity_kind == "equal_low_cluster" else 0.0,
        }
        return float(mapping.get(kind, 0.0) or 0.0)

    def _session_target_ladder_candidates(self, plan: TradePlan) -> list[tuple[str, float]]:
        candidates: list[tuple[str, float]] = []
        for kind in plan.po3.session_target_ladder:
            level = self._level_for_liquidity_kind(plan, kind)
            if level <= 0:
                continue
            if plan.is_buy and level <= plan.entry_est:
                continue
            if (not plan.is_buy) and level >= plan.entry_est:
                continue
            candidates.append((kind, level))
        if plan.po3.liquidity_target > 0:
            candidates.append((plan.po3.liquidity_kind or "liquidity_target", plan.po3.liquidity_target))
        seen: set[tuple[str, float]] = set()
        unique: list[tuple[str, float]] = []
        for item in candidates:
            key = (item[0], round(item[1], 8))
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        return unique

    def _stop_buffer_px(self, plan: TradePlan, spec: SymbolSpec) -> float:
        fixed = max(0, int(self.config.sl_buffer_ticks)) * spec.tick_size
        atr_buffer = max(plan.entry_atr_abs, plan.htf_atr_abs) * max(0.0, float(self.config.stop_buffer_atr_frac))
        spread_buffer = max(0.0, plan.spread_abs) * max(0.0, float(self.config.stop_buffer_spread_mult))
        return max(fixed, atr_buffer, spread_buffer, spec.tick_size)

    def _stop_min_distance_px(self, plan: TradePlan, spec: SymbolSpec) -> float:
        fixed = max(0, int(self.config.stop_min_fixed_ticks)) * spec.tick_size
        htf_atr = max(0.0, plan.htf_atr_abs) * max(0.0, float(self.config.stop_min_htf_atr_frac))
        entry_atr_frac = self._plan_threshold(plan, "stop_min_entry_atr_frac", self.config.stop_min_entry_atr_frac)
        entry_atr = max(0.0, plan.entry_atr_abs) * max(0.0, float(entry_atr_frac))
        broker = max(0, int(self.config.stop_broker_buffer_ticks)) * spec.tick_size
        spread = max(0.0, plan.spread_abs) * max(0.0, float(self.config.stop_min_spread_mult))
        return max(fixed, htf_atr, entry_atr, broker, spread, spec.tick_size)

    def _apply_live_stop(self, plan: TradePlan, spec: SymbolSpec) -> bool:
        mode = str(plan.stop_model or self.config.stop_model or "structural_sweep").strip().lower()
        if mode not in {"fvg_edge", "structural_sweep", "structural_swing"}:
            mode = "structural_sweep"
        buffer_px = self._stop_buffer_px(plan, spec)
        min_distance = max(plan.stop_min_distance, self._stop_min_distance_px(plan, spec))
        plan.stop_model = mode
        plan.stop_buffer = buffer_px
        plan.stop_min_distance = min_distance
        plan.stop_noise_band = max(
            max(0.0, plan.stop_noise_band),
            max(0.0, plan.spread_abs) * max(1.0, float(self.config.stop_min_spread_mult)),
            max(0.0, plan.entry_atr_abs) * max(0.0, float(self.config.stop_noise_entry_atr_frac)),
            spec.tick_size,
        )
        if plan.is_buy:
            anchors = [("fvg_edge", plan.fvg.lower)] if mode == "fvg_edge" else []
            if plan.entry_model == "breaker_retest" and plan.fvg.breaker_valid and plan.fvg.breaker_low > 0:
                anchors.append(("breaker_invalidation", plan.fvg.breaker_low))
            sweep_anchor = plan.source_manip_low if plan.source_manip_low > 0 else plan.po3.manip_low
            if mode in {"structural_sweep", "structural_swing"} and sweep_anchor > 0:
                anchors.append(("sweep_extreme", sweep_anchor))
            if mode == "structural_swing" and plan.po3.swing_low > 0:
                anchors.append(("swing_extreme", plan.po3.swing_low))
            valid_anchors = [(source, value) for source, value in anchors if value > 0]
            if not valid_anchors and not plan.po3.has_sweep and (plan.source_t_sweep or 0) <= 0 and plan.fvg.lower > 0:
                mode = "fvg_edge"
                plan.stop_model = mode
                valid_anchors = [("fvg_edge", plan.fvg.lower)]
            if not valid_anchors:
                return False
            breaker_anchor = next((item for item in valid_anchors if item[0] == "breaker_invalidation"), None)
            structural_source, anchor = breaker_anchor or min(valid_anchors, key=lambda item: item[1])
            raw_stop = anchor - buffer_px
            original_distance = plan.entry_est - raw_stop
            if plan.entry_est - raw_stop < min_distance:
                raw_stop = plan.entry_est - min_distance
            plan.sl = round_price(raw_stop, spec.tick_size)
            stop_dist = plan.entry_est - plan.sl
        else:
            anchors = [("fvg_edge", plan.fvg.upper)] if mode == "fvg_edge" else []
            if plan.entry_model == "breaker_retest" and plan.fvg.breaker_valid and plan.fvg.breaker_high > 0:
                anchors.append(("breaker_invalidation", plan.fvg.breaker_high))
            sweep_anchor = plan.source_manip_high if plan.source_manip_high > 0 else plan.po3.manip_high
            if mode in {"structural_sweep", "structural_swing"} and sweep_anchor > 0:
                anchors.append(("sweep_extreme", sweep_anchor))
            if mode == "structural_swing" and plan.po3.swing_high > 0:
                anchors.append(("swing_extreme", plan.po3.swing_high))
            valid_anchors = [(source, value) for source, value in anchors if value > 0]
            if not valid_anchors and not plan.po3.has_sweep and (plan.source_t_sweep or 0) <= 0 and plan.fvg.upper > 0:
                mode = "fvg_edge"
                plan.stop_model = mode
                valid_anchors = [("fvg_edge", plan.fvg.upper)]
            if not valid_anchors:
                return False
            breaker_anchor = next((item for item in valid_anchors if item[0] == "breaker_invalidation"), None)
            structural_source, anchor = breaker_anchor or max(valid_anchors, key=lambda item: item[1])
            raw_stop = anchor + buffer_px
            original_distance = raw_stop - plan.entry_est
            if raw_stop - plan.entry_est < min_distance:
                raw_stop = plan.entry_est + min_distance
            plan.sl = round_price(raw_stop, spec.tick_size)
            stop_dist = plan.sl - plan.entry_est
        if plan.sl <= 0 or stop_dist <= 0 or stop_dist > plan.entry_est * self.config.stop_max_frac_of_price:
            if stop_dist > plan.entry_est * self.config.stop_max_frac_of_price:
                plan.deterministic_block_reason = "structural_stop_too_wide_for_min_size"
                if "structural_stop_too_wide_for_min_size" not in plan.deterministic_block_codes:
                    plan.deterministic_block_codes.append("structural_stop_too_wide_for_min_size")
            return False
        adjustment = max(0.0, stop_dist - max(original_distance, 0.0))
        plan.stop_source = structural_source if structural_source in {"fvg_edge", "sweep_extreme", "swing_extreme", "breaker_invalidation"} else ("fvg_edge" if mode == "fvg_edge" else ("swing_extreme" if mode == "structural_swing" else "sweep_extreme"))
        plan.structural_invalidation_price = float(anchor)
        plan.structural_invalidation_source = plan.stop_source
        if not plan.stop_reason:
            plan.stop_reason = "structural" if mode != "fvg_edge" else "fvg_edge_legacy"
        if adjustment > 0:
            plan.stop_adjustment_amount = adjustment
            plan.stop_adjustment_reason = "volatility_floor" if min_distance > plan.stop_noise_band else "spread_floor"
        if plan.stop_quality_score <= 0:
            plan.stop_quality_score = 7.0 if mode != "fvg_edge" else 6.3
        if not plan.stop_quality_category:
            if adjustment > 0 and plan.stop_source == "fvg_edge":
                plan.stop_quality_category = "microstructure_too_tight"
            elif adjustment > 0 and plan.spread_abs > 0 and min_distance <= plan.stop_noise_band + spec.tick_size:
                plan.stop_quality_category = "spread_noise_risk"
            else:
                plan.stop_quality_category = "structural_clean" if mode != "fvg_edge" else "microstructure_too_tight"
        return True

    def _rebuild_plan_prices(self, plan: TradePlan, spec: SymbolSpec, entry_price: float) -> bool:
        original_entry = plan.entry_est
        original_sl = plan.sl
        original_tp1 = plan.tp1
        original_tp2 = plan.tp2
        plan.entry_est = round_price(entry_price, spec.tick_size)
        if plan.entry_est <= 0:
            return False
        if not self._apply_live_stop(plan, spec):
            return False
        if original_sl > 0:
            if plan.is_buy and original_sl < plan.sl:
                plan.sl = round_price(original_sl, spec.tick_size)
            elif (not plan.is_buy) and original_sl > plan.sl:
                plan.sl = round_price(original_sl, spec.tick_size)
        stop_dist = abs(plan.entry_est - plan.sl)
        if stop_dist <= 0 or stop_dist > plan.entry_est * self.config.stop_max_frac_of_price:
            if stop_dist > plan.entry_est * self.config.stop_max_frac_of_price:
                plan.deterministic_block_reason = "structural_stop_too_wide_for_min_size"
                if "structural_stop_too_wide_for_min_size" not in plan.deterministic_block_codes:
                    plan.deterministic_block_codes.append("structural_stop_too_wide_for_min_size")
            return False
        original_tp2_reward = abs(original_tp2 - original_entry) if original_entry > 0 and original_tp2 > 0 else 0.0
        if original_tp2 > 0:
            tp2_reward = original_tp2 - plan.entry_est if plan.is_buy else plan.entry_est - original_tp2
            if tp2_reward > 0:
                plan.tp2 = round_price(original_tp2, spec.tick_size)
            else:
                reward = max(original_tp2_reward, stop_dist * self._effective_rr2_floor(plan))
                plan.tp2 = round_price(plan.entry_est + reward, spec.tick_size) if plan.is_buy else round_price(plan.entry_est - reward, spec.tick_size)
                plan.target_capped = True
        else:
            reward = stop_dist * max(1.4, self._effective_rr2_floor(plan))
            plan.tp2 = round_price(plan.entry_est + reward, spec.tick_size) if plan.is_buy else round_price(plan.entry_est - reward, spec.tick_size)
            plan.tp_model = plan.tp_model or "synthetic_fallback"
            plan.target_source = plan.target_source or "synthetic_fallback"
        tp2_reward = abs(plan.tp2 - plan.entry_est)
        plan.live_entry = plan.entry_est
        plan.live_stop_distance = stop_dist
        plan.live_tp2_distance = tp2_reward
        plan.live_rr2 = tp2_reward / stop_dist if stop_dist > 0 else 0.0
        plan.live_effective_rr = plan.live_rr2 - max(0.0, plan.execution_cost_r)
        plan.live_execution_cost_r = plan.execution_cost_r
        if plan.pending_relaxed:
            plan.rr_after_relaxation = plan.live_rr2
        tp1_reward = abs(original_tp1 - original_entry) if original_entry > 0 and original_tp1 > 0 else stop_dist
        noise_floor = max(plan.stop_noise_band, plan.spread_abs, spec.tick_size) * max(1.0, float(self.config.tp1_min_noise_mult))
        tp1_reward = max(tp1_reward, noise_floor)
        tp1_reward = min(tp1_reward, tp2_reward * max(0.10, min(0.70, float(self.config.tp1_max_tp2_reward_frac))))
        if tp1_reward <= 0:
            return False
        plan.tp1 = round_price(plan.entry_est + tp1_reward, spec.tick_size) if plan.is_buy else round_price(plan.entry_est - tp1_reward, spec.tick_size)
        return True

    def _relaxed_pending_entry_price(self, plan: TradePlan, spec: SymbolSpec) -> tuple[float, bool]:
        relax_after = max(0, int(plan.pending_relax_bars or self.config.pending_entry_relax_after_bars))
        if relax_after <= 0 or plan.bars_waited < relax_after:
            return plan.entry_est, False
        risk = abs(plan.entry_est - plan.sl)
        if risk <= 0:
            return plan.entry_est, False
        step = risk * max(0.0, float(self.config.pending_entry_relax_r))
        if step <= 0:
            return plan.entry_est, False
        if plan.is_buy:
            edge = plan.fvg.upper if plan.fvg.upper > 0 else (plan.entry_zone_high or plan.entry_est)
            zone_cap = plan.entry_zone_high if plan.entry_zone_high > 0 else edge
            cap = min(edge, zone_cap) if edge > 0 and zone_cap > 0 else max(edge, zone_cap)
            if cap <= plan.entry_est:
                return plan.entry_est, False
            relaxed = min(plan.entry_est + step, cap)
        else:
            edge = plan.fvg.lower if plan.fvg.lower > 0 else (plan.entry_zone_low or plan.entry_est)
            zone_cap = plan.entry_zone_low if plan.entry_zone_low > 0 else edge
            cap = max(edge, zone_cap) if edge > 0 and zone_cap > 0 else max(edge, zone_cap)
            if cap >= plan.entry_est:
                return plan.entry_est, False
            relaxed = max(plan.entry_est - step, cap)
        relaxed = round_price(relaxed, spec.tick_size)
        changed = abs(relaxed - plan.entry_est) >= spec.tick_size * 0.5
        if changed:
            plan.original_entry = plan.original_entry or plan.entry_est
            plan.relaxed_entry = relaxed
            plan.relaxation_reason = "pending_entry_waited_bars"
            plan.relaxation_bars_waited = plan.bars_waited
            plan.entry_model = "relaxed_fvg_entry"
        return relaxed, changed

    def _tp1_qty(self, fill_qty: float, spec: SymbolSpec) -> float:
        tp1_qty = fill_qty
        if 0 < self.config.tp1_partial_pct < 0.99:
            tp1_qty = floor_notional_qty(fill_qty * self.config.tp1_partial_pct, spec.qty_step or spec.base_precision or spec.min_order_qty, spec.min_order_qty, fill_qty)
            if tp1_qty <= 0 or tp1_qty >= fill_qty:
                tp1_qty = fill_qty
        return tp1_qty

    def _tp1_exit_qty(self, envelope: TradeEnvelope, spec: SymbolSpec, exit_qty: float) -> float:
        plan = envelope.plan
        tp1_qty = min(exit_qty, self._tp1_qty(exit_qty, spec))
        if tp1_qty <= 0:
            return exit_qty
        tp1_price = round_price(plan.tp1 if plan.tp1 > 0 else plan.tp2, spec.tick_size)
        if self._order_value_below_min(tp1_qty, tp1_price, spec):
            LOGGER.warning(
                "%s TP1 partial %.8f %s is below min order value at %.8f; using full-size TP1 instead",
                envelope.trade_key,
                tp1_qty,
                spec.base_coin,
                tp1_price,
            )
            return exit_qty
        remaining_after_tp1 = self._normalized_exit_qty(exit_qty - tp1_qty, spec)
        if remaining_after_tp1 > 0 and self._dust_remainder_reason(envelope, spec, qty=remaining_after_tp1):
            LOGGER.warning(
                "%s TP1 partial would leave %.8f %s below exchange exit minimum; using full-size TP1 instead",
                envelope.trade_key,
                remaining_after_tp1,
                spec.base_coin,
            )
            return exit_qty
        return tp1_qty

    def _normalized_exit_qty(self, qty: float, spec: SymbolSpec) -> float:
        normalized = floor_notional_qty(
            qty,
            spec.qty_step or spec.base_precision or spec.min_order_qty,
            spec.min_order_qty,
            qty,
        )
        if normalized > 0:
            return normalized
        if qty >= spec.min_order_qty:
            return qty
        return 0.0

    def _min_order_value(self, spec: SymbolSpec) -> float:
        if spec.min_order_amt <= 0:
            return 0.0
        buffer_bps = max(0.0, float(self.config.min_order_value_buffer_bps or 0.0))
        return float(spec.min_order_amt) * (1.0 + buffer_bps / 10000.0)

    def _order_value(self, qty: float, price: float) -> float:
        return max(0.0, float(qty or 0.0)) * max(0.0, float(price or 0.0))

    def _order_value_below_min(self, qty: float, price: float, spec: SymbolSpec) -> bool:
        min_value = self._min_order_value(spec)
        if min_value <= 0:
            return False
        if qty <= 0 or price <= 0:
            return True
        return self._order_value(qty, price) < min_value

    def _plan_min_order_reference_price(self, plan: TradePlan) -> float:
        prices = [float(plan.entry_est or 0.0), float(plan.sl or 0.0), float(plan.tp1 or 0.0), float(plan.tp2 or 0.0)]
        positive = [price for price in prices if price > 0]
        return min(positive) if positive else 0.0

    @staticmethod
    def _bybit_error_code(exc: Exception) -> str:
        status_code = str(getattr(exc, "status_code", "") or "")
        if status_code:
            return status_code
        match = re.search(r"ErrCode:\s*(\d+)", str(exc))
        return match.group(1) if match else ""

    def _is_missing_order_error(self, exc: Exception) -> bool:
        message = str(exc)
        return self._bybit_error_code(exc) == "170213" or "Order does not exist" in message

    def _is_insufficient_balance_error(self, exc: Exception) -> bool:
        message = str(exc)
        return self._bybit_error_code(exc) == "170131" or "Insufficient balance" in message

    def _is_duplicate_order_link_error(self, exc: Exception) -> bool:
        message = str(exc)
        return self._bybit_error_code(exc) == "170141" or "Duplicate clientOrderId" in message

    def _is_order_value_lower_limit_error(self, exc: Exception) -> bool:
        message = str(exc)
        return self._bybit_error_code(exc) == "170140" or "Order value exceeded lower limit" in message

    def _is_leverage_execution_error(self, exc: Exception) -> bool:
        if self._is_insufficient_balance_error(exc) or self._is_duplicate_order_link_error(exc) or self._is_order_value_lower_limit_error(exc):
            return False
        code = self._bybit_error_code(exc)
        message = str(exc).lower()
        if code in {"110013", "110086", "110087", "110089", "110090", "110092"}:
            return True
        leverage_terms = (
            "leverage",
            "risk limit",
            "risk-limit",
            "risklimit",
            "adjust leverage",
            "maximum allowable",
            "exceeds maximum",
        )
        return any(term in message for term in leverage_terms)

    def _is_idempotent_leverage_set_error(self, exc: Exception) -> bool:
        checker = getattr(self.exchange, "_is_idempotent_derivatives_config_error", None)
        if callable(checker):
            try:
                return bool(checker(exc))
            except Exception:
                pass
        code = self._bybit_error_code(exc)
        message = str(exc).lower()
        return code == "110043" or "not modified" in message or "not been modified" in message

    def _is_zero_position_reduce_only_error(self, exc: Exception) -> bool:
        message = str(exc).lower()
        return self._bybit_error_code(exc) == "110017" or "current position is zero" in message

    def _close_missing_derivatives_position(self, envelope: TradeEnvelope, reason: str) -> None:
        current = self.state.load_trade_envelope(envelope.trade_key)
        if current is not None and current.status == "closed":
            envelope.status = "closed"
            envelope.remaining_qty = 0.0
            envelope.notes = current.notes or reason
            envelope.plan.exit_path = current.plan.exit_path
            envelope.plan.closed_at = current.plan.closed_at
            return
        LOGGER.warning(
            "%s %s: exchange reports no matching derivative position; closing the local envelope",
            envelope.trade_key,
            reason,
        )
        envelope.notes = reason
        self.close_trade(envelope, "exchange_position_closed", cancel_existing=False)

    def _order_link_matches_symbol(self, symbol: str, order_link_id: str) -> bool:
        symbol_clean = re.sub(r"[^A-Z0-9]", "", (symbol or "").upper())
        link_clean = re.sub(r"[^A-Z0-9]", "", (order_link_id or "").upper())
        if not (symbol_clean and symbol_clean in link_clean):
            return False
        if not self.config.isolate_by_magic_number:
            return True
        magic_clean = re.sub(r"[^A-Z0-9]", "", (self.config.bot_magic_number or "").upper())
        if not magic_clean:
            return True
        if magic_clean in link_clean:
            return True
        return bool(self.config.allow_legacy_magicless_orders)

    def _exchange_orders(self, method_name: str, symbol: str) -> list[dict[str, Any]]:
        getter = getattr(self.exchange, method_name, None)
        if not callable(getter):
            return []
        try:
            orders = getter(symbol=symbol)
        except TypeError:
            orders = getter()
        except Exception as exc:
            LOGGER.warning("Failed to refresh %s for %s while checking entry order state: %s", method_name, symbol, exc)
            return []
        return list(orders or [])

    def _active_bot_entry_order_for_symbol(self, symbol: str, side: str = "Buy") -> dict[str, Any] | None:
        for order in self._exchange_orders("get_open_orders", symbol):
            order_link_id = str(order.get("orderLinkId", "") or "")
            if not order_link_id or not self._order_link_matches_symbol(symbol, order_link_id):
                continue
            if str(order.get("side", "") or "").lower() != str(side or "").lower():
                continue
            if str(order.get("orderStatus", "") or "") in TERMINAL_ORDER_STATUSES:
                continue
            return order
        return None

    def _open_order_by_link(self, symbol: str, order_link_id: str) -> dict[str, Any] | None:
        if not order_link_id:
            return None
        for order in self._exchange_orders("get_open_orders", symbol):
            if order.get("orderLinkId") == order_link_id:
                return order
        return None

    def _sellable_base_qty(self, spec: SymbolSpec, requested_qty: float) -> float:
        try:
            balances = self.exchange.get_wallet_balances()
        except Exception as exc:
            LOGGER.warning("Failed to refresh wallet balances while sizing %s market exit: %s", spec.symbol, exc)
            return 0.0

        coin = balances.get(spec.base_coin, {})
        sellable_qty = max(
            float(coin.get("available_balance", 0.0) or 0.0),
            float(coin.get("available_quote", 0.0) or 0.0),
        )
        if sellable_qty <= 0:
            sellable_qty = float(coin.get("wallet_balance", 0.0) or 0.0)
        if sellable_qty <= 0:
            return 0.0
        capped_qty = min(max(0.0, requested_qty), sellable_qty) if requested_qty > 0 else sellable_qty
        return self._normalized_exit_qty(capped_qty, spec)

    def _full_quote_fallback_fraction(self) -> float:
        return min(max(float(self.config.full_available_quote_fallback_pct or 0.0), 0.0), 1.0)

    def _quote_budget_qty(self, plan: TradePlan, spec: SymbolSpec, *, quote_budget: float, market_order: bool) -> tuple[float, float]:
        risk_dist = abs(plan.entry_est - plan.sl)
        if quote_budget <= 0 or risk_dist <= 0:
            return 0.0, 0.0
        max_qty_cap = spec.max_market_order_qty if market_order else spec.max_limit_order_qty
        fee_buffer = 1.0 + (self.config.fee_reserve_bps_for_product(plan.product_mode or self.config.product_mode) / 10000.0)
        raw_qty = quote_budget / max(plan.entry_est * fee_buffer, 1e-12)
        qty = floor_notional_qty(raw_qty, spec.qty_step or spec.base_precision or spec.min_order_qty, spec.min_order_qty, max_qty_cap or raw_qty)
        if qty <= 0:
            return 0.0, 0.0
        min_reference_price = self._plan_min_order_reference_price(plan)
        notional = qty * min_reference_price
        if self._min_order_value(spec) > 0 and (min_reference_price <= 0 or notional < self._min_order_value(spec)):
            return 0.0, 0.0
        return qty, qty * risk_dist

    def _refreshed_available_quote(self) -> float:
        try:
            snapshot = self.exchange.get_wallet_snapshot()
        except Exception as exc:
            LOGGER.warning("Failed to refresh wallet snapshot while retrying entry sizing: %s", exc)
            return 0.0
        return max(0.0, float(snapshot.get("available_quote", 0.0) or 0.0))

    def _submit_guarded_market_flatten(
        self,
        envelope: TradeEnvelope,
        spec: SymbolSpec,
        requested_qty: float,
        *,
        link_role: str,
        reason: str,
    ) -> tuple[str, float, dict[str, Any]] | None:
        target_qty = self._normalized_exit_qty(requested_qty, spec)
        if target_qty <= 0:
            return None

        if self._is_derivatives():
            self._apply_product_fields(envelope.plan)
            target_qty = self._repair_reduce_only_qty(envelope, spec, target_qty, role=link_role)
            if target_qty <= 0:
                return None
            order_link_id = self._next_order_link_id(envelope.trade_key, link_role)
            try:
                response = self.exchange.create_market_flatten(
                    symbol=envelope.symbol,
                    qty=target_qty,
                    order_link_id=order_link_id,
                    side=self._exit_side(envelope.plan),
                    position_idx=envelope.plan.position_idx,
                )
            except Exception as exc:
                if self._is_zero_position_reduce_only_error(exc):
                    envelope.remaining_qty = 0.0
                    self._close_missing_derivatives_position(envelope, f"zero_position_flatten:{reason}")
                    return None
                raise
            return order_link_id, target_qty, response

        tolerance = max(spec.qty_step or 0.0, spec.min_order_qty or 0.0, 1e-12) * 0.5
        attempt_qty = self._sellable_base_qty(spec, target_qty)
        if attempt_qty <= 0:
            LOGGER.warning(
                "%s %s skipped: no sellable %s balance for requested %.8f (%s)",
                envelope.trade_key,
                link_role,
                spec.base_coin,
                target_qty,
                reason,
            )
            return None
        if attempt_qty + tolerance < target_qty:
            LOGGER.warning(
                "%s %s clamped from %.8f to %.8f based on sellable %s balance (%s)",
                envelope.trade_key,
                link_role,
                target_qty,
                attempt_qty,
                spec.base_coin,
                reason,
            )
        lower_limit_reason = self._dust_remainder_reason(envelope, spec, qty=attempt_qty)
        if lower_limit_reason:
            if attempt_qty + tolerance >= envelope.remaining_qty:
                self._close_dust_remainder(envelope, spec, reason=lower_limit_reason)
            else:
                LOGGER.warning(
                    "%s %s skipped because %.8f %s is below Bybit minimum order value (%s)",
                    envelope.trade_key,
                    link_role,
                    attempt_qty,
                    spec.base_coin,
                    lower_limit_reason,
                )
            return None

        order_link_id = self._next_order_link_id(envelope.trade_key, link_role)
        try:
            response = self.exchange.create_market_flatten(symbol=envelope.symbol, qty=attempt_qty, order_link_id=order_link_id)
            return order_link_id, attempt_qty, response
        except Exception as exc:
            if self._is_order_value_lower_limit_error(exc):
                lower_limit_reason = f"notional_below_minimum_exchange:{attempt_qty:.8f}:{self._min_order_value(spec):.8f}"
                if attempt_qty + tolerance >= envelope.remaining_qty:
                    self._close_dust_remainder(envelope, spec, reason=lower_limit_reason)
                else:
                    LOGGER.warning(
                        "%s %s skipped after Bybit rejected %.8f %s below minimum order value (%s)",
                        envelope.trade_key,
                        link_role,
                        attempt_qty,
                        spec.base_coin,
                        exc,
                    )
                return None
            if not self._is_insufficient_balance_error(exc):
                raise

            refreshed_qty = self._sellable_base_qty(spec, target_qty)
            if refreshed_qty <= 0:
                LOGGER.warning(
                    "%s %s skipped after exchange rejected %.8f %s for insufficient balance (%s)",
                    envelope.trade_key,
                    link_role,
                    attempt_qty,
                    spec.base_coin,
                    reason,
                )
                return None
            if refreshed_qty >= attempt_qty - tolerance:
                LOGGER.warning(
                    "%s %s skipped after exchange rejected %.8f %s; refreshed sellable balance is still %.8f (%s)",
                    envelope.trade_key,
                    link_role,
                    attempt_qty,
                    spec.base_coin,
                    refreshed_qty,
                    reason,
                )
                return None

            LOGGER.warning(
                "%s %s retrying after insufficient balance: %.8f -> %.8f %s (%s)",
                envelope.trade_key,
                link_role,
                attempt_qty,
                refreshed_qty,
                spec.base_coin,
                reason,
            )
            retry_link_id = self._next_order_link_id(envelope.trade_key, link_role)
            try:
                response = self.exchange.create_market_flatten(symbol=envelope.symbol, qty=refreshed_qty, order_link_id=retry_link_id)
                return retry_link_id, refreshed_qty, response
            except Exception as retry_exc:
                if self._is_order_value_lower_limit_error(retry_exc):
                    lower_limit_reason = f"notional_below_minimum_exchange:{refreshed_qty:.8f}:{self._min_order_value(spec):.8f}"
                    if refreshed_qty + tolerance >= envelope.remaining_qty:
                        self._close_dust_remainder(envelope, spec, reason=lower_limit_reason)
                    else:
                        LOGGER.warning(
                            "%s %s skipped after retry hit Bybit minimum order value at %.8f %s (%s)",
                            envelope.trade_key,
                            link_role,
                            refreshed_qty,
                            spec.base_coin,
                            retry_exc,
                        )
                    return None
                if self._is_insufficient_balance_error(retry_exc):
                    LOGGER.warning(
                        "%s %s skipped after retry also hit insufficient balance at %.8f %s (%s)",
                        envelope.trade_key,
                        link_role,
                        refreshed_qty,
                        spec.base_coin,
                        reason,
                    )
                    return None
                raise

    def _live_position_size_for_plan(self, plan: TradePlan) -> float:
        live_position = self._matching_live_position(plan)
        if live_position is None:
            return 0.0
        return self._position_row_size(live_position)

    def _repair_reduce_only_qty(self, envelope: TradeEnvelope, spec: SymbolSpec, requested_qty: float, *, role: str) -> float:
        target_qty = self._normalized_exit_qty(requested_qty, spec)
        if not self._is_derivatives():
            return target_qty
        plan = envelope.plan
        original_qty = target_qty
        plan.reduce_only_original_qty = float(original_qty)
        plan.reduce_only_final_qty = float(target_qty)
        live_position, lookup_ok = self._matching_live_position_with_lookup(plan)
        if live_position is None:
            if lookup_ok:
                self._mark_block(plan, "reduce_only_position_missing")
                plan.reduce_only_final_qty = 0.0
                envelope.remaining_qty = 0.0
                self._close_missing_derivatives_position(envelope, f"reduce_only_position_missing:{role}")
                return 0.0
            live_size = max(0.0, float(envelope.remaining_qty or 0.0))
        else:
            live_size = self._position_row_size(live_position)
        tolerance = max(spec.qty_step or 0.0, spec.min_order_qty or 0.0, 1e-12) * 0.5
        if live_size <= 0:
            self._mark_block(plan, "reduce_only_qty_below_min_after_clamp")
            plan.reduce_only_final_qty = 0.0
            self.state.upsert_trade_envelope(envelope)
            return 0.0
        normalized_live = self._normalized_exit_qty(live_size, spec)
        if target_qty > normalized_live + tolerance:
            self._mark_block(plan, "reduce_only_qty_exceeds_position")
            self._mark_block(plan, "reduce_only_qty_clamped_to_position")
            plan.reduce_only_qty_clamped = True
            target_qty = normalized_live
            LOGGER.warning(
                "%s %s reduce-only qty clamped from %.8f to live position %.8f",
                envelope.trade_key,
                role,
                original_qty,
                target_qty,
            )
        target_qty = self._normalized_exit_qty(target_qty, spec)
        min_qty = max(float(spec.min_order_qty or 0.0), float(spec.qty_step or 0.0), 0.0)
        if target_qty <= 0 or (min_qty > 0 and target_qty + tolerance < min_qty):
            self._mark_block(plan, "reduce_only_qty_below_min_after_clamp")
            plan.reduce_only_final_qty = max(0.0, target_qty)
            envelope.notes = "reduce_only_qty_below_min_after_clamp"
            self.state.upsert_trade_envelope(envelope)
            return 0.0
        min_value = max(self._min_order_value(spec), float(spec.min_notional or 0.0))
        if min_value > 0:
            reference = max((price for price in self._exit_reference_prices(envelope) if price > 0), default=0.0)
            if reference > 0 and target_qty * reference < min_value:
                self._mark_block(plan, "reduce_only_qty_below_min_after_clamp")
                plan.reduce_only_final_qty = target_qty
                envelope.notes = "reduce_only_qty_below_min_after_clamp"
                self.state.upsert_trade_envelope(envelope)
                return 0.0
        plan.reduce_only_final_qty = float(target_qty)
        self.state.upsert_trade_envelope(envelope)
        return target_qty

    def _restore_exit_graph_after_failed_market_exit(self, envelope: TradeEnvelope, spec: SymbolSpec, *, context: str) -> None:
        if envelope.remaining_qty <= 0:
            return
        try:
            self.ensure_exit_graph(envelope, spec, replace_existing=False)
        except Exception:
            LOGGER.exception("Failed to restore exit graph for %s after %s could not submit", envelope.trade_key, context)

    def _exit_reference_prices(self, envelope: TradeEnvelope) -> list[float]:
        plan = envelope.plan
        return [
            float(plan.filled_entry or 0.0),
            float(plan.entry_est or 0.0),
            float(plan.tp1 or 0.0),
            float(plan.tp2 or 0.0),
            float(plan.sl or 0.0),
        ]

    def _dust_remainder_reason(
        self,
        envelope: TradeEnvelope,
        spec: SymbolSpec,
        *,
        qty: float | None = None,
    ) -> str:
        exit_qty = qty if qty is not None else self._normalized_exit_qty(envelope.remaining_qty, spec)
        if exit_qty <= 0:
            return "qty_below_minimum"
        min_order_value = self._min_order_value(spec)
        if min_order_value <= 0:
            return ""
        max_reference_price = max((price for price in self._exit_reference_prices(envelope) if price > 0), default=0.0)
        if max_reference_price <= 0:
            return ""
        max_notional = exit_qty * max_reference_price
        if max_notional < min_order_value:
            return f"notional_below_minimum:{max_notional:.8f}<{min_order_value:.8f}"
        return ""

    def _exit_graph_value_block_reason(self, envelope: TradeEnvelope, spec: SymbolSpec, exit_qty: float) -> str:
        plan = envelope.plan
        stop_price = round_price(plan.sl, spec.tick_size)
        min_value = self._min_order_value(spec)
        if min_value <= 0:
            return ""
        if self._order_value_below_min(exit_qty, stop_price, spec):
            return f"stop_order_value_below_minimum:{self._order_value(exit_qty, stop_price):.8f}<{min_value:.8f}"
        if plan.tp1_done:
            target_price = round_price(plan.tp2 if plan.tp2 > 0 else plan.tp1, spec.tick_size)
            target_qty = exit_qty
            label = "tp2"
        else:
            target_price = round_price(plan.tp1 if plan.tp1 > 0 else plan.tp2, spec.tick_size)
            target_qty = self._tp1_exit_qty(envelope, spec, exit_qty)
            label = "tp1"
        if self._order_value_below_min(target_qty, target_price, spec):
            return f"{label}_order_value_below_minimum:{self._order_value(target_qty, target_price):.8f}<{min_value:.8f}"
        return ""

    def _close_dust_remainder(
        self,
        envelope: TradeEnvelope,
        spec: SymbolSpec,
        *,
        reason: str,
    ) -> None:
        max_reference_price = max((price for price in self._exit_reference_prices(envelope) if price > 0), default=0.0)
        approx_notional = max(0.0, envelope.remaining_qty) * max_reference_price
        min_order_value = self._min_order_value(spec)
        LOGGER.warning(
            "%s remainder %.8f %s is below the exchange exit minimum (approx_notional=%.8f, min_order_amt=%.8f); treating it as dust and closing the local envelope",
            envelope.trade_key,
            envelope.remaining_qty,
            spec.base_coin,
            approx_notional,
            min_order_value,
        )
        envelope.notes = reason
        envelope.tp1_order_link_id = ""
        envelope.tp2_order_link_id = ""
        envelope.sl_order_link_id = ""
        self.state.delete_child_orders(envelope.trade_key)
        self.close_trade(envelope, "dust_remainder", cancel_existing=False)

    def _create_envelope(
        self,
        plan: TradePlan,
        qty: float,
        response: dict[str, Any],
        status: str,
        entry_order_type: str = "",
        entry_order_link_id: str = "",
    ) -> TradeEnvelope:
        result = response.get("result", {})
        if not plan.magic_number:
            plan.magic_number = str(self.config.bot_magic_number or "")
        envelope = TradeEnvelope(
            trade_key=plan.trade_key,
            symbol=plan.symbol,
            status=status,
            intent=plan.intent,
            base_qty=qty,
            remaining_qty=qty,
            plan=plan,
            magic_number=plan.magic_number,
            entry_order_link_id=entry_order_link_id or result.get("orderLinkId", "") or short_order_link_id(plan.trade_key, "entry"),
            entry_order_id=result.get("orderId", ""),
            entry_order_type=entry_order_type,
            last_event_at=plan.created_at,
        )
        self.state.upsert_trade_envelope(envelope)
        return envelope

    def _adopt_open_entry_order(
        self,
        plan: TradePlan,
        *,
        fallback_qty: float,
        order: dict[str, Any],
        entry_order_type: str,
    ) -> TradeEnvelope | None:
        order_link_id = str(order.get("orderLinkId", "") or "")
        order_id = str(order.get("orderId", "") or "")
        if not order_link_id and not order_id:
            return None
        order_status = str(order.get("orderStatus", "") or "")
        if order_status in TERMINAL_ORDER_STATUSES:
            return None
        try:
            order_qty = float(order.get("qty", 0.0) or 0.0)
        except (TypeError, ValueError):
            order_qty = 0.0
        qty = order_qty if order_qty > 0 else fallback_qty
        if qty <= 0:
            return None

        order_ts = self._order_timestamp_seconds(order)
        if order_ts > 0:
            plan.created_at = order_ts if plan.created_at <= 0 else min(plan.created_at, order_ts)
            plan.planned_at = order_ts
        response = {"result": {"orderId": order_id, "orderLinkId": order_link_id}}
        envelope = self._create_envelope(
            plan,
            qty,
            response,
            "pending_entry",
            entry_order_type or str(order.get("orderType", "") or ""),
            entry_order_link_id=order_link_id,
        )
        envelope.entry_order_id = order_id
        envelope.last_event_at = order_ts or envelope.last_event_at or now_ts()
        synthetic_entry = self._synthetic_execution_from_order(order)
        if synthetic_entry is not None:
            self.sync_entry_fills(envelope, [synthetic_entry])
        else:
            self.state.upsert_trade_envelope(envelope)
        LOGGER.warning(
            "%s adopted existing live entry order %s instead of submitting a duplicate",
            plan.trade_key,
            order_link_id or order_id,
        )
        return envelope

    def _create_entry_order_with_duplicate_recovery(
        self,
        plan: TradePlan,
        *,
        qty: float,
        side: str,
        order_type: str,
        price: float | None,
        order_link_id: str,
        entry_tpsl: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, TradeEnvelope | None]:
        current_link_id = order_link_id
        entry_tpsl = entry_tpsl or {}
        for attempt in range(2):
            try:
                response = self.exchange.create_entry_order(
                    symbol=plan.symbol,
                    side=side,
                    qty=qty,
                    order_type=order_type,
                    price=price,
                    order_link_id=current_link_id,
                    time_in_force="GTC",
                    position_idx=plan.position_idx,
                    reduce_only=False,
                    close_on_trigger=False,
                    order_intent=plan.order_intent,
                    **entry_tpsl,
                )
                return response, current_link_id, None
            except Exception as exc:
                if not self._is_duplicate_order_link_error(exc):
                    raise
                existing_order = self._open_order_by_link(plan.symbol, current_link_id)
                if existing_order is not None:
                    adopted = self._adopt_open_entry_order(
                        plan,
                        fallback_qty=qty,
                        order=existing_order,
                        entry_order_type=order_type,
                    )
                    if adopted is not None:
                        return {}, current_link_id, adopted
                if attempt >= 1:
                    raise
                duplicate_link_id = current_link_id
                current_link_id = self._next_order_link_id(plan.trade_key, "entry")
                LOGGER.warning(
                    "%s entry orderLinkId %s was rejected as duplicate; retrying with %s",
                    plan.trade_key,
                    duplicate_link_id,
                    current_link_id,
                )
        raise RuntimeError("unreachable duplicate orderLinkId recovery path")

    def _lower_leverage_candidates(self, current_leverage: float) -> list[float]:
        if not self._is_derivatives() or not self.config.derivatives_leverage_retry_enable:
            return []
        attempts = max(0, int(self.config.derivatives_leverage_retry_max_attempts or 0))
        if attempts <= 0:
            return []
        step = max(0.0, float(self.config.derivatives_leverage_retry_step or 0.0))
        min_leverage = max(1.0, float(self.config.derivatives_leverage_retry_min or 1.0))
        current = max(1.0, float(current_leverage or self.config.derivatives_leverage or 1.0))
        if step <= 0 or current <= min_leverage:
            return []
        values: list[float] = []
        for _ in range(attempts):
            next_leverage = max(min_leverage, current - step)
            if next_leverage >= current:
                break
            values.append(round(next_leverage, 8))
            current = next_leverage
            if current <= min_leverage:
                break
        return values

    def _configured_derivatives_leverage_for_plan(self, plan: TradePlan) -> float:
        configured = float(self.config.derivatives_buy_leverage if plan.is_buy else self.config.derivatives_sell_leverage)
        return configured if configured > 0 else float(self.config.derivatives_leverage or 1.0)

    def _preselected_lower_derivatives_leverage(self, plan: TradePlan) -> float:
        if not self._is_derivatives():
            return 0.0
        configured = self._configured_derivatives_leverage_for_plan(plan)
        selected = float(plan.leverage_retry_final or 0.0)
        if selected <= 0 and 0 < float(plan.leverage or 0.0) < configured:
            selected = float(plan.leverage)
        if selected <= 0 or selected >= configured:
            return 0.0
        return selected

    def _ensure_preselected_derivatives_leverage(self, plan: TradePlan) -> None:
        selected = self._preselected_lower_derivatives_leverage(plan)
        if selected <= 0:
            return
        setter = getattr(self.exchange, "set_derivatives_leverage", None)
        if not callable(setter):
            return
        try:
            response = setter(plan.symbol, buy_leverage=selected, sell_leverage=selected)
        except Exception as exc:
            if not self._is_idempotent_leverage_set_error(exc):
                raise
            response = {"retCode": 0, "idempotent": True, "message": str(exc)}
        plan.leverage = float(selected)
        plan.margin_required = safe_div(plan.notional_value, max(plan.leverage, 1.0))
        plan.leverage_retry_final = float(selected)
        plan.leverage_retry_history.append(
            {
                "source": "pre_order_leverage_set",
                "leverage": float(selected),
                "response": response,
            }
        )
        bot_info(LOGGER, self.config, "order leverage set %s leverage=%s", plan.symbol, num(selected))

    def _set_retry_leverage(self, plan: TradePlan, leverage: float, error: Exception, attempt: int) -> dict[str, Any]:
        response = self.exchange.set_derivatives_leverage(
            plan.symbol,
            buy_leverage=leverage,
            sell_leverage=leverage,
        )
        plan.leverage = float(leverage)
        plan.margin_required = safe_div(plan.notional_value, max(plan.leverage, 1.0))
        plan.leverage_retry_attempts = int(plan.leverage_retry_attempts or 0) + 1
        plan.leverage_retry_final = float(leverage)
        plan.leverage_retry_error = str(error)
        plan.leverage_retry_history.append(
            {
                "attempt": attempt,
                "leverage": float(leverage),
                "previous_error": str(error),
                "set_leverage_response": response,
            }
        )
        return response

    def _create_entry_order_with_leverage_retry(
        self,
        plan: TradePlan,
        *,
        qty: float,
        side: str,
        order_type: str,
        price: float | None,
        order_link_id: str,
        entry_tpsl: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, TradeEnvelope | None]:
        try:
            self._ensure_preselected_derivatives_leverage(plan)
            return self._create_entry_order_with_duplicate_recovery(
                plan,
                qty=qty,
                side=side,
                order_type=order_type,
                price=price,
                order_link_id=order_link_id,
                entry_tpsl=entry_tpsl,
            )
        except Exception as exc:
            if not self._is_leverage_execution_error(exc):
                raise
            last_error: Exception = exc
            candidates = self._lower_leverage_candidates(plan.leverage)
            for attempt, leverage in enumerate(candidates, start=1):
                retry_link_id = self._next_order_link_id(plan.trade_key, "entry")
                try:
                    response = self._set_retry_leverage(plan, leverage, last_error, attempt)
                    bot_info(
                        LOGGER,
                        self.config,
                        "order leverage retry %s attempt=%s/%s leverage=%s link=%s",
                        plan.symbol,
                        attempt,
                        len(candidates),
                        num(leverage),
                        short_text(retry_link_id, limit=34),
                    )
                    plan.leverage_retry_history[-1]["set_leverage_response"] = response
                    return self._create_entry_order_with_duplicate_recovery(
                        plan,
                        qty=qty,
                        side=side,
                        order_type=order_type,
                        price=price,
                        order_link_id=retry_link_id,
                        entry_tpsl=entry_tpsl,
                    )
                except Exception as retry_exc:
                    if not self._is_leverage_execution_error(retry_exc):
                        raise
                    last_error = retry_exc
                    plan.leverage_retry_error = str(retry_exc)
                    if plan.leverage_retry_history:
                        plan.leverage_retry_history[-1]["order_error"] = str(retry_exc)
                    LOGGER.warning(
                        "%s leverage retry failed at %.8f: %s",
                        plan.trade_key,
                        leverage,
                        retry_exc,
                    )
                    continue
            raise last_error

    def _entry_tpsl_params(self, plan: TradePlan, spec: SymbolSpec, entry_order_type: str) -> dict[str, Any]:
        if not self.config.attach_tpsl_to_entry_orders:
            return {}
        tp = plan.tp2 if plan.tp2 > 0 else plan.tp1
        sl = plan.sl
        entry = plan.entry_est or plan.planned_entry or plan.execution_price
        if tp <= 0 or sl <= 0 or entry <= 0:
            return {}
        if plan.is_buy:
            if tp <= entry or sl >= entry:
                return {}
        else:
            if tp >= entry or sl <= entry:
                return {}
        tp = round_price(tp, spec.tick_size)
        sl = round_price(sl, spec.tick_size)
        if tp <= 0 or sl <= 0:
            return {}
        if self._is_derivatives():
            mode = self.config.derivatives_tpsl_mode
            tp_order_type = "Market" if mode == "Full" else "Market"
            sl_order_type = "Market" if mode == "Full" else "Market"
            return {
                "take_profit": tp,
                "stop_loss": sl,
                "tpsl_mode": mode,
                "tp_trigger_by": self.config.derivatives_tp_trigger_by,
                "sl_trigger_by": self.config.derivatives_sl_trigger_by,
                "tp_order_type": tp_order_type,
                "sl_order_type": sl_order_type,
            }
        if self.config.is_spot and self.config.spot_attach_tpsl_to_limit_entries and plan.is_buy and entry_order_type == "Limit":
            return {
                "take_profit": tp,
                "stop_loss": sl,
                "tp_order_type": "Market",
                "sl_order_type": "Market",
            }
        return {}

    @staticmethod
    def _mark_entry_tpsl(plan: TradePlan, entry_tpsl: dict[str, Any], *, source: str) -> None:
        plan.entry_tpsl_attached = bool(entry_tpsl)
        plan.entry_tpsl_source = source if entry_tpsl else ""
        plan.entry_tpsl_mode = str(entry_tpsl.get("tpsl_mode", "") or ("spot_limit_tpsl" if entry_tpsl else ""))
        plan.entry_tpsl_tp = float(entry_tpsl.get("take_profit", 0.0) or 0.0)
        plan.entry_tpsl_sl = float(entry_tpsl.get("stop_loss", 0.0) or 0.0)
        plan.entry_tpsl_payload = dict(entry_tpsl)
        plan.entry_tpsl_error = ""

    def _spot_entry_tpsl_attached(self, envelope: TradeEnvelope) -> bool:
        return bool(
            self.config.is_spot
            and envelope.plan.entry_tpsl_attached
            and envelope.plan.entry_tpsl_source == "entry_order"
            and envelope.entry_order_type == "Limit"
        )

    def _entry_risk_reference(self, plan: TradePlan) -> float:
        reference_entry = plan.planned_entry or plan.entry_est or plan.filled_entry
        return abs(reference_entry - plan.sl)

    def _aggregate_executions(self, executions: list[dict[str, Any]]) -> tuple[float, float, float, int]:
        total_qty = 0.0
        total_value = 0.0
        total_fee = 0.0
        last_ts = 0
        for item in executions:
            qty = float(item.get("execQty", 0.0) or 0.0)
            price = float(item.get("execPrice", 0.0) or 0.0)
            total_qty += qty
            total_value += qty * price
            total_fee += float(item.get("execFee", 0.0) or 0.0)
            exec_time = int(float(item.get("execTime", 0.0) or 0.0) / 1000.0) if item.get("execTime") else 0
            last_ts = max(last_ts, exec_time)
        return total_qty, total_value, total_fee, last_ts

    @staticmethod
    def _order_timestamp_seconds(order: dict[str, Any]) -> int:
        raw = order.get("updatedTime") or order.get("createdTime") or order.get("execTime") or 0
        if not raw:
            return 0
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 0
        if value > 1_000_000_000_000:
            return int(value / 1000.0)
        return int(value)

    def _synthetic_execution_from_order(self, order: dict[str, Any]) -> dict[str, Any] | None:
        qty = float(order.get("cumExecQty", 0.0) or 0.0)
        if qty <= 0:
            return None
        price = float(order.get("avgPrice", 0.0) or 0.0)
        if price <= 0:
            value = float(order.get("cumExecValue", 0.0) or 0.0)
            if value > 0:
                price = value / qty
        if price <= 0:
            price = float(order.get("price", 0.0) or 0.0)
        if price <= 0:
            return None
        return {
            "execQty": str(qty),
            "execPrice": str(price),
            "execFee": str(float(order.get("cumExecFee", 0.0) or 0.0)),
            "execTime": str(self._order_timestamp_seconds(order) * 1000),
            "orderLinkId": order.get("orderLinkId", ""),
        }

    @staticmethod
    def _oco_target_role(child: ChildOrder) -> str:
        target_role = str(child.payload.get("target_role", "") or "")
        return target_role if target_role in {"tp1", "tp2"} else "tp2"

    def _resolve_oco_exit_role(self, child: ChildOrder, order: dict[str, Any] | None = None, exec_price: float = 0.0) -> str:
        payload = dict(child.payload or {})
        if order:
            payload.update(order)
        oco_trigger = str(payload.get("ocoTriggerBy", "") or "")
        if "Sl" in oco_trigger or "SL" in oco_trigger:
            return "sl"
        if "Tp" in oco_trigger or "TP" in oco_trigger:
            return self._oco_target_role(child)
        if exec_price > 0 and child.trigger_price > 0 and child.price > 0:
            sl_gap = abs(exec_price - child.trigger_price)
            tp_gap = abs(exec_price - child.price)
            if sl_gap < tp_gap:
                return "sl"
        return self._oco_target_role(child)

    def open_risk_money(self, envelopes: list[TradeEnvelope]) -> float:
        total = 0.0
        for envelope in envelopes:
            if envelope.status not in self._active_statuses():
                continue
            entry = envelope.plan.filled_entry or envelope.plan.entry_est
            risk_dist = abs(entry - envelope.plan.sl)
            total += risk_dist * envelope.remaining_qty
        return total

    def has_capacity_for_new_trade(self, envelopes: list[TradeEnvelope]) -> bool:
        active = [env for env in envelopes if env.status in self._active_statuses()]
        if self.config.skip_if_any_position_open and active:
            return False
        if len(active) >= self.config.max_open_positions:
            return False
        if self.config.max_total_risk_enable:
            return self.open_risk_money(active) < self.config.max_total_risk_money
        return True

    def _has_active_symbol_exposure(self, envelopes: list[TradeEnvelope], symbol: str) -> bool:
        return any(
            envelope.symbol == symbol
            and envelope.status in self._active_statuses()
            for envelope in envelopes
        )

    def size_for_plan(
        self,
        plan: TradePlan,
        spec: SymbolSpec,
        *,
        available_quote: float,
        equity: float,
        market_order: bool,
    ) -> tuple[float, float]:
        risk_budget = self.config.risk_per_trade_money
        if risk_budget <= 0:
            risk_base = equity if equity > 0 else available_quote
            risk_pct = max(0.0, float(self.config.risk_per_trade_pct))
            if self.config.hard_max_risk_pct > 0:
                risk_pct = min(risk_pct, float(self.config.hard_max_risk_pct))
            risk_budget = risk_base * (risk_pct / 100.0)
        risk_budget *= max(0.0, plan.history_risk_multiplier or 1.0)
        risk_dist = abs(plan.entry_est - plan.sl)
        if risk_budget <= 0 or risk_dist <= 0:
            return 0.0, 0.0

        risk_per_unit = risk_dist
        if spec.tick_value > 0 and spec.tick_size > 0:
            risk_per_unit = (risk_dist / spec.tick_size) * spec.tick_value
        if risk_per_unit <= 0:
            return 0.0, 0.0
        desired_qty = risk_budget / risk_per_unit
        max_qty_cap = spec.max_market_order_qty if market_order else spec.max_limit_order_qty
        if self._is_derivatives():
            leverage = max(1.0, float(plan.leverage or self.config.derivatives_leverage or 1.0))
            notional_cap = float(self.config.derivatives_max_position_notional_usdt or 0.0)
            raw_qty = min(desired_qty, max_qty_cap or desired_qty)
            if notional_cap > 0 and plan.entry_est > 0:
                raw_qty = min(raw_qty, notional_cap / plan.entry_est)
            qty = floor_notional_qty(raw_qty, spec.qty_step or spec.base_precision or spec.min_order_qty, spec.min_order_qty, max_qty_cap or raw_qty)
            if qty <= 0:
                self._mark_block(plan, "structural_stop_too_wide_for_min_size")
                return 0.0, 0.0
            reference_price = max(plan.entry_est, plan.execution_price, plan.mark_price_at_signal, 0.0)
            notional = qty * reference_price
            min_value = max(self._min_order_value(spec), float(spec.min_notional or 0.0))
            if min_value > 0 and (reference_price <= 0 or notional < min_value):
                self._mark_block(plan, "structural_stop_too_wide_for_min_size")
                return 0.0, 0.0
            margin_required = notional / leverage
            if self.config.derivatives_max_margin_usage_pct > 0 and equity > 0:
                if margin_required > equity * float(self.config.derivatives_max_margin_usage_pct):
                    self._mark_block(plan, "margin_usage_too_high")
                    return 0.0, 0.0
            plan.notional_value = notional
            plan.margin_required = margin_required
            plan.maintenance_margin = max(0.0, notional * 0.005)
            actual_risk = qty * risk_per_unit
            return qty, actual_risk
        fee_buffer = 1.0 + (self.config.fee_reserve_bps_for_product(plan.product_mode or self.config.product_mode) / 10000.0)
        spendable_quote = max(0.0, available_quote - self.config.min_free_usdt_buffer)
        affordable_qty = spendable_quote / max(plan.entry_est * fee_buffer, 1e-12)
        qty_step = spec.qty_step or spec.base_precision or spec.min_order_qty
        risk_shortfall_tolerance_qty = max(qty_step, 1e-12) * 0.5
        risk_shortfall = desired_qty > affordable_qty + risk_shortfall_tolerance_qty
        cap_shortfall = max_qty_cap > 0 and desired_qty > max_qty_cap + risk_shortfall_tolerance_qty
        if self.config.use_full_available_quote_on_risk_shortfall and risk_shortfall:
            # When the wallet cannot reach the configured risk budget, prefer
            # deploying nearly all available quote balance instead of preserving
            # the idle buffer and underfilling the trade.
            fallback_quote_budget = available_quote * self._full_quote_fallback_fraction()
            affordable_qty = max(affordable_qty, fallback_quote_budget / max(plan.entry_est * fee_buffer, 1e-12))
            risk_shortfall = desired_qty > affordable_qty + risk_shortfall_tolerance_qty
        if (risk_shortfall or cap_shortfall) and not self.config.use_full_available_quote_on_risk_shortfall:
            if plan.stop_quality_category == "structural_wide" or risk_shortfall:
                plan.deterministic_block_reason = "structural_stop_too_wide_for_min_size"
                if "structural_stop_too_wide_for_min_size" not in plan.deterministic_block_codes:
                    plan.deterministic_block_codes.append("structural_stop_too_wide_for_min_size")
            return 0.0, 0.0
        raw_qty = min(desired_qty, affordable_qty, max_qty_cap or desired_qty)
        qty = floor_notional_qty(raw_qty, qty_step, spec.min_order_qty, max_qty_cap or raw_qty)
        if qty <= 0:
            plan.deterministic_block_reason = "structural_stop_too_wide_for_min_size"
            if "structural_stop_too_wide_for_min_size" not in plan.deterministic_block_codes:
                plan.deterministic_block_codes.append("structural_stop_too_wide_for_min_size")
            return 0.0, 0.0
        min_reference_price = self._plan_min_order_reference_price(plan)
        notional = qty * min_reference_price
        if self._min_order_value(spec) > 0 and (min_reference_price <= 0 or notional < self._min_order_value(spec)):
            if plan.stop_quality_category == "structural_wide":
                plan.deterministic_block_reason = "structural_stop_too_wide_for_min_size"
                if "structural_stop_too_wide_for_min_size" not in plan.deterministic_block_codes:
                    plan.deterministic_block_codes.append("structural_stop_too_wide_for_min_size")
            return 0.0, 0.0
        actual_risk = qty * risk_per_unit
        return qty, actual_risk

    def open_trade(
        self,
        plan: TradePlan,
        spec: SymbolSpec,
        *,
        best_bid: float,
        best_ask: float,
        bid_size: float = 0.0,
        ask_size: float = 0.0,
        turnover24h: float = 0.0,
        volume24h: float = 0.0,
        available_quote: float,
        wallet_balance: float,
        equity: float,
        envelopes: list[TradeEnvelope],
    ) -> TradeEnvelope | None:
        self._apply_product_fields(plan)
        if not self._is_derivatives() and not plan.is_buy:
            self._mark_block(plan, "product_mode_integrity_failed")
            return None
        if self._is_derivatives():
            readiness_block = self._derivatives_entry_readiness_block()
            if readiness_block:
                self._mark_block(plan, readiness_block)
                return None
            integrity_block = self._derivatives_integrity_block(plan, envelopes)
            if integrity_block:
                self._mark_block(plan, integrity_block)
                return None
        if plan.event_risk_class == "high_event" and self.config.news_block_high_event:
            self._mark_block(plan, "news_risk_high")
            return None
        if plan.volatility_profile == "shock_expansion":
            plan.history_risk_multiplier = min(plan.history_risk_multiplier, 0.50)
        if self._stop_trading_active(wallet_balance=wallet_balance, equity=equity):
            self._mark_block(plan, "stop_trading_active")
            return None
        if self._has_active_symbol_exposure(envelopes, plan.symbol):
            self._mark_block(plan, "symbol_already_active")
            return None
        if not self.has_capacity_for_new_trade(envelopes):
            self._mark_block(plan, "max_open_positions_reached")
            return None

        entry_px = (best_ask if plan.is_buy else best_bid) if (best_ask > 0 or best_bid > 0) else plan.entry_est
        if entry_px <= 0:
            entry_px = plan.entry_est
        planned_risk = abs(plan.entry_est - plan.sl)
        if planned_risk <= 0:
            self._mark_block(plan, "risk_invalid")
            return None
        drift_signed = (entry_px - plan.entry_est) / planned_risk if plan.is_buy else (plan.entry_est - entry_px) / planned_risk
        adverse_drift = max(0.0, drift_signed * planned_risk)
        min_fvg_width_ticks = self._plan_threshold(plan, "min_fvg_width_ticks", self.config.min_fvg_width_ticks)
        market_entry_tolerance_r = self._plan_threshold(plan, "market_entry_tolerance_r", self.config.market_entry_tolerance_r)
        hard_limit = max(planned_risk * self.config.max_entry_drift_r, spec.tick_size * min_fvg_width_ticks)

        market_tol = planned_risk * market_entry_tolerance_r
        zone_low = plan.entry_zone_low if plan.entry_zone_low > 0 else plan.entry_est - market_tol
        zone_high = plan.entry_zone_high if plan.entry_zone_high > 0 else plan.entry_est + market_tol
        market_order = zone_low <= entry_px <= zone_high
        rounded_live_entry = round_price(entry_px, spec.tick_size)
        if market_order and plan.is_buy and rounded_live_entry > zone_high:
            market_order = False
        if market_order and (not plan.is_buy) and rounded_live_entry < zone_low:
            market_order = False
        if market_order and adverse_drift > hard_limit:
            self._mark_block(plan, "entry_drift_too_high")
            return None
        live_plan = deepcopy(plan)
        self._apply_product_fields(live_plan)
        live_plan.magic_number = live_plan.magic_number or str(self.config.bot_magic_number or "")
        entry_for_sizing = entry_px if market_order else plan.entry_est
        live_plan.signal_price = plan.entry_est
        live_plan.execution_price = entry_px if market_order else plan.entry_est
        live_plan.drift_r = drift_signed
        live_plan.drift_direction = "adverse" if live_plan.drift_r > 0 else ("favorable" if live_plan.drift_r < 0 else "none")
        live_plan.drift_reason = "market_entry_inside_zone" if market_order else "pending_entry"
        live_plan.fill_model_used = "live_market_entry" if market_order else "live_limit_entry"
        if not market_order:
            entry_for_sizing, live_plan.pending_relaxed = self._relaxed_pending_entry_price(live_plan, spec)
        if not self._rebuild_plan_prices(live_plan, spec, entry_for_sizing):
            plan.deterministic_block_reason = live_plan.deterministic_block_reason
            plan.deterministic_block_codes = list(live_plan.deterministic_block_codes)
            if not plan.deterministic_block_reason:
                self._mark_block(plan, "price_plan_repair_failed")
            return None
        if self._plan_rr2(live_plan) < self._effective_rr2_floor(live_plan):
            self._mark_block(plan, "target_too_close")
            return None
        if self._is_derivatives():
            market_block = self._derivatives_market_block(live_plan)
            if market_block:
                self._mark_block(plan, market_block)
                return None
            funding_block = self._derivatives_funding_block(live_plan)
            if funding_block == "adverse_funding_window":
                self._mark_block(plan, funding_block)
                return None
            elif funding_block:
                live_plan.soft_flags.append(funding_block)

        live_plan.planned_entry = plan.entry_est
        live_plan.planned_sl = plan.sl
        live_plan.planned_tp1 = plan.tp1
        live_plan.planned_tp2 = plan.tp2
        live_plan.planned_rr2 = self._plan_rr2(plan)
        live_plan.planned_at = now_ts()

        qty, actual_risk = self.size_for_plan(
            live_plan,
            spec,
            available_quote=available_quote,
            equity=equity,
            market_order=market_order,
        )
        if qty <= 0 or actual_risk <= 0:
            plan.deterministic_block_reason = live_plan.deterministic_block_reason
            plan.deterministic_block_codes = list(live_plan.deterministic_block_codes)
            if not plan.deterministic_block_reason:
                self._mark_block(plan, "sizing_failed")
            return None
        bot_info(
            LOGGER,
            self.config,
            "size ok %s qty=%s risk=%s quote=%s",
            plan_brief(live_plan),
            num(qty),
            num(actual_risk),
            num(available_quote),
        )
        if self._is_derivatives():
            liquidation_block = self._derivatives_liquidation_block(live_plan, live_plan.execution_price or live_plan.entry_est)
            if liquidation_block:
                self._mark_block(plan, liquidation_block)
                return None
            if self.config.derivatives_max_symbol_notional_usdt > 0:
                if self._active_notional(envelopes, symbol=live_plan.symbol) + live_plan.notional_value > self.config.derivatives_max_symbol_notional_usdt:
                    self._mark_block(plan, "max_symbol_notional_exceeded")
                    return None
            if self.config.derivatives_max_total_notional_usdt > 0:
                if self._active_notional(envelopes) + live_plan.notional_value > self.config.derivatives_max_total_notional_usdt:
                    self._mark_block(plan, "max_total_notional_exceeded")
                    return None
        if not self._execution_quality_ok(
            live_plan,
            spec,
            market_order=market_order,
            qty=qty,
            best_bid=best_bid,
            best_ask=best_ask,
            bid_size=bid_size,
            ask_size=ask_size,
            turnover24h=turnover24h,
            volume24h=volume24h,
        ):
            self._mark_block(plan, "execution_quality_failed")
            return None
        if self.config.max_total_risk_enable and self.open_risk_money(envelopes) + actual_risk > self.config.max_total_risk_money:
            self._mark_block(plan, "max_total_risk_exceeded")
            return None

        live_plan.initial_volume = qty
        live_plan.portfolio_usd_exposure_value = qty * max(live_plan.entry_est, entry_px, 0.0)
        if self._is_derivatives():
            live_plan.notional_value = max(live_plan.notional_value, live_plan.portfolio_usd_exposure_value)
            live_plan.margin_required = live_plan.margin_required or safe_div(live_plan.notional_value, max(live_plan.leverage, 1.0))
        live_plan.final_live_score = max(
            0.0,
            round(live_plan.setup_score - (live_plan.live_execution_cost_r * 10.0) - (max(0.0, live_plan.drift_r) * 5.0), 4),
        )
        entry_order_type = "Market" if market_order else "Limit"
        live_plan.final_trade_permission = "EXECUTE_MARKET" if market_order else "PLACE_PENDING"
        live_plan.final_permission_reason = "live_entry_zone_valid" if market_order else "pending_entry_price_valid"
        live_plan.final_action = live_plan.final_trade_permission
        live_plan.final_action_reason = live_plan.final_permission_reason
        entry_price = round_price(live_plan.entry_est, spec.tick_size) if not market_order else None
        entry_tpsl = self._entry_tpsl_params(live_plan, spec, entry_order_type)
        self._mark_entry_tpsl(live_plan, entry_tpsl, source="entry_order")
        existing_entry_order = self._active_bot_entry_order_for_symbol(live_plan.symbol, self._entry_side(live_plan))
        if existing_entry_order is not None:
            return self._adopt_open_entry_order(
                live_plan,
                fallback_qty=qty,
                order=existing_entry_order,
                entry_order_type=entry_order_type,
            )

        order_link_id = self._next_order_link_id(live_plan.trade_key, "entry")
        try:
            if market_order:
                self._bump_funnel_counter("market_attempts")
            bot_info(
                LOGGER,
                self.config,
                "order send %s type=%s qty=%s price=%s link=%s",
                live_plan.symbol,
                entry_order_type,
                num(qty),
                num(entry_price or live_plan.execution_price or live_plan.entry_est),
                short_text(order_link_id, limit=34),
            )
            response, order_link_id, adopted_envelope = self._create_entry_order_with_leverage_retry(
                live_plan,
                qty=qty,
                side=self._entry_side(live_plan),
                order_type=entry_order_type,
                price=entry_price,
                order_link_id=order_link_id,
                entry_tpsl=entry_tpsl,
            )
            live_plan.entry_tpsl_response = response if entry_tpsl else {}
            if adopted_envelope is not None:
                return adopted_envelope
        except Exception as exc:
            if self._is_duplicate_order_link_error(exc):
                LOGGER.warning("%s entry skipped after duplicate orderLinkId recovery failed: %s", live_plan.trade_key, exc)
                return None
            if self._is_order_value_lower_limit_error(exc):
                LOGGER.warning(
                    "%s entry skipped after Bybit rejected order value below minimum: qty=%.8f entry=%.8f min_order_value=%.8f (%s)",
                    live_plan.trade_key,
                    qty,
                    live_plan.entry_est,
                    self._min_order_value(spec),
                    exc,
                )
                return None
            if self._is_leverage_execution_error(exc):
                live_plan.leverage_retry_error = str(exc)
                plan.leverage_retry_attempts = live_plan.leverage_retry_attempts
                plan.leverage_retry_final = live_plan.leverage_retry_final
                plan.leverage_retry_error = live_plan.leverage_retry_error
                plan.leverage_retry_history = list(live_plan.leverage_retry_history)
                self._mark_block(plan, "derivatives_leverage_retry_exhausted")
                LOGGER.warning(
                    "%s entry skipped after leverage retries exhausted: %s",
                    live_plan.trade_key,
                    exc,
                )
                return None
            if not self._is_insufficient_balance_error(exc):
                raise
            retry_available_quote = self._refreshed_available_quote()
            retry_quote_budget = retry_available_quote * self._full_quote_fallback_fraction()
            retry_qty, retry_risk = self._quote_budget_qty(
                live_plan,
                spec,
                quote_budget=retry_quote_budget,
                market_order=market_order,
            )
            tolerance = max(spec.qty_step or 0.0, spec.min_order_qty or 0.0, 1e-12) * 0.5
            if retry_qty <= 0 or retry_qty >= qty - tolerance:
                LOGGER.warning(
                    "%s entry skipped after insufficient balance; refreshed available quote %.8f only supports %.8f %s",
                    live_plan.trade_key,
                    retry_available_quote,
                    retry_qty,
                    spec.base_coin,
                )
                return None
            LOGGER.warning(
                "%s entry retrying after insufficient balance: %.8f -> %.8f %s using %.2f%% of refreshed quote balance",
                live_plan.trade_key,
                qty,
                retry_qty,
                spec.base_coin,
                self._full_quote_fallback_fraction() * 100.0,
            )
            retry_link_id = self._next_order_link_id(live_plan.trade_key, "entry")
            try:
                bot_info(
                    LOGGER,
                    self.config,
                    "order retry %s type=%s qty=%s link=%s",
                    live_plan.symbol,
                    entry_order_type,
                    num(retry_qty),
                    short_text(retry_link_id, limit=34),
                )
                response, retry_link_id, adopted_envelope = self._create_entry_order_with_leverage_retry(
                    live_plan,
                    qty=retry_qty,
                    side=self._entry_side(live_plan),
                    order_type=entry_order_type,
                    price=entry_price,
                    order_link_id=retry_link_id,
                    entry_tpsl=entry_tpsl,
                )
                live_plan.entry_tpsl_response = response if entry_tpsl else {}
                if adopted_envelope is not None:
                    return adopted_envelope
            except Exception as retry_exc:
                if self._is_duplicate_order_link_error(retry_exc):
                    LOGGER.warning(
                        "%s entry skipped after retry duplicate orderLinkId recovery failed: %s",
                        live_plan.trade_key,
                        retry_exc,
                    )
                    return None
                if self._is_order_value_lower_limit_error(retry_exc):
                    LOGGER.warning(
                        "%s entry skipped after retry hit Bybit minimum order value at %.8f %s (%s)",
                        live_plan.trade_key,
                        retry_qty,
                        spec.base_coin,
                        retry_exc,
                    )
                    return None
                if self._is_insufficient_balance_error(retry_exc):
                    LOGGER.warning(
                        "%s entry skipped after retry also hit insufficient balance at %.8f %s",
                        live_plan.trade_key,
                        retry_qty,
                        spec.base_coin,
                    )
                    return None
                if self._is_leverage_execution_error(retry_exc):
                    live_plan.leverage_retry_error = str(retry_exc)
                    plan.leverage_retry_attempts = live_plan.leverage_retry_attempts
                    plan.leverage_retry_final = live_plan.leverage_retry_final
                    plan.leverage_retry_error = live_plan.leverage_retry_error
                    plan.leverage_retry_history = list(live_plan.leverage_retry_history)
                    self._mark_block(plan, "derivatives_leverage_retry_exhausted")
                    LOGGER.warning(
                        "%s entry skipped after retry leverage attempts exhausted: %s",
                        live_plan.trade_key,
                        retry_exc,
                    )
                    return None
                raise
            qty = retry_qty
            actual_risk = retry_risk
            order_link_id = retry_link_id
            live_plan.initial_volume = qty
        envelope = self._create_envelope(
            live_plan,
            qty,
            response,
            "pending_entry",
            entry_order_type,
            entry_order_link_id=order_link_id,
        )
        self.state.upsert_trade_envelope(envelope)
        if entry_order_type == "Limit":
            self._bump_funnel_counter("pending_orders_placed")
        bot_info(
            LOGGER,
            self.config,
            "order placed %s key=%s status=%s type=%s qty=%s link=%s",
            live_plan.symbol,
            envelope.trade_key,
            envelope.status,
            entry_order_type,
            num(qty),
            short_text(order_link_id, limit=34),
        )
        return envelope

    def mark_market_price(self, envelope: TradeEnvelope, price: float) -> None:
        plan = envelope.plan
        entry = plan.filled_entry or plan.entry_est
        if price <= 0 or entry <= 0:
            return
        old_mfe = plan.mfe_price
        old_mae = plan.mae_price
        if plan.mfe_price <= 0:
            plan.mfe_price = entry
        if plan.mae_price <= 0:
            plan.mae_price = entry
        if plan.is_buy:
            plan.mfe_price = max(plan.mfe_price, price)
            plan.mae_price = min(plan.mae_price, price)
        else:
            plan.mfe_price = min(plan.mfe_price, price)
            plan.mae_price = max(plan.mae_price, price)
        plan.mfe_r = risk_multiple(entry, plan.sl, plan.mfe_price, plan.is_buy)
        plan.mae_r = risk_multiple(entry, plan.sl, plan.mae_price, plan.is_buy)
        if plan.mfe_price != old_mfe or plan.mae_price != old_mae:
            envelope.last_event_at = now_ts()
            self.state.upsert_trade_envelope(envelope)

    def record_entry_fill(self, envelope: TradeEnvelope, fill_price: float, fill_qty: float, fee: float = 0.0, fill_ts: int = 0) -> TradeEnvelope:
        if fill_qty <= 0:
            return envelope
        plan = envelope.plan
        prior_qty = plan.entry_filled_qty
        prior_status = envelope.status
        new_qty = prior_qty + fill_qty
        if new_qty <= 0:
            return envelope
        if prior_qty > 0 and plan.filled_entry > 0:
            plan.filled_entry = ((plan.filled_entry * prior_qty) + (fill_price * fill_qty)) / new_qty
        else:
            plan.filled_entry = fill_price
        plan.entry_filled_qty = new_qty
        plan.initial_volume = max(plan.initial_volume, new_qty)
        plan.entry_fee += fee
        self._sync_fee_totals(plan)
        event_ts = fill_ts or now_ts()
        plan.filled_at = max(plan.filled_at, event_ts)
        if not plan.position_id:
            plan.position_id = envelope.entry_order_id or envelope.entry_order_link_id or envelope.trade_key
        reference_entry = plan.planned_entry or plan.entry_est or plan.filled_entry
        plan.fill_slippage = (plan.filled_entry - reference_entry) if plan.is_buy else (reference_entry - plan.filled_entry)
        plan.fill_slippage_r = safe_div(plan.fill_slippage, self._entry_risk_reference(plan))
        if plan.mfe_price <= 0:
            plan.mfe_price = plan.filled_entry
        if plan.mae_price <= 0:
            plan.mae_price = plan.filled_entry
        envelope.base_qty = new_qty
        envelope.remaining_qty = max(0.0, new_qty - plan.closed_qty)
        envelope.status = ("position_open" if self._is_derivatives() else "open") if envelope.remaining_qty > 0 else envelope.status
        envelope.last_event_at = event_ts
        self.state.upsert_trade_envelope(envelope)
        if prior_qty <= 0 and new_qty > 0:
            if prior_status == "pending_entry":
                self._bump_funnel_counter("pending_fills")
            self._bump_funnel_counter("trades_opened")
        bot_info(
            LOGGER,
            self.config,
            "fill entry %s qty=%s avg=%s status=%s slipR=%s",
            envelope.symbol,
            num(fill_qty),
            num(plan.filled_entry),
            envelope.status,
            num(plan.fill_slippage_r, places=3),
        )
        self._refresh_post_fill_derivatives_liquidation(envelope)
        return envelope

    def sync_entry_fills(self, envelope: TradeEnvelope, executions: list[dict[str, Any]]) -> TradeEnvelope:
        total_qty, total_value, total_fee, last_ts = self._aggregate_executions(executions)
        if total_qty <= 0:
            return envelope
        prior_qty = envelope.plan.entry_filled_qty
        prior_status = envelope.status
        plan = envelope.plan
        plan.filled_entry = total_value / total_qty
        plan.entry_filled_qty = total_qty
        plan.initial_volume = max(plan.initial_volume, total_qty)
        plan.entry_fee = total_fee
        self._sync_fee_totals(plan)
        plan.filled_at = last_ts or plan.filled_at or now_ts()
        if not plan.position_id:
            plan.position_id = envelope.entry_order_id or envelope.entry_order_link_id or envelope.trade_key
        reference_entry = plan.planned_entry or plan.entry_est or plan.filled_entry
        plan.fill_slippage = (plan.filled_entry - reference_entry) if plan.is_buy else (reference_entry - plan.filled_entry)
        plan.fill_slippage_r = safe_div(plan.fill_slippage, self._entry_risk_reference(plan))
        if plan.mfe_price <= 0:
            plan.mfe_price = plan.filled_entry
        if plan.mae_price <= 0:
            plan.mae_price = plan.filled_entry
        envelope.base_qty = total_qty
        envelope.remaining_qty = max(0.0, total_qty - plan.closed_qty)
        if envelope.remaining_qty > 0 and envelope.status == "pending_entry":
            envelope.status = "position_open" if self._is_derivatives() else "open"
        envelope.last_event_at = max(envelope.last_event_at, plan.filled_at)
        self.state.upsert_trade_envelope(envelope)
        if prior_qty <= 0 and total_qty > 0:
            if prior_status == "pending_entry":
                self._bump_funnel_counter("pending_fills")
            self._bump_funnel_counter("trades_opened")
        bot_info(
            LOGGER,
            self.config,
            "fill sync %s qty=%s avg=%s status=%s slipR=%s",
            envelope.symbol,
            num(total_qty),
            num(plan.filled_entry),
            envelope.status,
            num(plan.fill_slippage_r, places=3),
        )
        self._refresh_post_fill_derivatives_liquidation(envelope)
        return envelope

    def _refresh_post_fill_derivatives_liquidation(self, envelope: TradeEnvelope) -> None:
        if not self._is_derivatives():
            return
        plan = envelope.plan
        self._apply_product_fields(plan)
        live_position = self._matching_live_position(plan)
        if live_position is None:
            return
        liq = float(live_position.get("liqPrice", live_position.get("liquidationPrice", 0.0)) or 0.0)
        if liq <= 0:
            return
        plan.liquidation_price_est = liq
        entry = plan.filled_entry or plan.entry_est
        self._update_liquidation_fields(plan, entry)
        block = self._derivatives_liquidation_block(plan, entry)
        if block:
            self._mark_block(plan, block)
            self._mark_block(plan, "post_fill_liquidation_risk")
            envelope.status = "liquidation_risk"
            envelope.notes = "post_fill_liquidation_risk"
            envelope.last_event_at = now_ts()
            self.state.upsert_trade_envelope(envelope)

    def record_exit_fill(self, envelope: TradeEnvelope, fill_qty: float, fill_price: float, fee: float = 0.0, fill_ts: int = 0) -> TradeEnvelope:
        if fill_qty <= 0:
            return envelope
        plan = envelope.plan
        entry = plan.filled_entry or plan.entry_est
        if entry <= 0:
            return envelope
        gross = (fill_price - entry) * fill_qty if plan.is_buy else (entry - fill_price) * fill_qty
        plan.gross_realized_pnl += gross
        plan.exit_fee += fee
        self._sync_fee_totals(plan)
        plan.closed_qty += fill_qty
        total_qty = max(plan.entry_filled_qty, envelope.base_qty, plan.initial_volume)
        envelope.remaining_qty = max(0.0, total_qty - plan.closed_qty)
        plan.realized_pnl = plan.gross_realized_pnl - plan.fees_paid
        risk_money = abs(entry - plan.sl) * max(total_qty, 1e-12)
        plan.realized_r = safe_div(plan.realized_pnl, risk_money)
        event_ts = fill_ts or now_ts()
        if envelope.remaining_qty <= 0:
            plan.closed_at = max(plan.closed_at, event_ts)
        self._refresh_lifecycle_analytics(plan)
        envelope.last_event_at = event_ts
        self.state.upsert_trade_envelope(envelope)
        bot_info(
            LOGGER,
            self.config,
            "fill exit %s qty=%s price=%s left=%s pnl=%s r=%s",
            envelope.symbol,
            num(fill_qty),
            num(fill_price),
            num(envelope.remaining_qty),
            num(plan.realized_pnl),
            num(plan.realized_r, places=3),
        )
        return envelope

    def sync_exit_fills(self, envelope: TradeEnvelope, executions: list[dict[str, Any]]) -> TradeEnvelope:
        plan = envelope.plan
        entry = plan.filled_entry or plan.entry_est
        if entry <= 0:
            return envelope
        total_qty = 0.0
        total_fee = 0.0
        gross = 0.0
        last_ts = 0
        for item in executions:
            qty = float(item.get("execQty", 0.0) or 0.0)
            price = float(item.get("execPrice", 0.0) or 0.0)
            total_qty += qty
            gross += (price - entry) * qty if plan.is_buy else (entry - price) * qty
            total_fee += float(item.get("execFee", 0.0) or 0.0)
            exec_time = int(float(item.get("execTime", 0.0) or 0.0) / 1000.0) if item.get("execTime") else 0
            last_ts = max(last_ts, exec_time)
        plan.closed_qty = total_qty
        plan.gross_realized_pnl = gross
        plan.exit_fee = total_fee
        self._sync_fee_totals(plan)
        full_size = max(plan.entry_filled_qty, envelope.base_qty, plan.initial_volume)
        envelope.remaining_qty = max(0.0, full_size - total_qty)
        plan.realized_pnl = plan.gross_realized_pnl - plan.fees_paid
        risk_money = abs(entry - plan.sl) * max(full_size, 1e-12)
        plan.realized_r = safe_div(plan.realized_pnl, risk_money)
        if envelope.remaining_qty <= 0 and last_ts > 0:
            plan.closed_at = max(plan.closed_at, last_ts)
        self._refresh_lifecycle_analytics(plan)
        envelope.last_event_at = max(envelope.last_event_at, last_ts)
        self.state.upsert_trade_envelope(envelope)
        bot_info(
            LOGGER,
            self.config,
            "fill exit sync %s closed=%s left=%s pnl=%s r=%s",
            envelope.symbol,
            num(total_qty),
            num(envelope.remaining_qty),
            num(plan.realized_pnl),
            num(plan.realized_r, places=3),
        )
        return envelope

    def _refresh_lifecycle_analytics(self, plan: TradePlan) -> None:
        if plan.filled_at > 0 and (plan.created_at > 0 or plan.watchlist_added_at > 0):
            signal_ts = plan.watchlist_added_at or plan.created_at
            plan.signal_to_fill_delay_minutes = round(max(0, plan.filled_at - signal_ts) / 60.0, 3)
        if plan.filled_at > 0:
            end_ts = plan.closed_at or now_ts()
            plan.trade_duration_minutes = round(max(0, end_ts - plan.filled_at) / 60.0, 3)
        if plan.mfe_r > 0:
            plan.target_efficiency = max(0.0, min(2.0, safe_div(plan.realized_r, plan.mfe_r)))
        risk = abs((plan.filled_entry or plan.entry_est) - plan.sl)
        rr2 = abs(plan.tp2 - (plan.filled_entry or plan.entry_est)) / risk if risk > 0 and plan.tp2 > 0 else 0.0
        if rr2 > 0:
            plan.tp2_realistic_before_reversal = plan.tp2_realistic_before_reversal or plan.mfe_r >= rr2
        if plan.be_moved_at > 0 and plan.closed_at > 0:
            plan.be_move_helped = plan.realized_r >= 0.0 or plan.exit_path.startswith("tp")
        if "trail" in str(plan.exit_path or "").lower():
            plan.trailing_stop_improved = plan.realized_r > 0.0
        if str(plan.exit_path or "").startswith(("stop_loss", "sl")) and plan.tp1_hit_at <= 0 and not plan.entry_miss_classification:
            plan.entry_miss_classification = "entry_reached_then_invalidated"
            if plan.fvg_edge_touched and not plan.fvg_midpoint_touched:
                plan.entry_miss_classification = "entry_too_shallow"
                plan.entry_miss_suggestion = "prefer_fvg_midpoint_or_confirmation"
        plan.rr_degradation_reason = self._rr_degradation_reason(plan)
        if plan.mfe_r > 0:
            planned_rr = plan.live_rr2 or plan.planned_rr2 or rr2
            if planned_rr > 0:
                plan.management_impact_r = round(plan.realized_r - min(plan.mfe_r, planned_rr), 4)

    def _mark_exit_milestone(self, envelope: TradeEnvelope, role: str, event_ts: int) -> None:
        plan = envelope.plan
        stamp = event_ts or now_ts()
        if role == "tp1" and plan.tp1_hit_at <= 0:
            plan.tp1_hit_at = stamp
        elif role == "tp2" and plan.tp2_hit_at <= 0:
            plan.tp2_hit_at = stamp
        elif role == "sl" and plan.sl_hit_at <= 0:
            plan.sl_hit_at = stamp
        self._refresh_lifecycle_analytics(plan)
        self.state.upsert_trade_envelope(envelope)

    def _child_from_response(
        self,
        *,
        trade_key: str,
        role: str,
        symbol: str,
        side: str,
        qty: float,
        order_type: str,
        order_link_id: str,
        response: dict[str, Any],
        price: float = 0.0,
        trigger_price: float = 0.0,
    ) -> ChildOrder:
        return ChildOrder(
            trade_key=trade_key,
            role=role,
            order_link_id=order_link_id,
            symbol=symbol,
            side=side,
            qty=qty,
            order_type=order_type,
            price=price,
            trigger_price=trigger_price,
            order_id=response.get("result", {}).get("orderId", ""),
            status="placed",
            reduce_only=True,
            payload=response,
        )

    def _native_oco_order_spec(self, envelope: TradeEnvelope, spec: SymbolSpec) -> tuple[float, float, float, str] | None:
        if self._native_oco_disabled_reason:
            return None
        try:
            return self._oco_order_spec(envelope, spec)
        except RuntimeError as exc:
            if "native OCO cannot safely represent partial TP1 stage" in str(exc):
                return None
            raise

    def _maybe_disable_native_oco(self, exc: Exception) -> None:
        message = str(exc)
        if self._native_oco_disabled_reason:
            return
        if "Stop-loss trigger price should be higher than the order price" in message:
            self._native_oco_disabled_reason = message
            LOGGER.warning(
                "Disabling native OCO exit path for this runtime because the exchange rejected the attached stop-loss shape: %s",
                message,
            )

    def _oco_order_spec(self, envelope: TradeEnvelope, spec: SymbolSpec) -> tuple[float, float, float, str]:
        plan = envelope.plan
        exit_qty = self._normalized_exit_qty(envelope.remaining_qty, spec)
        if exit_qty <= 0:
            raise RuntimeError("Cannot create OCO exit without a valid quantity")
        if plan.tp1_done:
            target_role = "tp2"
            target_price = round_price(plan.tp2 if plan.tp2 > 0 else plan.tp1, spec.tick_size)
            oco_qty = exit_qty
        else:
            tp1_qty = self._tp1_exit_qty(envelope, spec, exit_qty)
            # Bybit's attached TP/SL shape uses one shared quantity, so it cannot
            # safely represent partial TP1 with a full-size stop in a single OCO.
            if abs(tp1_qty - exit_qty) > max(spec.qty_step, spec.min_order_qty) * 0.5:
                raise RuntimeError("native OCO cannot safely represent partial TP1 stage")
            target_role = "tp1"
            target_price = round_price(plan.tp1 if plan.tp1 > 0 else plan.tp2, spec.tick_size)
            oco_qty = exit_qty
        stop_price = round_price(plan.sl, spec.tick_size)
        if target_price <= 0 or stop_price <= 0:
            raise RuntimeError("Cannot create OCO exit without valid tp/sl prices")
        return oco_qty, target_price, stop_price, target_role

    def _create_oco_exit_child(
        self,
        envelope: TradeEnvelope,
        spec: SymbolSpec,
        *,
        order_spec: tuple[float, float, float, str] | None = None,
    ) -> ChildOrder:
        plan = envelope.plan
        exit_qty, target_price, stop_price, target_role = order_spec or self._oco_order_spec(envelope, spec)
        oco_link = self._next_order_link_id(envelope.trade_key, "oco")
        response = self.exchange.create_oco_exit_order(
            symbol=envelope.symbol,
            qty=exit_qty,
            tp_price=target_price,
            stop_price=stop_price,
            order_link_id=oco_link,
        )
        child = self._child_from_response(
            trade_key=envelope.trade_key,
            role="oco",
            symbol=envelope.symbol,
            side="Sell",
            qty=exit_qty,
            order_type="OCO",
            order_link_id=oco_link,
            response=response,
            price=target_price,
            trigger_price=stop_price,
        )
        child.payload = {
            **child.payload,
            "target_role": target_role,
            "protection_kind": "native_oco",
        }
        envelope.tp1_order_link_id = ""
        envelope.tp2_order_link_id = ""
        envelope.sl_order_link_id = ""
        envelope.status = "open_partial" if plan.tp1_done else "open_protected"
        envelope.last_event_at = max(envelope.last_event_at, plan.filled_at or now_ts())
        self.state.upsert_trade_envelope(envelope)
        self.state.upsert_child_order(child)
        return child

    def _upsert_child_from_exchange_order(
        self,
        envelope: TradeEnvelope,
        role: str,
        order_link_id: str,
        order: dict[str, Any],
        existing_payload: dict[str, Any] | None = None,
    ) -> ChildOrder:
        child = ChildOrder(
            trade_key=envelope.trade_key,
            role=role,
            order_link_id=order_link_id,
            symbol=envelope.symbol,
            side=order.get("side", "Sell"),
            qty=float(order.get("qty", order.get("leavesQty", 0.0)) or 0.0),
            order_type=order.get("orderType", ""),
            price=float(order.get("price", 0.0) or 0.0),
            trigger_price=float(order.get("triggerPrice", 0.0) or 0.0),
            order_id=order.get("orderId", ""),
            status=order.get("orderStatus", ""),
            reduce_only=True,
            payload={**(existing_payload or {}), **order},
        )
        self.state.upsert_child_order(child)
        return child

    def _be_requirements(self, plan: TradePlan) -> tuple[int, float]:
        profile = plan.expected_duration_class or plan.management_profile or "intraday"
        if profile.startswith("scalp"):
            return int(self.config.be_scalp_min_minutes_open), float(self.config.be_scalp_min_mfe_r)
        if profile.startswith("swing"):
            return int(self.config.be_swing_min_minutes_open), float(self.config.be_swing_min_mfe_r)
        return int(self.config.be_intraday_min_minutes_open), float(self.config.be_intraday_min_mfe_r)

    @staticmethod
    def _structure_still_valid_for_be(plan: TradePlan) -> bool:
        if plan.invalidation_severity == "terminal":
            return False
        if plan.stop_quality_category in {"broker_floor_only", "microstructure_too_tight"}:
            return False
        if plan.stop_source in {"sweep_extreme", "swing_extreme", "volatility_floor"}:
            return True
        return bool(plan.po3.manip_low > 0 or plan.po3.manip_high > 0 or plan.po3.swing_low > 0 or plan.po3.swing_high > 0)

    def _confirmed_exchange_candles(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        getter = getattr(self.exchange, "get_klines", None)
        if not callable(getter):
            return []
        try:
            candles = list(getter(symbol, interval, limit) or [])
        except Exception as exc:
            LOGGER.debug("%s post_entry_structure_klines_unavailable: %s", symbol, exc)
            return []
        confirmed = [candle for candle in candles if getattr(candle, "confirm", True)]
        return confirmed if confirmed else []

    @staticmethod
    def _internal_swing_level(candles: list[Candle], *, since_ts: int, is_buy: bool, span: int) -> tuple[float, str, int]:
        if len(candles) < span * 2 + 3:
            return 0.0, "", 0
        for idx in range(span, len(candles) - span):
            candle = candles[idx]
            if since_ts > 0 and candle.start_ts <= since_ts:
                break
            peers = [candles[pos] for pos in range(idx - span, idx + span + 1) if pos != idx]
            if is_buy:
                if all(candle.low <= peer.low for peer in peers):
                    return candle.low, "bullish_internal_swing_low", candle.start_ts
            else:
                if all(candle.high >= peer.high for peer in peers):
                    return candle.high, "bearish_internal_swing_high", candle.start_ts
        return 0.0, "", 0

    def _update_post_entry_structure(self, envelope: TradeEnvelope, spec: SymbolSpec) -> None:
        plan = envelope.plan
        candles = self._confirmed_exchange_candles(plan.symbol, plan.ltf or plan.confirm_tf or self.config.entry_tf, max(40, self.config.internal_structure_swing_span * 12))
        span = max(1, int(self.config.internal_structure_swing_span))
        level, structure_type, structure_ts = self._internal_swing_level(candles, since_ts=plan.filled_at, is_buy=plan.is_buy, span=span)
        if level <= 0:
            return
        if plan.is_buy:
            if level <= max(plan.sl, plan.filled_entry or plan.entry_est):
                return
        else:
            if (plan.sl > 0 and level >= plan.sl) or level >= (plan.filled_entry or plan.entry_est):
                return
        plan.post_entry_structure_level = level
        plan.post_entry_structure_type = structure_type
        plan.po3.ltf_structure_level = level
        plan.po3.ltf_structure_type = structure_type
        plan.po3.ltf_structure_time = structure_ts
        plan.trailing_source = plan.trailing_source or "post_entry_internal_structure"
        plan.trailing_reason = plan.trailing_reason or structure_type

    def _maybe_apply_structure_trailing(self, envelope: TradeEnvelope, spec: SymbolSpec) -> None:
        plan = envelope.plan
        if not self.config.structure_trailing_enable:
            return
        if plan.mfe_r < float(self.config.structure_trailing_min_mfe_r):
            return
        self._update_post_entry_structure(envelope, spec)
        level = plan.po3.ltf_structure_level or (plan.po3.swing_low if plan.is_buy else plan.po3.swing_high)
        if level <= 0:
            return
        plan.post_entry_structure_level = level
        plan.post_entry_structure_type = plan.po3.ltf_structure_type or ("bullish_internal_swing_low" if plan.is_buy else "bearish_internal_swing_high")
        buffer_px = max(spec.tick_size, plan.stop_buffer or spec.tick_size)
        if plan.is_buy:
            candidate = round_price(level - buffer_px, spec.tick_size)
            if candidate <= plan.sl or candidate >= (plan.filled_entry or plan.entry_est):
                return
        else:
            candidate = round_price(level + buffer_px, spec.tick_size)
            if (plan.sl > 0 and candidate >= plan.sl) or candidate <= (plan.filled_entry or plan.entry_est):
                return
        plan.sl = candidate
        plan.trailing_stop_improved = True
        plan.trailing_source = "internal_structure"
        plan.trailing_reason = plan.post_entry_structure_type or "structure_trailing"
        plan.stop_adjustment_reason = "structure_trailing"
        plan.stop_adjustment_amount = abs(candidate - level)

    def _time_stop_minutes(self, plan: TradePlan) -> int:
        profile = plan.expected_duration_class or plan.management_profile or "intraday"
        if profile.startswith("scalp"):
            return int(self.config.time_stop_scalp_minutes)
        if profile.startswith("swing"):
            return int(self.config.time_stop_swing_minutes)
        return int(self.config.time_stop_intraday_minutes)

    def _time_stop_reason(self, plan: TradePlan) -> str:
        if plan.filled_at <= 0 or plan.closed_at > 0:
            return ""
        if plan.management_fork != "fragile_time_stop":
            return ""
        minutes = self._time_stop_minutes(plan)
        if minutes <= 0:
            return ""
        open_minutes = (now_ts() - plan.filled_at) / 60.0
        if open_minutes < minutes:
            return ""
        min_mfe = max(0.0, float(self.config.time_stop_min_mfe_r))
        if plan.expected_duration_class == "swing" or plan.management_profile.startswith("swing"):
            min_mfe *= 1.5
        if plan.volatility_profile in {"high_vol", "shock_expansion"}:
            min_mfe *= 0.75
        if plan.mfe_r >= min_mfe:
            return ""
        return f"time_stop_no_progress:{plan.expected_duration_class or plan.management_profile or 'intraday'}"

    def _derivatives_trailing_payload(self, envelope: TradeEnvelope) -> tuple[float, float, str]:
        plan = envelope.plan
        plan.trailing_stop_pending = False
        if not self.config.derivatives_trailing_stop_enable:
            return 0.0, 0.0, ""
        threshold_r = max(0.0, float(self.config.derivatives_trailing_stop_r))
        if plan.mfe_r < threshold_r:
            plan.trailing_stop_pending = True
            return 0.0, 0.0, ""
        entry = plan.filled_entry or plan.entry_est
        risk = abs(entry - plan.sl)
        if risk <= 0:
            plan.trailing_stop_pending = True
            return 0.0, 0.0, ""
        trailing_distance = risk * threshold_r
        active_price = entry + risk * threshold_r if plan.is_buy else entry - risk * threshold_r
        return trailing_distance, active_price, f"mfe_reached_{threshold_r:.2f}r"

    def _set_derivatives_position_tpsl_once(self, envelope: TradeEnvelope, spec: SymbolSpec) -> dict[str, Any]:
        plan = envelope.plan
        tp_price = round_price(plan.tp2 if plan.tp2 > 0 else plan.tp1, spec.tick_size)
        sl_price = round_price(plan.sl, spec.tick_size)
        trailing_distance, active_price, trailing_reason = self._derivatives_trailing_payload(envelope)
        response = self.exchange.set_trading_stop(
            symbol=envelope.symbol,
            position_idx=plan.position_idx,
            take_profit=tp_price,
            stop_loss=sl_price,
            trailing_stop=trailing_distance,
            active_price=active_price,
        )
        plan.position_tpsl_attach_response = response
        if trailing_distance > 0:
            plan.trailing_stop_attached = True
            plan.trailing_stop_pending = False
            plan.trailing_distance = trailing_distance
            plan.trailing_active_price = active_price
            plan.trailing_stop_active_price = active_price
            plan.trailing_trigger_reason = trailing_reason
            plan.trailing_stop_attach_error = ""
        elif self.config.derivatives_trailing_stop_enable:
            plan.trailing_stop_attached = False
            plan.trailing_stop_active_price = 0.0
            plan.trailing_trigger_reason = ""
        return {
            "response": response,
            "tp": tp_price,
            "sl": sl_price,
            "trailing_stop": trailing_distance,
            "active_price": active_price,
        }

    def verify_derivatives_position_protection(self, envelope: TradeEnvelope, spec: SymbolSpec) -> dict[str, Any]:
        plan = envelope.plan
        if not self._is_derivatives():
            return {"verified": True, "reason": "spot_mode"}
        if not self.config.derivatives_enable_position_tpsl:
            return {"verified": True, "reason": "position_tpsl_disabled"}
        if not self.config.derivatives_verify_tpsl_after_attach:
            return {"verified": True, "reason": "verification_disabled"}
        if self.config.dry_run:
            return {"verified": True, "dry_run": True}
        rows = self._live_derivatives_positions(envelope.symbol)
        position: dict[str, Any] | None = None
        for row in rows:
            if self._position_row_size(row) <= 0:
                continue
            row_idx = int(float(row.get("positionIdx", 0) or 0))
            if row_idx == int(plan.position_idx):
                position = row
                break
        if position is None:
            return {"verified": False, "error": "position_not_found"}
        position_idx_ok = int(float(position.get("positionIdx", 0) or 0)) == int(plan.position_idx)
        tp_value = float(position.get("takeProfit", 0.0) or 0.0)
        sl_value = float(position.get("stopLoss", 0.0) or 0.0)
        tp_trigger = str(position.get("tpTriggerBy", self.config.derivatives_tp_trigger_by) or "")
        sl_trigger = str(position.get("slTriggerBy", self.config.derivatives_sl_trigger_by) or "")
        open_orders = self._exchange_orders("get_open_orders", envelope.symbol)
        fallback_tp = any(
            str(order.get("reduceOnly", "")).lower() == "true"
            and str(order.get("side", "") or "").lower() == self._exit_side(plan).lower()
            and str(order.get("orderType", "") or "").lower() == "limit"
            for order in open_orders
        )
        fallback_sl = any(
            str(order.get("reduceOnly", "")).lower() == "true"
            and (
                float(order.get("triggerPrice", 0.0) or 0.0) > 0
                or "stop" in str(order.get("orderType", "") or "").lower()
            )
            for order in open_orders
        )
        tp_ok = tp_value > 0 or fallback_tp
        sl_ok = sl_value > 0 or fallback_sl
        trigger_ok = True
        if tp_value > 0 and tp_trigger and tp_trigger != self.config.derivatives_tp_trigger_by:
            trigger_ok = False
        if sl_value > 0 and sl_trigger and sl_trigger != self.config.derivatives_sl_trigger_by:
            trigger_ok = False
        verified = bool(position_idx_ok and tp_ok and sl_ok and trigger_ok)
        return {
            "verified": verified,
            "position_exists": True,
            "position_idx_ok": position_idx_ok,
            "tp_ok": tp_ok,
            "sl_ok": sl_ok,
            "trigger_ok": trigger_ok,
            "tp_trigger_by": tp_trigger,
            "sl_trigger_by": sl_trigger,
            "expected_tp_trigger_by": self.config.derivatives_tp_trigger_by,
            "expected_sl_trigger_by": self.config.derivatives_sl_trigger_by,
        }

    def _create_derivatives_reduce_only_fallbacks(self, envelope: TradeEnvelope, spec: SymbolSpec) -> list[ChildOrder]:
        plan = envelope.plan
        exit_qty = self._repair_reduce_only_qty(envelope, spec, envelope.remaining_qty, role="tpsl_fallback")
        if exit_qty <= 0:
            return []
        exit_side = self._exit_side(plan)
        children: list[ChildOrder] = []
        if not envelope.sl_order_link_id:
            sl_link = self._next_order_link_id(envelope.trade_key, "sl")
            sl_resp = self.exchange.create_stop_loss_order(
                symbol=envelope.symbol,
                side=exit_side,
                qty=exit_qty,
                trigger_price=round_price(plan.sl, spec.tick_size),
                order_link_id=sl_link,
                position_idx=plan.position_idx,
                trigger_by=self.config.derivatives_sl_trigger_by,
                reduce_only=True,
                close_on_trigger=self.config.derivatives_close_on_trigger,
            )
            child = self._child_from_response(
                trade_key=envelope.trade_key,
                role="sl",
                symbol=envelope.symbol,
                side=exit_side,
                qty=exit_qty,
                order_type="StopOrder",
                order_link_id=sl_link,
                response=sl_resp,
                trigger_price=round_price(plan.sl, spec.tick_size),
            )
            child.payload = {**child.payload, "fallback": "position_tpsl_verify_failed", "positionIdx": plan.position_idx}
            children.append(child)
            envelope.sl_order_link_id = sl_link
        target_role = "tp2" if plan.tp1_done else "tp1"
        target_link_attr = "tp2_order_link_id" if target_role == "tp2" else "tp1_order_link_id"
        if not getattr(envelope, target_link_attr):
            target_qty = exit_qty if plan.tp1_done else self._tp1_exit_qty(envelope, spec, exit_qty)
            target_qty = self._repair_reduce_only_qty(envelope, spec, target_qty, role=f"{target_role}_fallback")
            if target_qty > 0:
                tp_link = self._next_order_link_id(envelope.trade_key, target_role)
                tp_resp = self.exchange.create_take_profit_limit(
                    symbol=envelope.symbol,
                    side=exit_side,
                    qty=target_qty,
                    price=round_price(plan.tp2 if plan.tp1_done else plan.tp1, spec.tick_size),
                    order_link_id=tp_link,
                    position_idx=plan.position_idx,
                    reduce_only=True,
                )
                child = self._child_from_response(
                    trade_key=envelope.trade_key,
                    role=target_role,
                    symbol=envelope.symbol,
                    side=exit_side,
                    qty=target_qty,
                    order_type="Limit",
                    order_link_id=tp_link,
                    response=tp_resp,
                    price=round_price(plan.tp2 if plan.tp1_done else plan.tp1, spec.tick_size),
                )
                child.payload = {**child.payload, "fallback": "position_tpsl_verify_failed", "positionIdx": plan.position_idx}
                children.append(child)
                setattr(envelope, target_link_attr, tp_link)
        for child in children:
            child.reduce_only = True
            self.state.upsert_child_order(child)
        if children:
            plan.position_tpsl_fallback_used = True
            envelope.status = "protecting_position"
            self.state.upsert_trade_envelope(envelope)
        return children

    def _attach_derivatives_position_tpsl(self, envelope: TradeEnvelope, spec: SymbolSpec) -> bool:
        plan = envelope.plan
        self._apply_product_fields(plan)
        if not self.config.derivatives_enable_position_tpsl:
            plan.position_tpsl_attached = False
            plan.position_tpsl_attach_error = "position_tpsl_disabled"
            return False
        if self.config.derivatives_tpsl_mode != "Full":
            plan.position_tpsl_attached = False
            plan.position_tpsl_verified = False
            plan.position_tpsl_attach_time = now_ts()
            plan.position_tpsl_attach_error = "derivatives_partial_tpsl_not_supported"
            self._mark_block(plan, "derivatives_partial_tpsl_not_supported")
            self.state.upsert_trade_envelope(envelope)
            return False
        try:
            attach = self._set_derivatives_position_tpsl_once(envelope, spec)
            plan.position_tpsl_attached = True
            plan.position_tpsl_attach_time = now_ts()
            plan.position_tpsl_attach_error = ""
            plan.reduce_only_exit_plan = {
                "position_tpsl": True,
                "tpsl_mode": self.config.derivatives_tpsl_mode,
                "tp": attach["tp"],
                "sl": attach["sl"],
                "position_idx": plan.position_idx,
                "response": attach["response"],
            }
            verification = self.verify_derivatives_position_protection(envelope, spec)
            plan.position_tpsl_verified = bool(verification.get("verified"))
            plan.position_tpsl_verify_error = "" if plan.position_tpsl_verified else str(verification.get("error") or verification)
            retries = max(0, int(self.config.derivatives_tpsl_attach_retries))
            while not plan.position_tpsl_verified and plan.position_tpsl_attach_retry_count < retries:
                plan.position_tpsl_attach_retry_count += 1
                attach = self._set_derivatives_position_tpsl_once(envelope, spec)
                plan.reduce_only_exit_plan["retry_response"] = attach["response"]
                verification = self.verify_derivatives_position_protection(envelope, spec)
                plan.position_tpsl_verified = bool(verification.get("verified"))
                plan.position_tpsl_verify_error = "" if plan.position_tpsl_verified else str(verification.get("error") or verification)
            if not plan.position_tpsl_verified:
                fallback_children = self._create_derivatives_reduce_only_fallbacks(envelope, spec)
                if fallback_children:
                    plan.position_tpsl_fallback_used = True
                    plan.position_tpsl_verify_error = plan.position_tpsl_verify_error or "position_tpsl_verify_failed_fallback_used"
                    self.state.upsert_trade_envelope(envelope)
                    return True
                if self.config.derivatives_flatten_on_protection_failure:
                    plan.position_tpsl_attach_error = plan.position_tpsl_verify_error or "position_tpsl_verify_failed"
                    envelope.status = "protection_failed"
                    self.state.upsert_trade_envelope(envelope)
                    self.flatten_envelope(envelope, spec, "position_protection_failed")
                    return False
                envelope.status = "protection_failed"
                self.state.upsert_trade_envelope(envelope)
                return False
            return True
        except Exception as exc:
            plan.position_tpsl_attached = False
            plan.position_tpsl_attach_time = now_ts()
            plan.position_tpsl_attach_error = str(exc)
            plan.trailing_stop_attach_error = str(exc) if self.config.derivatives_trailing_stop_enable else ""
            envelope.status = "protection_failed"
            self.state.upsert_trade_envelope(envelope)
            LOGGER.exception("%s derivatives position TP/SL attach failed", envelope.trade_key)
            try:
                fallback_children = self._create_derivatives_reduce_only_fallbacks(envelope, spec)
                if fallback_children:
                    plan.position_tpsl_fallback_used = True
                    plan.position_tpsl_verify_error = "position_tpsl_attach_failed_fallback_used"
                    self.state.upsert_trade_envelope(envelope)
                    return True
            except Exception as fallback_exc:
                plan.position_tpsl_verify_error = f"fallback_failed:{fallback_exc}"
                self.state.upsert_trade_envelope(envelope)
            if self.config.derivatives_flatten_on_protection_failure:
                self.flatten_envelope(envelope, spec, "position_protection_failed")
            return False

    def _ensure_derivatives_exit_graph(self, envelope: TradeEnvelope, spec: SymbolSpec, *, replace_existing: bool = False) -> list[ChildOrder]:
        plan = envelope.plan
        self._apply_product_fields(plan)
        if envelope.remaining_qty <= 0:
            return []
        if replace_existing:
            self.cancel_child_orders(envelope, roles={"tp1", "tp2", "sl", "oco"})
            for child in self.state.load_child_orders(envelope.trade_key):
                if child.role in {"tp1", "tp2", "sl", "oco"}:
                    self.state.delete_child_order(child.order_link_id)
            envelope.tp1_order_link_id = ""
            envelope.tp2_order_link_id = ""
            envelope.sl_order_link_id = ""

        existing = [
            child
            for child in self.state.load_child_orders(envelope.trade_key)
            if child.role in {"tp1", "tp2", "sl"} and child.status.lower() not in {"filled", "cancelled", "rejected", "deactivated"}
        ]
        active_roles = {child.role for child in existing}
        exit_qty = self._normalized_exit_qty(envelope.remaining_qty, spec)
        if exit_qty <= 0:
            return existing
        if self._is_derivatives():
            exit_qty = self._repair_reduce_only_qty(envelope, spec, exit_qty, role="exit_graph")
            if exit_qty <= 0:
                return existing
        exit_side = self._exit_side(plan)
        children: list[ChildOrder] = []
        if self.config.derivatives_enable_position_tpsl:
            if not plan.tp1_done and self.config.tp1_partial_pct > 0 and "tp1" not in active_roles:
                tp1_qty = self._tp1_exit_qty(envelope, spec, exit_qty)
                tp1_qty = self._repair_reduce_only_qty(envelope, spec, tp1_qty, role="tp1")
                if tp1_qty > 0 and tp1_qty < exit_qty:
                    tp1_link = self._next_order_link_id(envelope.trade_key, "tp1")
                    tp1_resp = self.exchange.create_take_profit_limit(
                        symbol=envelope.symbol,
                        side=exit_side,
                        qty=tp1_qty,
                        price=round_price(plan.tp1, spec.tick_size),
                        order_link_id=tp1_link,
                        position_idx=plan.position_idx,
                        reduce_only=True,
                    )
                    child = self._child_from_response(
                        trade_key=envelope.trade_key,
                        role="tp1",
                        symbol=envelope.symbol,
                        side=exit_side,
                        qty=tp1_qty,
                        order_type="Limit",
                        order_link_id=tp1_link,
                        response=tp1_resp,
                        price=round_price(plan.tp1, spec.tick_size),
                    )
                    children.append(child)
                    envelope.tp1_order_link_id = tp1_link
            attached = self._attach_derivatives_position_tpsl(envelope, spec)
            if not attached and plan.position_tpsl_attach_error == "derivatives_partial_tpsl_not_supported":
                fallback_children = self._create_derivatives_reduce_only_fallbacks(envelope, spec)
                children.extend(fallback_children)
            envelope.status = "protecting_position" if plan.position_tpsl_attached else "protection_failed"
            if plan.position_tpsl_fallback_used:
                envelope.status = "protecting_position"
        else:
            if plan.tp1_done:
                required_roles = {"sl", "tp2"}
            else:
                required_roles = {"sl", "tp1"}
            if required_roles.issubset(active_roles):
                return existing
            if "sl" not in active_roles:
                sl_link = self._next_order_link_id(envelope.trade_key, "sl")
                sl_qty = self._repair_reduce_only_qty(envelope, spec, exit_qty, role="sl")
                if sl_qty <= 0:
                    self.state.upsert_trade_envelope(envelope)
                    return existing
                sl_resp = self.exchange.create_stop_loss_order(
                    symbol=envelope.symbol,
                    side=exit_side,
                    qty=sl_qty,
                    trigger_price=round_price(plan.sl, spec.tick_size),
                    order_link_id=sl_link,
                    position_idx=plan.position_idx,
                    trigger_by=self.config.derivatives_sl_trigger_by,
                    reduce_only=True,
                    close_on_trigger=self.config.derivatives_close_on_trigger,
                )
                children.append(
                    self._child_from_response(
                        trade_key=envelope.trade_key,
                        role="sl",
                        symbol=envelope.symbol,
                        side=exit_side,
                        qty=sl_qty,
                        order_type="StopOrder",
                        order_link_id=sl_link,
                        response=sl_resp,
                        trigger_price=round_price(plan.sl, spec.tick_size),
                    )
                )
                envelope.sl_order_link_id = sl_link
            target_role = "tp2" if plan.tp1_done else "tp1"
            if target_role not in active_roles:
                target_price = round_price(plan.tp2 if plan.tp1_done else plan.tp1, spec.tick_size)
                target_qty = exit_qty if plan.tp1_done else self._tp1_exit_qty(envelope, spec, exit_qty)
                target_qty = self._repair_reduce_only_qty(envelope, spec, target_qty, role=target_role)
                if target_qty <= 0:
                    self.state.upsert_trade_envelope(envelope)
                    return existing
                tp_link = self._next_order_link_id(envelope.trade_key, target_role)
                tp_resp = self.exchange.create_take_profit_limit(
                    symbol=envelope.symbol,
                    side=exit_side,
                    qty=target_qty,
                    price=target_price,
                    order_link_id=tp_link,
                    position_idx=plan.position_idx,
                    reduce_only=True,
                )
                children.append(
                    self._child_from_response(
                        trade_key=envelope.trade_key,
                        role=target_role,
                        symbol=envelope.symbol,
                        side=exit_side,
                        qty=target_qty,
                        order_type="Limit",
                        order_link_id=tp_link,
                        response=tp_resp,
                        price=target_price,
                    )
                )
                if target_role == "tp1":
                    envelope.tp1_order_link_id = tp_link
                else:
                    envelope.tp2_order_link_id = tp_link
            envelope.status = "partial_reduced" if plan.tp1_done else "protecting_position"
        envelope.last_event_at = max(envelope.last_event_at, plan.filled_at or now_ts())
        self.state.upsert_trade_envelope(envelope)
        for child in children:
            child.reduce_only = True
            child.payload = {**(child.payload or {}), "product_mode": "derivatives", "positionIdx": plan.position_idx}
            self.state.upsert_child_order(child)
        return self.state.load_child_orders(envelope.trade_key)

    def ensure_exit_graph(self, envelope: TradeEnvelope, spec: SymbolSpec, *, replace_existing: bool = False) -> list[ChildOrder]:
        if envelope.remaining_qty <= 0:
            return []
        if self._is_derivatives():
            try:
                return self._ensure_derivatives_exit_graph(envelope, spec, replace_existing=replace_existing)
            except Exception as exc:
                if self._is_zero_position_reduce_only_error(exc):
                    envelope.remaining_qty = 0.0
                    self._close_missing_derivatives_position(envelope, f"zero_position_exit_graph:{replace_existing}")
                    return []
                raise
        if self._spot_entry_tpsl_attached(envelope):
            envelope.status = "open_exchange_protected"
            envelope.notes = "entry_order_attached_spot_tpsl"
            envelope.last_event_at = max(envelope.last_event_at, envelope.plan.filled_at or now_ts())
            self.state.upsert_trade_envelope(envelope)
            return self.state.load_child_orders(envelope.trade_key)
        if replace_existing:
            self.cancel_child_orders(envelope, roles={"tp1", "tp2", "sl", "oco"})
            for child in self.state.load_child_orders(envelope.trade_key):
                if child.role in {"tp1", "tp2", "sl", "oco"}:
                    self.state.delete_child_order(child.order_link_id)
            envelope.tp1_order_link_id = ""
            envelope.tp2_order_link_id = ""
            envelope.sl_order_link_id = ""

        existing = [
            child
            for child in self.state.load_child_orders(envelope.trade_key)
            if child.role in {"tp1", "tp2", "sl", "oco"} and child.status.lower() not in {"filled", "cancelled", "rejected", "deactivated"}
        ]
        active_roles = {child.role for child in existing}
        plan = envelope.plan
        if plan.fvg.invalidated and plan.stop_source in {"sweep_extreme", "swing_extreme", "volatility_floor"}:
            plan.setup_invalid_trade_valid = True
        time_stop_reason = self._time_stop_reason(plan)
        if time_stop_reason:
            plan.time_stop_reason = time_stop_reason
            self.flatten_envelope(envelope, spec, time_stop_reason)
            return []
        if "oco" in active_roles:
            return existing
        required_split_roles = {"sl", "tp2"} if envelope.plan.tp1_done else {"sl", "tp1"}
        if required_split_roles.issubset(active_roles):
            return existing
        self._maybe_apply_structure_trailing(envelope, spec)
        children: list[ChildOrder] = []
        exit_qty = self._normalized_exit_qty(envelope.remaining_qty, spec)
        if exit_qty <= 0:
            return existing
        dust_reason = self._dust_remainder_reason(envelope, spec, qty=exit_qty)
        if dust_reason:
            self._close_dust_remainder(envelope, spec, reason=dust_reason)
            return []
        value_block_reason = self._exit_graph_value_block_reason(envelope, spec, exit_qty)
        if value_block_reason:
            LOGGER.warning(
                "%s exit graph cannot satisfy Bybit minimum order value (%s); flattening instead of leaving an unprotected position",
                envelope.trade_key,
                value_block_reason,
            )
            self.flatten_envelope(envelope, spec, value_block_reason)
            return []

        oco_spec = self._native_oco_order_spec(envelope, spec)
        if oco_spec is not None:
            try:
                self._create_oco_exit_child(envelope, spec, order_spec=oco_spec)
                return self.state.load_child_orders(envelope.trade_key)
            except Exception as exc:
                self._maybe_disable_native_oco(exc)
                LOGGER.exception("Native OCO protection failed for %s; trying split exit graph fallback", envelope.trade_key)
                self.cancel_child_orders(envelope, roles={"tp1", "tp2", "sl", "oco"})
                for child in self.state.load_child_orders(envelope.trade_key):
                    if child.role in {"tp1", "tp2", "sl", "oco"}:
                        self.state.delete_child_order(child.order_link_id)
                envelope.tp1_order_link_id = ""
                envelope.tp2_order_link_id = ""
                envelope.sl_order_link_id = ""

        try:
            if plan.tp1_done:
                if "sl" not in active_roles:
                    sl_link = self._next_order_link_id(envelope.trade_key, "sl2")
                    sl_resp = self.exchange.create_stop_loss_order(
                        symbol=envelope.symbol,
                        qty=exit_qty,
                        trigger_price=round_price(plan.sl, spec.tick_size),
                        order_link_id=sl_link,
                    )
                    child = self._child_from_response(
                        trade_key=envelope.trade_key,
                        role="sl",
                        symbol=envelope.symbol,
                        side="Sell",
                        qty=exit_qty,
                        order_type="StopOrder",
                        order_link_id=sl_link,
                        response=sl_resp,
                        trigger_price=round_price(plan.sl, spec.tick_size),
                    )
                    children.append(child)
                    envelope.sl_order_link_id = sl_link
                if "tp2" not in active_roles:
                    tp2_link = self._next_order_link_id(envelope.trade_key, "tp2")
                    tp2_resp = self.exchange.create_take_profit_limit(
                        symbol=envelope.symbol,
                        qty=exit_qty,
                        price=round_price(plan.tp2, spec.tick_size),
                        order_link_id=tp2_link,
                    )
                    child = self._child_from_response(
                        trade_key=envelope.trade_key,
                        role="tp2",
                        symbol=envelope.symbol,
                        side="Sell",
                        qty=exit_qty,
                        order_type="Limit",
                        order_link_id=tp2_link,
                        response=tp2_resp,
                        price=round_price(plan.tp2, spec.tick_size),
                    )
                    children.append(child)
                    envelope.tp2_order_link_id = tp2_link
                envelope.status = "open_partial"
            else:
                tp1_qty = self._tp1_exit_qty(envelope, spec, exit_qty)
                if "tp1" not in active_roles:
                    tp1_link = self._next_order_link_id(envelope.trade_key, "tp1")
                    tp1_resp = self.exchange.create_take_profit_limit(
                        symbol=envelope.symbol,
                        qty=tp1_qty,
                        price=round_price(plan.tp1, spec.tick_size),
                        order_link_id=tp1_link,
                    )
                    child = self._child_from_response(
                        trade_key=envelope.trade_key,
                        role="tp1",
                        symbol=envelope.symbol,
                        side="Sell",
                        qty=tp1_qty,
                        order_type="Limit",
                        order_link_id=tp1_link,
                        response=tp1_resp,
                        price=round_price(plan.tp1, spec.tick_size),
                    )
                    children.append(child)
                    envelope.tp1_order_link_id = tp1_link
                if "sl" not in active_roles:
                    sl_link = self._next_order_link_id(envelope.trade_key, "sl")
                    sl_resp = self.exchange.create_stop_loss_order(
                        symbol=envelope.symbol,
                        qty=exit_qty,
                        trigger_price=round_price(plan.sl, spec.tick_size),
                        order_link_id=sl_link,
                    )
                    child = self._child_from_response(
                        trade_key=envelope.trade_key,
                        role="sl",
                        symbol=envelope.symbol,
                        side="Sell",
                        qty=exit_qty,
                        order_type="StopOrder",
                        order_link_id=sl_link,
                        response=sl_resp,
                        trigger_price=round_price(plan.sl, spec.tick_size),
                    )
                    children.append(child)
                    envelope.sl_order_link_id = sl_link
                envelope.status = "open_protected"
        except Exception as exc:
            if not plan.tp1_done and "Sell order price cannot be lower than" in str(exc):
                LOGGER.warning("TP1 for %s is already through market; promoting protection to tp2/sl", envelope.trade_key)
                plan.tp1_done = True
                envelope.tp1_order_link_id = ""
                return self.ensure_exit_graph(envelope, spec, replace_existing=True)
            if self._is_order_value_lower_limit_error(exc):
                LOGGER.warning(
                    "%s exit order rejected by Bybit minimum order value guard; flattening instead of leaving an unprotected position: %s",
                    envelope.trade_key,
                    exc,
                )
                self.flatten_envelope(envelope, spec, "exit_order_value_below_minimum")
                return []
            raise

        envelope.last_event_at = max(envelope.last_event_at, plan.filled_at or now_ts())
        self.state.upsert_trade_envelope(envelope)
        for child in children:
            self.state.upsert_child_order(child)
        return self.state.load_child_orders(envelope.trade_key)

    def create_exit_graph(self, envelope: TradeEnvelope, spec: SymbolSpec, fill_price: float, fill_qty: float, fee: float = 0.0, fill_ts: int = 0) -> list[ChildOrder]:
        prior_filled = envelope.plan.entry_filled_qty
        self.record_entry_fill(envelope, fill_price, fill_qty, fee=fee, fill_ts=fill_ts)
        existing = self.state.load_child_orders(envelope.trade_key)
        should_replace = any(child.role in {"tp1", "tp2", "sl", "oco"} for child in existing) and envelope.plan.entry_filled_qty > prior_filled
        return self.ensure_exit_graph(envelope, spec, replace_existing=should_replace)

    def restore_exit_graph(self, envelope: TradeEnvelope, spec: SymbolSpec) -> list[ChildOrder]:
        return self.ensure_exit_graph(envelope, spec, replace_existing=False)

    def handle_tp1_fill(self, envelope: TradeEnvelope, spec: SymbolSpec, remaining_qty: float) -> None:
        self.cancel_child_orders(envelope, roles={"sl", "oco"})
        for child in self.state.load_child_orders(envelope.trade_key):
            if child.role in {"tp1", "sl", "oco"}:
                self.state.delete_child_order(child.order_link_id)
        envelope.remaining_qty = remaining_qty
        envelope.plan.tp1_done = True
        if envelope.plan.tp1_hit_at <= 0:
            envelope.plan.tp1_hit_at = now_ts()
        envelope.tp1_order_link_id = ""
        envelope.tp2_order_link_id = ""
        envelope.sl_order_link_id = ""
        if self.config.be_enable and self.config.be_on_tp1:
            minutes_open = (now_ts() - envelope.plan.filled_at) / 60.0 if envelope.plan.filled_at > 0 else 0.0
            min_minutes, min_mfe_r = self._be_requirements(envelope.plan)
            if (
                minutes_open >= max(0, min_minutes)
                and envelope.plan.mfe_r >= min_mfe_r
                and self._structure_still_valid_for_be(envelope.plan)
            ):
                offset = spec.tick_size * float(self.config.be_offset_ticks)
                be_price = envelope.plan.filled_entry + offset if envelope.plan.is_buy else envelope.plan.filled_entry - offset
                envelope.plan.sl = round_price(be_price, spec.tick_size)
                envelope.plan.be_moved_at = now_ts()
                envelope.plan.be_trigger_reason = f"tp1_fill_time_and_mfe_gate:min_minutes={min_minutes}:min_mfe_r={min_mfe_r}"
                envelope.plan.be_block_reason = ""
            else:
                blocks = []
                if minutes_open < max(0, min_minutes):
                    blocks.append("minutes_open_below_min")
                if envelope.plan.mfe_r < min_mfe_r:
                    blocks.append("mfe_below_min")
                if not self._structure_still_valid_for_be(envelope.plan):
                    blocks.append("structure_not_valid")
                envelope.plan.be_block_reason = ",".join(blocks) or "be_gate_failed"
        elif self.config.be_enable:
            envelope.plan.be_block_reason = "be_on_tp1_disabled"
        self.ensure_exit_graph(envelope, spec, replace_existing=True)

    def cancel_child_orders(self, envelope: TradeEnvelope, roles: set[str] | None = None) -> None:
        children = self.state.load_child_orders(envelope.trade_key)
        for child in children:
            if roles is not None and child.role not in roles:
                continue
            try:
                self.exchange.cancel_order(child.symbol, order_id=child.order_id, order_link_id=child.order_link_id)
            except Exception as exc:
                if self._is_missing_order_error(exc):
                    LOGGER.debug("Child order %s is already absent on exchange; skipping cancel", child.order_link_id)
                    continue
                LOGGER.exception("Failed to cancel child order %s", child.order_link_id)

    def reduce_envelope(self, envelope: TradeEnvelope, spec: SymbolSpec, reduction_qty: float, reason: str, strike: int) -> ChildOrder | None:
        if envelope.remaining_qty <= 0:
            return None
        reduction_qty = floor_notional_qty(reduction_qty, spec.qty_step or spec.base_precision or spec.min_order_qty, spec.min_order_qty, envelope.remaining_qty)
        if reduction_qty <= 0:
            return None
        if envelope.remaining_qty - reduction_qty < spec.min_order_qty:
            self.flatten_envelope(envelope, spec, reason)
            return None
        self.cancel_child_orders(envelope, roles={"tp1", "tp2", "sl", "oco"})
        for child in self.state.load_child_orders(envelope.trade_key):
            if child.role in {"tp1", "tp2", "sl", "oco"}:
                self.state.delete_child_order(child.order_link_id)
        envelope.tp1_order_link_id = ""
        envelope.tp2_order_link_id = ""
        envelope.sl_order_link_id = ""
        penalty_order = self._submit_guarded_market_flatten(
            envelope,
            spec,
            reduction_qty,
            link_role=f"penalty{max(1, strike)}",
            reason=reason,
        )
        if penalty_order is None:
            if self._is_derivatives() and (envelope.remaining_qty <= 0 or envelope.status == "closed"):
                return None
            self._restore_exit_graph_after_failed_market_exit(envelope, spec, context="penalty reduction")
            return None
        penalty_link, executed_qty, penalty_resp = penalty_order
        child = self._child_from_response(
            trade_key=envelope.trade_key,
            role="penalty",
            symbol=envelope.symbol,
            side=self._exit_side(envelope.plan),
            qty=executed_qty,
            order_type="Market",
            order_link_id=penalty_link,
            response=penalty_resp,
        )
        envelope.status = "tp1_reduce_pending" if self._is_derivatives() else "reducing"
        envelope.notes = reason
        envelope.last_event_at = now_ts()
        self.state.upsert_trade_envelope(envelope)
        self.state.upsert_child_order(child)
        return child

    def flatten_envelope(self, envelope: TradeEnvelope, spec: SymbolSpec, reason: str) -> None:
        if envelope.remaining_qty <= 0:
            return
        active_flatten = next((child for child in self.state.load_child_orders(envelope.trade_key) if child.role == "flatten"), None)
        if active_flatten is not None:
            return
        self.cancel_child_orders(envelope)
        flatten_order = self._submit_guarded_market_flatten(
            envelope,
            spec,
            envelope.remaining_qty,
            link_role="flatten",
            reason=reason,
        )
        if flatten_order is None:
            if self._is_derivatives() and (envelope.remaining_qty <= 0 or envelope.status == "closed"):
                return
            self._restore_exit_graph_after_failed_market_exit(envelope, spec, context="flatten")
            return
        flatten_link, flatten_qty, flatten_resp = flatten_order
        self.state.upsert_child_order(
            self._child_from_response(
                trade_key=envelope.trade_key,
                role="flatten",
                symbol=envelope.symbol,
                side=self._exit_side(envelope.plan),
                qty=flatten_qty,
                order_type="Market",
                order_link_id=flatten_link,
                response=flatten_resp,
            )
        )
        envelope.status = "closing" if self._is_derivatives() else "flattening"
        envelope.notes = reason
        envelope.last_event_at = now_ts()
        self.state.upsert_trade_envelope(envelope)

    def _build_trade_result_payload(self, envelope: TradeEnvelope, reason: str) -> dict[str, Any]:
        plan = envelope.plan
        risk_money = self._trade_risk_money(envelope)
        reference_entry = plan.planned_entry or plan.entry_est or plan.filled_entry
        fill_slippage_pct = plan.fill_slippage / reference_entry if reference_entry > 0 else 0.0
        outcome_label = "won" if plan.realized_r > 0 or plan.realized_pnl > 0 else ("lost" if plan.realized_r < 0 or plan.realized_pnl < 0 else "flat")
        if plan.subtype_suppression_shadow_action and not plan.subtype_suppression_shadow_outcome:
            plan.subtype_suppression_shadow_outcome = outcome_label
        if plan.ai.rejection_codes and not plan.ai_veto_shadow_outcome:
            plan.ai_veto_shadow_outcome = outcome_label
        if plan.vision_invalid and not plan.vision_veto_shadow_outcome:
            plan.vision_veto_shadow_outcome = outcome_label
        concept_summary = {
            "po3_created_context": bool(plan.po3.has_sweep or plan.source_t_sweep or plan.po3.po3_type),
            "fvg_refined_entry": bool(plan.fvg.t_form or plan.fvg_id),
            "structural_stop_defined_invalidation": plan.stop_source in {"fvg_edge", "sweep_extreme", "swing_extreme", "volatility_floor", "breaker_invalidation"} or plan.stop_model in {"fvg_edge", "structural_sweep", "structural_swing"},
            "liquidity_defined_target": bool(plan.target_ladder_attempts or plan.po3.target_ladder or plan.target_object),
            "regime_filtered_market": bool(plan.volatility_profile or plan.market_regime or plan.atr_pct),
            "ai_audited_narrative": bool(plan.ai_decision_source or plan.ai.source),
            "risk_engine_sized_position": bool(plan.initial_volume > 0 or plan.risk_multiplier_components),
            "analytics_recorded_outcome": True,
        }
        if self._is_derivatives():
            concept_summary.update(
                {
                    "derivatives_position_side_valid": plan.position_side in {"Long", "Short"},
                    "derivatives_reduce_only_exits_valid": True,
                    "derivatives_liquidation_guard_passed": plan.liquidation_distance_r >= self.config.derivatives_min_liquidation_distance_r,
                    "derivatives_tpsl_protected_or_skipped": bool(plan.position_tpsl_verified or plan.position_tpsl_fallback_used or plan.position_tpsl_attached or not self.config.derivatives_enable_position_tpsl),
                    "derivatives_anti_flip_guard_passed": bool(plan.anti_flip_guard_ok and "anti_flip_guard_blocked" not in plan.deterministic_block_codes),
                }
            )
        else:
            concept_summary.update(
                {
                    "spot_no_short_execution": bool(plan.is_buy),
                    "spot_inventory_valid": True,
                    "spot_exits_do_not_exceed_holdings": envelope.remaining_qty >= 0,
                }
            )
        plan.concept_integrity_summary = concept_summary
        plan.concept_integrity_summary_text = "; ".join(key.replace("_", " ") for key, ok in concept_summary.items() if ok)
        runtime_mode = "backtest" if getattr(self.exchange, "is_historical_replay", False) else "live"
        close_wallet: dict[str, Any] = {}
        try:
            close_wallet = self.exchange.get_wallet_snapshot()
        except Exception:
            close_wallet = {}
        balance_after = float(close_wallet.get("wallet_balance", 0.0) or 0.0) if close_wallet else 0.0
        equity_after = float(close_wallet.get("equity", balance_after) or balance_after) if close_wallet else 0.0
        balance_before = balance_after - plan.realized_pnl if balance_after > 0 else 0.0
        balance_change_pct = (plan.realized_pnl / balance_before * 100.0) if balance_before else 0.0
        payload = {
            "trade_key": envelope.trade_key,
            "symbol": envelope.symbol,
            "runtime_mode": runtime_mode,
            "is_backtest": runtime_mode == "backtest",
            "magic_number": plan.magic_number or envelope.magic_number,
            "reason": reason,
            "exit_path": reason,
            "intent": envelope.intent,
            "is_buy": plan.is_buy,
            "product_mode": plan.product_mode or self.config.product_mode.value,
            "product_category": plan.product_category or self.config.product_category(),
            "order_intent": plan.order_intent,
            "position_side": plan.position_side,
            "position_idx": plan.position_idx,
            "leverage": plan.leverage,
            "leverage_retry_attempts": plan.leverage_retry_attempts,
            "leverage_retry_final": plan.leverage_retry_final,
            "leverage_retry_error": plan.leverage_retry_error,
            "leverage_retry_history": list(plan.leverage_retry_history),
            "margin_mode": plan.margin_mode,
            "risk_model_used": plan.risk_model_used,
            "position_value": plan.notional_value,
            "initial_margin": plan.margin_required,
            "maintenance_margin": plan.maintenance_margin,
            "liquidation_price": plan.liquidation_price_est,
            "liquidation_distance_r": plan.liquidation_distance_r,
            "funding_paid": max(0.0, -float(plan.funding_risk_score or 0.0)),
            "funding_received": max(0.0, float(plan.funding_risk_score or 0.0)),
            "funding_net": 0.0,
            "funding_rate": plan.funding_rate,
            "next_funding_time": plan.next_funding_time,
            "minutes_to_funding": plan.minutes_to_funding,
            "mark_price_entry": plan.mark_price_at_signal,
            "mark_price_exit": 0.0,
            "index_price_entry": plan.index_price_at_signal,
            "index_price_exit": 0.0,
            "mark_last_deviation_pct": plan.mark_last_deviation_pct,
            "tp_sl_mode": plan.tp_sl_mode,
            "tp_trigger_by": plan.tp_trigger_by,
            "sl_trigger_by": plan.sl_trigger_by,
            "reduce_only_exit_ok": True,
            "anti_flip_guard_ok": bool(plan.anti_flip_guard_ok and "anti_flip_guard_blocked" not in plan.deterministic_block_codes),
            "anti_flip_guard_reason": plan.anti_flip_guard_reason,
            "reversal_two_step_required": plan.reversal_two_step_required,
            "position_tpsl_attached": plan.position_tpsl_attached,
            "position_tpsl_attach_time": plan.position_tpsl_attach_time,
            "position_tpsl_attach_error": plan.position_tpsl_attach_error,
            "position_tpsl_verified": plan.position_tpsl_verified,
            "position_tpsl_verify_error": plan.position_tpsl_verify_error,
            "position_tpsl_fallback_used": plan.position_tpsl_fallback_used,
            "position_tpsl_attach_retry_count": plan.position_tpsl_attach_retry_count,
            "reduce_only_qty_clamped": plan.reduce_only_qty_clamped,
            "reduce_only_original_qty": plan.reduce_only_original_qty,
            "reduce_only_final_qty": plan.reduce_only_final_qty,
            "trailing_stop_attached": plan.trailing_stop_attached,
            "trailing_stop_pending": plan.trailing_stop_pending,
            "trailing_distance": plan.trailing_distance,
            "trailing_active_price": plan.trailing_active_price,
            "trailing_stop_active_price": plan.trailing_stop_active_price,
            "trailing_stop_attach_error": plan.trailing_stop_attach_error,
            "trailing_trigger_reason": plan.trailing_trigger_reason,
            "session_name": plan.po3.session_name,
            "in_killzone": plan.po3.in_killzone,
            "po3_type": plan.po3_type,
            "po3_subtype": self._po3_subtype(plan),
            "po3_state": plan.po3.po3_state,
            "po3_state_reason": plan.po3.po3_state_reason,
            "setup_state": plan.current_stage or plan.po3.current_stage or plan.po3.po3_state,
            "dealing_range_kind": plan.dealing_range_kind,
            "session_template": plan.session_template,
            "htf_bias_state": plan.htf_bias_state,
            "setup_id": plan.setup_id,
            "fvg_id": plan.fvg_id,
            "candidate_id": plan.candidate_id,
            "lineage_root_id": plan.lineage_root_id,
            "parent_po3_context_id": plan.parent_po3_context_id,
            "attempt_number_for_sweep": plan.attempt_number_for_sweep,
            "successor_setup_id": plan.successor_setup_id,
            "superseded_by": plan.superseded_by,
            "final_trade_permission": plan.final_trade_permission,
            "final_permission_reason": plan.final_permission_reason,
            "final_action": plan.final_action or plan.final_trade_permission,
            "final_action_reason": plan.final_action_reason or plan.final_permission_reason,
            "timeout_action": plan.timeout_action,
            "setup_family": plan.setup_family,
            "setup_branch": plan.setup_branch,
            "fvg_execution_class": plan.fvg_execution_class,
            "setup_class": plan.setup_class,
            "fvg_subtype": self._fvg_subtype(plan),
            "regime_bucket": self._regime_bucket(plan),
            "realized_pnl": plan.realized_pnl,
            "gross_realized_pnl": plan.gross_realized_pnl,
            "realized_r": plan.realized_r,
            "balance_before": balance_before,
            "balance_after": balance_after,
            "balance_change": plan.realized_pnl,
            "balance_change_pct": balance_change_pct,
            "equity_after": equity_after,
            "mfe_r": plan.mfe_r,
            "mae_r": plan.mae_r,
            "mfe_price": plan.mfe_price,
            "mae_price": plan.mae_price,
            "entry_est": plan.entry_est,
            "entry_zone_low": plan.entry_zone_low,
            "entry_zone_high": plan.entry_zone_high,
            "preferred_entry": plan.preferred_entry,
            "acceptable_entry": plan.acceptable_entry,
            "invalid_entry": plan.invalid_entry,
            "entry_tolerance_r": plan.entry_tolerance_r,
            "pending_relaxed": plan.pending_relaxed,
            "fvg_edge_touched": plan.fvg_edge_touched,
            "fvg_midpoint_touched": plan.fvg_midpoint_touched,
            "ote_zone_touched": plan.ote_zone_touched,
            "breaker_retest_touched": plan.breaker_retest_touched,
            "first_touch_time": plan.first_touch_time,
            "deepest_touch": plan.deepest_touch,
            "entry_touch_log": list(plan.entry_touch_log),
            "original_entry": plan.original_entry,
            "relaxed_entry": plan.relaxed_entry,
            "relaxation_reason": plan.relaxation_reason,
            "relaxation_bars_waited": plan.relaxation_bars_waited,
            "rr_after_relaxation": plan.rr_after_relaxation,
            "planned_entry": plan.planned_entry,
            "planned_sl": plan.planned_sl,
            "planned_tp1": plan.planned_tp1,
            "planned_tp2": plan.planned_tp2,
            "planned_rr2": plan.planned_rr2 or self._plan_rr2(plan),
            "planned_at": plan.planned_at,
            "filled_entry": plan.filled_entry,
            "sl": plan.sl,
            "stop_model": plan.stop_model,
            "stop_source": plan.stop_source,
            "stop_reason": plan.stop_reason,
            "stop_adjustment_reason": plan.stop_adjustment_reason,
            "stop_adjustment_amount": plan.stop_adjustment_amount,
            "stop_quality_category": plan.stop_quality_category,
            "stop_quality_score": plan.stop_quality_score,
            "stop_min_distance": plan.stop_min_distance,
            "stop_noise_band": plan.stop_noise_band,
            "stop_distorted_by_microstructure": plan.stop_distorted_by_microstructure,
            "tp1": plan.tp1,
            "tp2": plan.tp2,
            "tp1_model": plan.tp1_model,
            "tp1_source": plan.tp1_source,
            "tp1_noise_guard_pass": plan.tp1_noise_guard_pass,
            "rr2": self._plan_rr2(plan),
            "liquidity_rr": self._liquidity_rr(plan),
            "entry_model": plan.entry_model,
            "tp_model": plan.tp_model,
            "target_source": plan.target_source,
            "target_source_rank": plan.target_source_rank,
            "target_object": dict(plan.target_object),
            "target_ladder_attempts": list(plan.target_ladder_attempts),
            "target_capped": plan.target_capped,
            "target_effective_reward": plan.target_effective_reward,
            "target_obstacle_kind": plan.target_obstacle_kind,
            "obstacle_price": plan.obstacle_price,
            "obstacle_kind": plan.obstacle_kind,
            "obstacle_distance_r": plan.obstacle_distance_r,
            "obstacle_blocks_target": plan.obstacle_blocks_target,
            "obstacle_caps_target": plan.obstacle_caps_target,
            "target_story": plan.target_story,
            "setup_score": plan.setup_score,
            "expected_value_r": plan.expected_value_r,
            "ev_components": dict(plan.ev_components),
            "expected_win_rate": plan.expected_win_rate,
            "effective_rr": plan.effective_rr,
            "risk_multiplier_components": dict(plan.risk_multiplier_components),
            "empirical_subtype_win_rate": plan.empirical_subtype_win_rate,
            "empirical_subtype_avg_r": plan.empirical_subtype_avg_r,
            "execution_cost_r": plan.execution_cost_r,
            "live_entry": plan.live_entry,
            "live_stop_distance": plan.live_stop_distance,
            "live_tp2_distance": plan.live_tp2_distance,
            "live_rr2": plan.live_rr2,
            "live_effective_rr": plan.live_effective_rr,
            "live_execution_cost_r": plan.live_execution_cost_r,
            "estimated_execution_cost_price": plan.estimated_execution_cost_price,
            "slippage_penalty_r": plan.slippage_penalty_r,
            "commission_cost_r": plan.commission_cost_r,
            "adverse_context_score": plan.adverse_context_score,
            "target_quality_score": plan.target_quality_score,
            "branch_quality_score": plan.branch_quality_score,
            "branch_quality_reason": plan.branch_quality_reason,
            "obstacle_r": plan.obstacle_r,
            "context_policy_bucket": plan.context_policy_bucket,
            "context_policy_score_bias": plan.context_policy_score_bias,
            "context_policy_ev_bias": plan.context_policy_ev_bias,
            "context_policy_risk_multiplier": plan.context_policy_risk_multiplier,
            "policy_id": plan.policy_id,
            "policy_version": plan.policy_version,
            "policy_bucket": plan.policy_bucket or plan.context_policy_bucket,
            "policy_action": plan.policy_action,
            "policy_reason": plan.policy_reason,
            "policy_sample_count": plan.policy_sample_count,
            "policy_oos_status": plan.policy_oos_status,
            "shadow_policy_action": plan.shadow_policy_action,
            "shadow_policy_score_bias": plan.shadow_policy_score_bias,
            "shadow_policy_risk_multiplier": plan.shadow_policy_risk_multiplier,
            "feature_stability": dict(plan.feature_stability),
            "disabled_policy_features": list(plan.disabled_policy_features),
            "deterministic_block_reason": plan.deterministic_block_reason,
            "deterministic_block_codes": list(plan.deterministic_block_codes),
            "management_profile": plan.management_profile,
            "expected_duration_class": plan.expected_duration_class,
            "duration_reason": plan.duration_reason,
            "runner": plan.runner,
            "runner_filter_pass": plan.runner_filter_pass,
            "runner_reason": plan.runner_reason,
            "runner_failed_filters": list(plan.runner_failed_filters),
            "runner_downgraded_reason": plan.runner_downgraded_reason,
            "management_fork": plan.management_fork,
            "time_stop_reason": plan.time_stop_reason,
            "be_trigger_reason": plan.be_trigger_reason,
            "be_block_reason": plan.be_block_reason,
            "trailing_source": plan.trailing_source,
            "trailing_reason": plan.trailing_reason,
            "setup_invalid_trade_valid": plan.setup_invalid_trade_valid,
            "post_entry_structure_level": plan.post_entry_structure_level,
            "post_entry_structure_type": plan.post_entry_structure_type,
            "sequence_quality_score": plan.sequence_quality_score,
            "discovery_penalty": plan.discovery_penalty,
            "required_rr2": plan.required_rr2,
            "soft_flags": list(plan.soft_flags),
            "subtype_evidence": plan.subtype_evidence,
            "fvg_score": plan.fvg.score,
            "ai_score": plan.ai.score,
            "ai_confidence": plan.ai.confidence,
            "ai_source": plan.ai.source,
            "ai_decision_source": plan.ai.decision_source or plan.ai_decision_source,
            "ai_external_available": plan.ai.external_available,
            "ai_fallback_reason": plan.ai.fallback_reason,
            "fallback_reason": plan.fallback_reason or plan.ai.fallback_reason,
            "fallback_score": plan.fallback_score or plan.ai.fallback_score,
            "fallback_risk_multiplier": plan.fallback_risk_multiplier or plan.ai.fallback_risk_multiplier,
            "fallback_allowed": plan.fallback_allowed or plan.ai.fallback_allowed,
            "ai_veto_shadow_outcome": plan.ai_veto_shadow_outcome,
            "vision_veto_shadow_outcome": plan.vision_veto_shadow_outcome,
            "subtype_suppression_shadow_action": plan.subtype_suppression_shadow_action,
            "subtype_suppression_shadow_outcome": plan.subtype_suppression_shadow_outcome,
            "ai_rejection_codes": list(plan.ai_rejection_codes or plan.ai.rejection_codes),
            "ai_narrative_state": plan.ai.narrative_state,
            "ai_invalidation_risks": list(plan.ai_invalidation_risks or plan.ai.invalidation_risks),
            "ai_missing_confirmations": list(plan.ai_missing_confirmations or plan.ai.missing_confirmations),
            "ai_veto_overridden": plan.ai_veto_overridden or plan.ai.veto_overridden,
            "ai_override_reason": plan.ai_override_reason or plan.ai.override_reason,
            "ai_deferred": plan.ai_deferred,
            "ai_defer_reason": plan.ai_defer_reason,
            "ai_defer_rank": plan.ai_defer_rank,
            "timeout_action": plan.timeout_action,
            "ai_wait_started_at": plan.ai_wait_started_at,
            "ai_wait_expired_at": plan.ai_wait_expired_at,
            "ai_suggested_risk_multiplier": plan.ai.suggested_risk_multiplier,
            "ai_model_version": plan.ai.model_version,
            "adx_value": plan.adx_value,
            "session_vol_ratio": plan.session_vol_ratio,
            "session_volume_baseline": plan.session_volume_baseline,
            "session_volume_profile_ratio": plan.session_volume_profile_ratio,
            "session_vol_ratio_normalized": plan.session_vol_ratio_normalized,
            "vwap_dist_atr": plan.vwap_dist_atr,
            "vwap_mode": plan.vwap_mode,
            "vwap_value": plan.vwap_value,
            "vwap_reclaim_state": plan.vwap_reclaim_state,
            "news_risk": plan.news_risk,
            "event_risk_class": plan.event_risk_class,
            "event_name": plan.event_name or plan.news_event_name,
            "minutes_to_event": plan.minutes_to_event or plan.news_minutes_to_event,
            "minutes_after_event": plan.minutes_after_event or plan.news_minutes_after_event,
            "affected_symbols": list(plan.affected_symbols or plan.news_affected_symbols),
            "news_event_name": plan.news_event_name,
            "news_event_asset": plan.news_event_asset,
            "news_event_severity": plan.news_event_severity,
            "news_minutes_to_event": plan.news_minutes_to_event,
            "news_minutes_after_event": plan.news_minutes_after_event,
            "news_affected_symbols": list(plan.news_affected_symbols),
            "compression_score": plan.compression_score,
            "expansion_score": plan.expansion_score,
            "pre_sweep_compression_score": plan.pre_sweep_compression_score,
            "post_sweep_expansion_score": plan.post_sweep_expansion_score,
            "displacement_expansion_quality": plan.displacement_expansion_quality,
            "volatility_profile": plan.volatility_profile,
            "trend_strength": plan.trend_strength,
            "trend_slope_pct": plan.trend_slope_pct,
            "atr_pct": plan.atr_pct,
            "adr_pct": plan.adr_pct,
            "htf_atr_abs": plan.htf_atr_abs,
            "entry_atr_abs": plan.entry_atr_abs,
            "htf_alignment_score": plan.po3.htf_alignment_score,
            "entry_tf_bias": plan.entry_tf_bias,
            "d1_bias": plan.d1_bias or plan.po3.d1_bias,
            "h4_bias": plan.h4_bias or plan.po3.h4_bias,
            "h1_bias": plan.h1_bias or plan.po3.h1_bias,
            "hierarchy_agreement_score": plan.hierarchy_agreement_score,
            "hierarchy_conflict_reason": plan.hierarchy_conflict_reason,
            "premium_discount_state": plan.premium_discount_state,
            "premium_discount_zone": plan.premium_discount_zone or plan.premium_discount_state,
            "premium_discount_score": plan.premium_discount_score,
            "bias_transition_state": plan.bias_transition_state,
            "po3_discovery_tier": plan.po3_discovery_tier,
            "po3_execution_tier": plan.po3_execution_tier,
            "tier_penalty_reason": plan.tier_penalty_reason,
            "tier_allowed_for_watchlist": plan.tier_allowed_for_watchlist,
            "tier_allowed_for_execution": plan.tier_allowed_for_execution,
            "tier_b_context_penalty_applied": plan.tier_b_context_penalty_applied,
            "tier_b_execution_penalty_applied": plan.tier_b_execution_penalty_applied,
            "final_tier_b_score": plan.final_tier_b_score,
            "source_t_sweep": plan.source_t_sweep,
            "source_t_disp": plan.source_t_disp,
            "source_t_bos": plan.source_t_bos,
            "source_context_tier": plan.source_context_tier,
            "source_po3_type": plan.source_po3_type,
            "source_sweep_side": plan.source_sweep_side,
            "source_manip_low": plan.source_manip_low,
            "source_manip_high": plan.source_manip_high,
            "source_dr_high": plan.source_dr_high,
            "source_dr_low": plan.source_dr_low,
            "source_liquidity_target": plan.source_liquidity_target,
            "source_liquidity_kind": plan.source_liquidity_kind,
            "stage_entered_at": plan.stage_entered_at,
            "previous_stage": plan.previous_stage,
            "stage_transition_reason": plan.stage_transition_reason,
            "structural_invalidation_price": plan.structural_invalidation_price,
            "structural_invalidation_source": plan.structural_invalidation_source,
            "liquidity_target": plan.po3.liquidity_target,
            "liquidity_kind": plan.po3.liquidity_kind,
            "liquidity_scope": plan.po3.liquidity_scope,
            "liquidity_target_role": plan.po3.liquidity_target_role,
            "fvg_touch_state": plan.fvg.touch_state,
            "fvg_touch_depth_frac": plan.fvg.touch_depth_frac,
            "fvg_mitigation_quality": plan.fvg.fvg_mitigation_quality,
            "fvg_tradable_after_touch": plan.fvg.fvg_tradable_after_touch,
            "fvg_age_bars": plan.fvg.fvg_age_bars,
            "fvg_stale_limit_bars": plan.fvg.fvg_stale_limit_bars,
            "fvg_stale_reason": plan.fvg.fvg_stale_reason,
            "fvg_cluster_id": plan.fvg.fvg_cluster_id,
            "fvg_cluster_rank": plan.fvg.fvg_cluster_rank,
            "fvg_overlap_frac": plan.fvg.fvg_overlap_frac,
            "fvg_fallback_used": plan.fvg.fallback_used,
            "fvg_fallback_reason": plan.fvg.fallback_reason,
            "fvg_fallback_penalty": plan.fvg.fvg_fallback_penalty,
            "fvg_impulse_leg_score": plan.fvg.impulse_leg_score,
            "fvg_sweep_time": plan.fvg.fvg_sweep_time,
            "fvg_displacement_time": plan.fvg.fvg_displacement_time,
            "impulse_leg_start": plan.fvg.impulse_leg_start,
            "impulse_leg_end": plan.fvg.impulse_leg_end,
            "inverse_fvg": plan.fvg.inverse_fvg,
            "inverse_retest_valid": plan.fvg.inverse_retest_valid,
            "inverse_retest_quality": plan.fvg.inverse_retest_quality,
            "fvg_premium_discount_score": plan.fvg.premium_discount_score,
            "fvg_entry_models": list(plan.fvg.entry_models),
            "risk_money": risk_money,
            "history_trade_count": plan.history_trade_count,
            "history_effective_trade_count": plan.history_effective_trade_count,
            "history_win_rate": plan.history_win_rate,
            "history_win_rate_shrunk": plan.history_win_rate_shrunk,
            "history_avg_r": plan.history_avg_r,
            "history_avg_mfe_r": plan.history_avg_mfe_r,
            "history_avg_mae_r": plan.history_avg_mae_r,
            "history_risk_multiplier": plan.history_risk_multiplier,
            "history_scope": plan.history_scope,
            "history_sample_age_days": plan.history_sample_age_days,
            "history_oos_trade_count": plan.history_oos_trade_count,
            "history_oos_win_rate": plan.history_oos_win_rate,
            "history_oos_avg_r": plan.history_oos_avg_r,
            "history_validation_ok": plan.history_validation_ok,
            "portfolio_cluster_size": plan.portfolio_cluster_size,
            "portfolio_rank": plan.portfolio_rank,
            "portfolio_cluster": plan.portfolio_cluster,
            "portfolio_correlated_symbols": list(plan.portfolio_correlated_symbols),
            "portfolio_usd_exposure_key": plan.portfolio_usd_exposure_key,
            "portfolio_usd_exposure_value": plan.portfolio_usd_exposure_value,
            "portfolio_asset_cluster": plan.portfolio_asset_cluster,
            "portfolio_session_bucket": plan.portfolio_session_bucket,
            "portfolio_factor_bucket": plan.portfolio_factor_bucket,
            "portfolio_regime_cap": plan.portfolio_regime_cap,
            "cluster_block_reason": plan.cluster_block_reason,
            "setup_family_exposure": plan.setup_family_exposure,
            "setup_family_cap_reason": plan.setup_family_cap_reason,
            "scheduler_score": plan.scheduler_score,
            "scheduler_action": plan.scheduler_action,
            "scheduler_reason": plan.scheduler_reason,
            "scheduler_components": dict(plan.scheduler_components),
            "urgency_score": plan.urgency_score,
            "entry_distance_r": plan.entry_distance_r,
            "target_remaining_r": plan.target_remaining_r,
            "candidate_redundancy_group": plan.candidate_redundancy_group,
            "candidate_rank_reason": plan.candidate_rank_reason,
            "context_cache_key": plan.context_cache_key,
            "context_cache_hit": plan.context_cache_hit,
            "fvg_cache_key": plan.fvg_cache_key,
            "fvg_cache_hit": plan.fvg_cache_hit,
            "branch_priority_score": plan.branch_priority_score,
            "branch_priority_reason": plan.branch_priority_reason,
            "branch_evidence_mode": plan.branch_evidence_mode,
            "max_portfolio_correlation": plan.max_portfolio_correlation,
            "factor_beta_btc": plan.factor_beta_btc,
            "factor_beta_eth": plan.factor_beta_eth,
            "factor_exposure_score": plan.factor_exposure_score,
            "correlation_mode": plan.correlation_mode,
            "entry_filled_qty": plan.entry_filled_qty,
            "closed_qty": plan.closed_qty,
            "fees_paid": plan.fees_paid,
            "entry_fee": plan.entry_fee,
            "exit_fee": plan.exit_fee,
            "fill_slippage": plan.fill_slippage,
            "fill_slippage_pct": fill_slippage_pct,
            "fill_slippage_r": plan.fill_slippage_r,
            "fill_model_used": plan.fill_model_used,
            "planned_vs_realized_rr_delta": (self._plan_rr2(plan) - plan.realized_r) if plan.realized_r else 0.0,
            "signal_price": plan.signal_price,
            "execution_price": plan.execution_price,
            "drift_r": plan.drift_r,
            "drift_direction": plan.drift_direction,
            "drift_reason": plan.drift_reason,
            "rr_degradation_reason": plan.rr_degradation_reason or self._rr_degradation_reason(plan),
            "management_impact_r": plan.management_impact_r
            or (
                round(plan.realized_r - min(plan.mfe_r, plan.live_rr2 or self._plan_rr2(plan)), 4)
                if plan.mfe_r > 0 and (plan.live_rr2 > 0 or self._plan_rr2(plan) > 0)
                else 0.0
            ),
            "spread_abs": plan.spread_abs,
            "spread_ticks": plan.spread_ticks,
            "spread_r": plan.spread_r,
            "top_book_notional": plan.top_book_notional,
            "book_to_order_ratio": plan.book_to_order_ratio,
            "penalty_strikes": plan.penalty_strikes,
            "penalty_last_reason": plan.penalty_last_reason,
            "penalty_reason_class": plan.penalty_reason_class,
            "penalty_related_structure": plan.penalty_related_structure,
            "penalty_severity": plan.penalty_severity,
            "penalty_regime_profile": plan.penalty_regime_profile,
            "penalty_scaled_thresholds": dict(plan.penalty_scaled_thresholds),
            "tp1_hit_at": plan.tp1_hit_at,
            "tp2_hit_at": plan.tp2_hit_at,
            "sl_hit_at": plan.sl_hit_at,
            "target_efficiency": plan.target_efficiency,
            "tp2_realistic_before_reversal": plan.tp2_realistic_before_reversal,
            "be_moved_at": plan.be_moved_at,
            "be_move_helped": plan.be_move_helped,
            "trailing_stop_improved": plan.trailing_stop_improved,
            "invalidation_rule": plan.invalidation_rule,
            "invalidation_reason": plan.invalidation_reason,
            "invalidation_severity": plan.invalidation_severity,
            "invalidation_level": plan.invalidation_level,
            "pending_deletion_reason": plan.pending_deletion_reason,
            "ote_required": plan.po3.ote_required,
            "ote_low": plan.po3.ote_low,
            "ote_high": plan.po3.ote_high,
            "ote_state": plan.ote_state,
            "ote_zone_low": plan.ote_zone_low,
            "ote_zone_high": plan.ote_zone_high,
            "ote_drift_r": plan.ote_drift_r,
            "ote_overlap_fvg_frac": plan.ote_overlap_fvg_frac,
            "ote_leg_valid": plan.ote_leg_valid,
            "ote_retrace_frac": plan.ote_retrace_frac,
            "ote_state_reason": plan.ote_state_reason,
            "b50_price": plan.b50_price,
            "b50_source": plan.b50_source,
            "b50_touched": plan.b50_touched,
            "b50_touch_time": plan.b50_touch_time,
            "family_min_score": plan.family_min_score,
            "family_score_pass": plan.family_score_pass,
            "family_min_reason": plan.family_min_reason,
            "required_rr2_by_branch": plan.required_rr2_by_branch,
            "required_rr2_reason": plan.required_rr2_reason,
            "stop_model_reason": plan.stop_model_reason,
            "target_model_reason": plan.target_model_reason,
            "continuation_quality": plan.continuation_quality,
            "range_reentry_target": plan.range_reentry_target,
            "range_reentry_quality": plan.range_reentry_quality,
            "session_reentry_quality": plan.session_reentry_quality,
            "session_reentry_target": plan.session_reentry_target,
            "breaker_valid": plan.fvg.breaker_valid,
            "breaker_origin_candle": dict(plan.fvg.breaker_origin_candle),
            "breaker_high": plan.fvg.breaker_high,
            "breaker_low": plan.fvg.breaker_low,
            "breaker_retest_quality": plan.fvg.breaker_retest_quality,
            "breaker_retest_depth": plan.breaker_retest_depth,
            "breaker_retest_reclaim": plan.breaker_retest_reclaim,
            "entry_touch_model": plan.entry_touch_model,
            "first_touch_time": plan.first_touch_time,
            "deepest_touch": plan.deepest_touch,
            "symbol_thresholds": dict(plan.symbol_thresholds),
            "symbol_volatility_profile": plan.symbol_volatility_profile,
            "hour_bucket": plan.hour_bucket,
            "weekday_bucket": plan.weekday_bucket,
            "market_regime": plan.market_regime,
            "session_target_ladder": list(plan.po3.session_target_ladder),
            "target_ladder": list(plan.po3.target_ladder),
            "dealing_range_source_score": plan.po3.dealing_range_source_score,
            "dealing_range_selection_reason": plan.po3.dealing_range_selection_reason,
            "session_template_score": plan.po3.session_template_score,
            "active_impulse_confirmed": plan.po3.active_impulse_confirmed,
            "continuation_light_mode": plan.po3.continuation_light_mode,
            "displacement_score": plan.po3.displacement_score,
            "displacement_range_atr": plan.po3.displacement_range_atr,
            "displacement_volume_ratio": plan.po3.displacement_volume_ratio,
            "displacement_close_through": plan.po3.displacement_close_through,
            "active_impulse_score": plan.po3.active_impulse_score,
            "active_impulse_bars": plan.po3.active_impulse_bars,
            "impulse_followthrough_atr": plan.po3.impulse_followthrough_atr,
            "impulse_retrace_frac": plan.po3.impulse_retrace_frac,
            "current_stage": plan.current_stage,
            "context_score_at_creation": plan.context_score_at_creation,
            "fvg_score_at_discovery": plan.fvg_score_at_discovery,
            "plan_score_at_build": plan.plan_score_at_build,
            "ai_score_at_decision": plan.ai_score_at_decision,
            "final_live_score": plan.final_live_score,
            "context_age_score_decay": plan.context_age_score_decay,
            "fvg_age_score_decay": plan.fvg_age_score_decay,
            "pending_age_score_decay": plan.pending_age_score_decay,
            "score_decay_floor_pass": plan.score_decay_floor_pass,
            "point_in_time_snapshot_ts": plan.point_in_time_snapshot_ts,
            "bars_available_at_decision": plan.bars_available_at_decision,
            "no_lookahead_pass": plan.no_lookahead_pass,
            "current_partial_candle_used": plan.current_partial_candle_used,
            "strategy_version": plan.strategy_version or self.config.strategy_version,
            "config_hash": plan.config_hash or self.config.strategy_config_hash(),
            "code_version": plan.code_version or self.config.code_version,
            "exploration_mode": plan.exploration_mode,
            "exploration_reason": plan.exploration_reason,
            "evidence_sample_count": plan.evidence_sample_count,
            "snapshot_htf_path": plan.snapshot_htf_path,
            "snapshot_ltf_path": plan.snapshot_ltf_path,
            "snapshot_context": plan.snapshot_context,
            "vision_invalid": plan.vision_invalid,
            "vision_reason": plan.vision_reason,
            "vision_confidence": plan.vision_confidence,
            "vision_model_version": plan.vision_model_version,
            "vision_detected_bias": plan.vision_detected_bias,
            "vision_detected_fvg_zone": dict(plan.vision_detected_fvg_zone),
            "vision_detected_entry_zone": dict(plan.vision_detected_entry_zone),
            "vision_detected_sweep": dict(plan.vision_detected_sweep),
            "vision_detected_structure_break": dict(plan.vision_detected_structure_break),
            "vision_detected_obstacle": dict(plan.vision_detected_obstacle),
            "snapshot_ablation_trade_count": plan.snapshot_ablation_trade_count,
            "snapshot_ablation_avg_r_delta": plan.snapshot_ablation_avg_r_delta,
            "snapshot_ablation_enabled": plan.snapshot_ablation_enabled,
            "vision_shadow_only_reason": plan.vision_shadow_only_reason,
            "snapshot_audit_reason": plan.snapshot_audit_reason,
            "derived_volatility_profile": derive_volatility_profile(
                {
                    "news_risk": plan.news_risk,
                    "expansion_score": plan.expansion_score,
                    "session_name": plan.po3.session_name,
                    "session_vol_ratio": plan.session_vol_ratio,
                    "atr_pct": plan.atr_pct,
                }
            ),
            "created_at": plan.created_at,
            "filled_at": plan.filled_at,
            "closed_at": plan.closed_at,
            "signal_to_fill_delay_minutes": plan.signal_to_fill_delay_minutes,
            "trade_duration_minutes": plan.trade_duration_minutes,
            "bearish_signal_only": plan.bearish_signal_only,
            "bearish_context_strength": plan.bearish_context_strength,
            "bearish_flatten_reason": plan.bearish_flatten_reason,
            "conflicting_po3_contexts": list(plan.conflicting_po3_contexts),
            "conflicting_context_summary": dict(plan.conflicting_context_summary),
            "no_trade_reason": plan.no_trade_reason,
            "dominant_context_score": plan.dominant_context_score,
            "conflict_resolution_reason": plan.conflict_resolution_reason,
            "reprice_count": plan.reprice_count,
            "max_reprice_count": plan.max_reprice_count,
            "last_reprice_reason": plan.last_reprice_reason,
            "rr_degradation_from_reprice": plan.rr_degradation_from_reprice,
            "invalidation_severity": plan.invalidation_severity,
            "pending_deletion_reason": plan.pending_deletion_reason,
            "expired_then_would_win": plan.expired_then_would_win,
            "expired_then_would_lose": plan.expired_then_would_lose,
            "max_favorable_after_expiry_r": plan.max_favorable_after_expiry_r,
            "max_adverse_after_expiry_r": plan.max_adverse_after_expiry_r,
            "entry_miss_classification": plan.entry_miss_classification,
            "entry_miss_suggestion": plan.entry_miss_suggestion,
            "failed_breakout_reclaim": plan.failed_breakout_reclaim,
            "breakout_classifier": plan.breakout_classifier,
            "unresolved_context_reason": plan.unresolved_context_reason,
            "context_candidate_pool": dict(plan.context_candidate_pool),
            "fvg_candidate_pool": dict(plan.fvg_candidate_pool),
            "plan_candidate_pool": dict(plan.plan_candidate_pool),
            "repair_attempts": list(plan.repair_attempts),
            "repair_success": plan.repair_success,
            "repair_final_reason": plan.repair_final_reason,
            "previous_candidate_id": plan.previous_candidate_id,
            "replacement_reason": plan.replacement_reason,
            "strategy_safety_warning": list(plan.strategy_safety_warning),
            "strategy_starvation_warning": list(plan.strategy_starvation_warning),
            "expected_setup_frequency": dict(plan.expected_setup_frequency),
            "quality_floor_pass": plan.quality_floor_pass,
            "frequency_floor_pass": plan.frequency_floor_pass,
            "concept_integrity_summary": dict(concept_summary),
            "concept_integrity_summary_text": plan.concept_integrity_summary_text,
        }
        payload["policy_bucket"] = derive_policy_bucket(payload)
        payload["subtype_key"] = derive_subtype_key(payload)
        payload["scorecard_score"] = scorecard_model_score(payload)["score"]
        payload["concept_integrity"] = plan.concept_integrity_summary_text or (
            "PO3 creates context; FVG refines entry; structural stop defines invalidation; liquidity defines target; "
            "regime filters market quality; AI audits the narrative; risk engine protects account; analytics validates expectancy."
        )
        return self._complete_trade_result_schema(payload)

    def close_trade(
        self,
        envelope: TradeEnvelope,
        reason: str,
        pnl: float | None = None,
        realized_r: float | None = None,
        *,
        cancel_existing: bool = True,
    ) -> None:
        bot_info(LOGGER, self.config, "close start %s key=%s reason=%s", envelope.symbol, envelope.trade_key, short_text(reason, limit=50))
        if cancel_existing:
            self.cancel_child_orders(envelope)
        self.state.delete_child_orders(envelope.trade_key)
        plan = envelope.plan
        envelope.status = "closed"
        plan.exit_path = reason
        plan.closed_at = plan.closed_at or now_ts()
        reason_lc = str(reason or "").lower()
        if reason_lc.startswith("tp1") and plan.tp1_hit_at <= 0:
            plan.tp1_hit_at = plan.closed_at
        if reason_lc.startswith("tp2") and plan.tp2_hit_at <= 0:
            plan.tp2_hit_at = plan.closed_at
        if ("stop_loss" in reason_lc or reason_lc.startswith("sl")) and plan.sl_hit_at <= 0:
            plan.sl_hit_at = plan.closed_at
        if pnl is not None:
            plan.realized_pnl = pnl
        if realized_r is not None:
            plan.realized_r = realized_r
        self._refresh_lifecycle_analytics(plan)
        plan.analytics_logged = True
        envelope.remaining_qty = 0.0
        envelope.last_event_at = plan.closed_at
        self.state.upsert_trade_envelope(envelope)
        payload = self._build_trade_result_payload(envelope, reason)
        if self.config.diagnosis_enable:
            try:
                history_limit = max(1, int(self.config.diagnosis_history_limit))
                historical_records = [result.payload for result in self.state.load_trade_results(limit=history_limit)]
                diagnosis = DiagnosisEngine(self.config, historical_records=historical_records).diagnose(payload)
                payload = attach_diagnosis_to_payload(payload, diagnosis)
                self.state.upsert_trade_diagnosis(diagnosis)
            except Exception:
                LOGGER.exception("%s trade diagnosis failed; storing trade result without diagnosis", envelope.trade_key)
        self.state.append_trade_result(TradeResult(trade_key=envelope.trade_key, symbol=envelope.symbol, payload=payload))
        self.state.delete_penalty_state(envelope.symbol, envelope.entry_order_id or envelope.trade_key)
        self.state.export_json(f"trade_result_{envelope.trade_key}", payload)
        if self.config.analytics_enable:
            records = [result.payload for result in self.state.load_trade_results(limit=1000)]
            export_expectancy_report(records, self.config.storage.exports_dir)
            export_subtype_backtest_report(records, self.config.storage.exports_dir, min_count=self.config.subtype_backtest_min_count)
            export_target_efficiency_report(records, self.config.storage.exports_dir, min_count=self.config.target_efficiency_min_count)
            export_stop_efficiency_report(records, self.config.storage.exports_dir, min_count=self.config.target_efficiency_min_count)
            export_fvg_efficiency_report(records, self.config.storage.exports_dir, min_count=self.config.target_efficiency_min_count)
            export_snapshot_vision_feature_report(
                records,
                self.config.storage.exports_dir,
                min_count=self.config.snapshot_vision_feature_min_count,
                top_n=self.config.snapshot_vision_feature_top_n,
            )
            if self.config.diagnosis_enable:
                export_diagnosis_report(records, self.config.storage.exports_dir, min_count=self.config.diagnosis_report_min_count)
            export_overfitting_report(
                records,
                self.config.storage.exports_dir,
                min_count=self.config.overfit_report_min_count,
                oos_holdout_frac=self.config.history_oos_holdout_frac,
                validation_frac=self.config.overfit_validation_frac,
                walk_forward_windows=self.config.overfit_walk_forward_windows,
                walk_forward_min_train_trades=self.config.overfit_walk_forward_min_train_trades,
                walk_forward_min_test_trades=self.config.overfit_walk_forward_min_test_trades,
            )
            export_strategy_governance_reports(
                records,
                self.config.storage.exports_dir,
                min_samples=self.config.adaptive_min_bucket_trades,
                min_total_trades=self.config.adaptive_min_total_trades,
                min_bucket_trades=self.config.adaptive_min_bucket_trades,
                min_positive_fold_rate=self.config.adaptive_min_positive_fold_rate,
                max_drawdown_r=self.config.adaptive_max_drawdown_r,
                min_candidates=self.config.preset_min_candidates_per_scan,
                max_candidates=self.config.preset_max_candidates_per_scan,
            )
        bot_info(
            LOGGER,
            self.config,
            "close done %s key=%s reason=%s pnl=%s r=%s mfe=%s mae=%s",
            envelope.symbol,
            envelope.trade_key,
            short_text(reason, limit=40),
            num(plan.realized_pnl),
            num(plan.realized_r, places=3),
            num(plan.mfe_r, places=3),
            num(plan.mae_r, places=3),
        )

    def reconcile_envelope(
        self,
        envelope: TradeEnvelope,
        spec: SymbolSpec,
        *,
        base_balance: float,
        executions_by_link: dict[str, list[dict[str, Any]]],
        open_orders_by_link: dict[str, dict[str, Any]],
        history_by_link: dict[str, dict[str, Any]],
    ) -> TradeEnvelope:
        if envelope.entry_order_link_id:
            entry_execs = executions_by_link.get(envelope.entry_order_link_id, [])
            if entry_execs:
                self.sync_entry_fills(envelope, entry_execs)
            elif envelope.status == "pending_entry":
                open_entry_order = open_orders_by_link.get(envelope.entry_order_link_id)
                entry_order = open_entry_order or history_by_link.get(envelope.entry_order_link_id)
                if entry_order is not None:
                    envelope.entry_order_id = entry_order.get("orderId", envelope.entry_order_id)
                    synthetic_entry = self._synthetic_execution_from_order(entry_order)
                    if synthetic_entry is not None:
                        self.sync_entry_fills(envelope, [synthetic_entry])
                    if entry_order.get("orderStatus") in {"Cancelled", "Rejected", "Deactivated"}:
                        envelope.status = "cancelled"
                        self.state.upsert_trade_envelope(envelope)
                        return envelope
                    if open_entry_order is not None and envelope.status == "pending_entry" and self._pending_entry_is_expired(envelope):
                        self._cancel_expired_pending_entry(envelope)
                        return envelope
                elif self._pending_entry_is_expired(envelope):
                    self._cancel_expired_pending_entry(envelope)
                    return envelope

        child_orders = {child.order_link_id: child for child in self.state.load_child_orders(envelope.trade_key)}
        role_by_link: dict[str, str] = {}
        if envelope.tp1_order_link_id:
            role_by_link[envelope.tp1_order_link_id] = "tp1"
        if envelope.tp2_order_link_id:
            role_by_link[envelope.tp2_order_link_id] = "tp2"
        if envelope.sl_order_link_id:
            role_by_link[envelope.sl_order_link_id] = "sl"
        for child in child_orders.values():
            role_by_link[child.order_link_id] = child.role

        exit_execs: list[dict[str, Any]] = []
        latest_role = ""
        latest_role_ts = 0
        open_roles: set[str] = set()
        for link_id, role in role_by_link.items():
            child = child_orders.get(link_id)
            order = open_orders_by_link.get(link_id)
            if order is not None:
                open_roles.add(role)
                child = self._upsert_child_from_exchange_order(
                    envelope,
                    role,
                    link_id,
                    order,
                    existing_payload=child.payload if child is not None else None,
                )
                child_orders[link_id] = child
            else:
                order = history_by_link.get(link_id)
                if order is not None:
                    child = self._upsert_child_from_exchange_order(
                        envelope,
                        role,
                        link_id,
                        order,
                        existing_payload=child.payload if child is not None else None,
                    )
                    child_orders[link_id] = child
            execs = executions_by_link.get(link_id, [])
            if execs:
                exit_execs.extend(execs)
                _, _, _, last_ts = self._aggregate_executions(execs)
                if last_ts >= latest_role_ts:
                    latest_role_ts = last_ts
                    latest_role = self._resolve_oco_exit_role(child, exec_price=float(execs[-1].get("execPrice", 0.0) or 0.0)) if role == "oco" and child is not None else role
            elif order is not None:
                synthetic_exit = self._synthetic_execution_from_order(order)
                if synthetic_exit is not None:
                    exit_execs.append(synthetic_exit)
                    last_ts = self._order_timestamp_seconds(order)
                    if last_ts >= latest_role_ts:
                        latest_role_ts = last_ts
                        latest_role = self._resolve_oco_exit_role(child, order=order) if role == "oco" and child is not None else role
        if exit_execs:
            self.sync_exit_fills(envelope, exit_execs)
            if latest_role:
                self._mark_exit_milestone(envelope, latest_role, latest_role_ts)

        if any(
            role_by_link.get(link_id) == "tp1"
            and (
                executions_by_link.get(link_id)
                or self._synthetic_execution_from_order(history_by_link.get(link_id, {}))
            )
            for link_id in role_by_link
        ):
            envelope.plan.tp1_done = True
        if envelope.tp2_order_link_id or any(child.role == "tp2" for child in child_orders.values()):
            envelope.plan.tp1_done = True
        if any(child.role == "oco" and self._oco_target_role(child) == "tp2" for child in child_orders.values()):
            envelope.plan.tp1_done = True

        max_size = max(envelope.plan.entry_filled_qty, envelope.base_qty, envelope.plan.initial_volume)
        has_attached_spot_entry_tpsl = self._spot_entry_tpsl_attached(envelope) and envelope.plan.entry_filled_qty > 0
        has_reserved_exit_orders = bool(open_roles) or has_attached_spot_entry_tpsl
        if has_reserved_exit_orders:
            envelope.remaining_qty = max(0.0, max_size - envelope.plan.closed_qty)
        elif base_balance > 0:
            envelope.remaining_qty = min(max_size if max_size > 0 else base_balance, base_balance)
        else:
            envelope.remaining_qty = max(0.0, max_size - envelope.plan.closed_qty)

        dust_reason = self._dust_remainder_reason(envelope, spec)
        if (envelope.remaining_qty <= max(spec.qty_step, spec.min_order_qty) * 0.5 or dust_reason) and max_size > 0:
            if dust_reason:
                envelope.notes = dust_reason
                self.close_trade(envelope, "dust_remainder", cancel_existing=False)
                return envelope
            final_reason_map = {
                "tp1": "tp1_full_exit",
                "tp2": "tp2",
                "sl": "stop_loss",
                "flatten": "bearish_flatten",
                "penalty": "penalty_close",
            }
            final_reason = final_reason_map.get(latest_role, envelope.plan.exit_path or "reconstructed_close")
            self.close_trade(envelope, final_reason, cancel_existing=False)
            return envelope

        if envelope.plan.entry_filled_qty > 0:
            if latest_role == "tp1" and envelope.remaining_qty > 0 and not envelope.plan.tp1_done:
                self.handle_tp1_fill(envelope, spec, envelope.remaining_qty)
                return envelope
            if self._is_derivatives():
                envelope.status = "partial_reduced" if envelope.plan.tp1_done else "protecting_position"
            elif has_attached_spot_entry_tpsl:
                envelope.status = "open_exchange_protected"
            else:
                envelope.status = "open_partial" if envelope.plan.tp1_done else "open_protected"
            envelope.last_event_at = max(envelope.last_event_at, envelope.plan.filled_at)
            self.state.upsert_trade_envelope(envelope)
            required_roles = {"sl", "tp2"} if envelope.plan.tp1_done else {"sl", "tp1"}
            if not has_attached_spot_entry_tpsl and "oco" not in open_roles and not required_roles.issubset(open_roles):
                self.restore_exit_graph(envelope, spec)
        return envelope
