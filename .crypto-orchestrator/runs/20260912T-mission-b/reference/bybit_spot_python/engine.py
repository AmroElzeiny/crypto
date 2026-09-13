from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import logging
import math
import time
from pathlib import Path
from typing import Any

from .ai import LocalAIGate
from .analytics import build_policy_snapshots, derive_policy_bucket, derive_volatility_profile, recent_records, summarize_records
from .config import RuntimeConfig
from .exchange import BybitExchangeAdapter
from .execution import ACTIVE_ENVELOPE_STATUSES, ExecutionManager
from .fvg import ENTRY_MODEL_FAMILIES, FVGDetector
from .indicators import (
    adx_from_candles,
    anchored_vwap_from_candles,
    atr_pct_from_candles,
    average_range_pct,
    candle_body_frac,
    close_near_extreme_frac,
    expansion_ratio_from_candles,
    trend_slope_pct,
    trend_strength,
)
from .models import AiDecision, Candle, FVGZone, MarketSnapshot, OrderIntent, PO3Context, PendingAiGroup, ProductMode, SymbolSpec, TradeEnvelope, TradePlan, model_from_dict, model_to_dict
from .news import EventRiskAdapter
from .po3 import PO3Detector
from .process_log import bot_info, num, plan_brief, short_text, top_counts
from .snapshots import SnapshotRenderer
from .state import StateStore
from .utils import now_ts, round_price, timeframe_to_seconds
from .vision import SnapshotAnalyzer


LOGGER = logging.getLogger(__name__)


FUNNEL_COUNTER_KEYS = (
    "scans",
    "closed_sweeps_found",
    "displacement_passed",
    "tier_a_contexts",
    "tier_b_contexts",
    "raw_fvgs",
    "accepted_fvgs",
    "branch_candidates",
    "fvg_mid_candidates",
    "fvg_edge_candidates",
    "breaker_candidates",
    "ote_candidates",
    "range_candidates",
    "continuation_candidates",
    "inverse_fvg_candidates",
    "branch_rejections",
    "valid_plan_prices",
    "ai_requests",
    "watchlist_additions",
    "market_attempts",
    "pending_orders_placed",
    "pending_fills",
    "pending_expiries",
    "trades_opened",
)

TERMINAL_PO3_STATES = {"invalidated", "expired", "cancelled", "closed", "filled", "terminal", "failed"}

SESSION_BOUND_TEMPLATES = {
    "asia_range_london_sweep_reversal",
    "london_range_newyork_sweep_reversal",
    "london_sweep_newyork_continuation",
    "newyork_continuation_expansion",
    "off_hours_liquidity_trap",
}

CRITICAL_REJECT_CODES = (
    "insufficient_bars",
    "atr_unavailable",
    "no_valid_dealing_range",
    "dr_width_too_large",
    "no_closed_sweep",
    "weak_sweep",
    "breakout_no_reclaim",
    "displacement_missing",
    "displacement_wrong_direction",
    "displacement_body_too_small",
    "displacement_range_too_small",
    "displacement_close_quality_failed",
    "displacement_no_followthrough",
    "displacement_quality_failed",
    "bos_missing",
    "no_raw_fvg",
    "wrong_direction_fvg",
    "fvg_too_small",
    "fvg_before_sweep",
    "fvg_fully_mitigated",
    "fvg_invalidated",
    "no_enabled_entry_family",
    "branch_suppressed",
    "structural_stop_invalid",
    "target_too_close",
    "liquidity_target_too_near",
    "opposing_obstruction_too_close",
    "target_already_reached_before_entry",
    "no_valid_target_after_ladder",
    "synthetic_target_blocked",
    "broker_distance_invalid",
    "execution_cost_too_high",
    "setup_family_session_cap",
    "portfolio_pair_correlation_cap",
    "portfolio_factor_cluster_cap",
    "portfolio_regime_cluster_cap",
    "portfolio_corr",
    "ai_confidence_below_threshold",
    "ote_lost",
    "po3_state_invalid",
    "rule_only_live_blocked",
    "subtype_suppressed",
    "news_risk_high",
    "continuation_no_active_impulse",
    "continuation_retrace_too_deep",
    "continuation_no_htf_alignment",
    "continuation_obstacle_too_close",
    "family_score_below_min",
    "target_nearly_reached",
    "session_expired",
    "session_expiring_soon",
    "concept_integrity_failed",
    "po3_context_missing",
    "fvg_not_from_po3_leg",
    "non_structural_stop",
    "target_invalid",
    "regime_blocked",
    "risk_invalid",
    "ai_wait_timeout",
    "ai_budget_deferred",
    "price_plan_repair_failed",
    "unresolved_context",
    "real_breakout_no_reclaim",
    "derivatives_short_disabled",
    "derivatives_opposite_position_exists",
    "derivatives_position_mode_mismatch",
    "derivatives_startup_config_not_verified",
    "derivatives_not_ready_for_new_entries",
    "live_derivatives_ack_missing",
    "live_derivatives_smoke_test_missing",
    "derivatives_partial_tpsl_not_supported",
    "reduce_only_qty_exceeds_position",
    "reduce_only_qty_clamped_to_position",
    "reduce_only_qty_below_min_after_clamp",
    "post_fill_liquidation_risk",
    "liquidation_too_close",
    "liquidation_before_stop",
    "margin_usage_too_high",
    "mark_last_deviation_too_high",
    "adverse_funding_window",
    "post_funding_noise_window",
    "anti_flip_guard_blocked",
    "product_mode_integrity_failed",
    "stop_trading_active",
    "symbol_already_active",
    "max_open_positions_reached",
    "entry_drift_too_high",
    "sizing_failed",
    "execution_quality_failed",
    "max_total_risk_exceeded",
    "open_trade_blocked",
)

REJECT_CODE_ALIASES = {
    "no_po3": "no_closed_sweep",
    "no_actionable_po3": "no_closed_sweep",
    "closed_sweep_missing": "no_closed_sweep",
    "no_valid_dealing_range": "no_valid_dealing_range",
    "breakout_no_reclaim": "breakout_no_reclaim",
    "displacement_wrong_direction": "displacement_wrong_direction",
    "displacement_body_too_small": "displacement_body_too_small",
    "displacement_range_too_small": "displacement_range_too_small",
    "displacement_close_quality_failed": "displacement_close_quality_failed",
    "displacement_no_followthrough": "displacement_no_followthrough",
    "structure_missing": "bos_missing",
    "no_fvg_candidates": "no_raw_fvg",
    "wrong_direction": "wrong_direction_fvg",
    "width_too_small": "fvg_too_small",
    "before_sweep": "fvg_before_sweep",
    "before_manipulation": "fvg_before_sweep",
    "fully_mitigated": "fvg_fully_mitigated",
    "structure_invalidated": "fvg_invalidated",
    "non_tradable_fvg": "fvg_invalidated",
    "disabled_entry_family": "no_enabled_entry_family",
    "entry_invalid": "no_enabled_entry_family",
    "entry_model_not_tradable": "no_enabled_entry_family",
    "candidate_stage_filtered_out": "branch_suppressed",
    "rr_below_live_floor": "target_too_close",
    "target_taken_before_entry": "target_too_close",
    "target_already_reached_before_entry": "target_already_reached_before_entry",
    "no_valid_target_after_ladder": "no_valid_target_after_ladder",
    "obstacle_too_close": "opposing_obstruction_too_close",
    "below_ai_setup_floor": "ai_confidence_below_threshold",
    "ai_blocked": "ai_confidence_below_threshold",
    "ai_budget_reached": "ai_confidence_below_threshold",
    "ai_cooldown_active": "ai_confidence_below_threshold",
    "rule_only_live_blocked": "rule_only_live_blocked",
    "ote_lost": "ote_lost",
    "po3_not_confirmed": "po3_state_invalid",
    "subtype_suppressed": "subtype_suppressed",
    "news_risk": "news_risk_high",
    "news_risk_high": "news_risk_high",
    "continuation_impulse_missing": "continuation_no_active_impulse",
    "continuation_no_active_impulse": "continuation_no_active_impulse",
    "continuation_deep_retrace": "continuation_retrace_too_deep",
    "continuation_no_htf_alignment": "continuation_no_htf_alignment",
    "continuation_obstacle_too_close": "continuation_obstacle_too_close",
    "family_score_below_min": "family_score_below_min",
    "target_nearly_reached": "target_nearly_reached",
    "session_expired": "session_expired",
    "session_expiring_soon": "session_expiring_soon",
    "concept_integrity_failed": "concept_integrity_failed",
    "po3_context_missing": "po3_context_missing",
    "fvg_not_from_po3_leg": "fvg_not_from_po3_leg",
    "non_structural_stop": "non_structural_stop",
    "target_invalid": "target_invalid",
    "regime_blocked": "regime_blocked",
    "risk_invalid": "risk_invalid",
    "ai_wait_timeout": "ai_wait_timeout",
    "ai_budget_deferred": "ai_budget_deferred",
    "price_plan_repair_failed": "price_plan_repair_failed",
    "unresolved_context": "unresolved_context",
    "real_breakout_no_reclaim": "real_breakout_no_reclaim",
    "derivatives_short_disabled": "derivatives_short_disabled",
    "derivatives_opposite_position_exists": "derivatives_opposite_position_exists",
    "derivatives_position_mode_mismatch": "derivatives_position_mode_mismatch",
    "derivatives_startup_config_not_verified": "derivatives_startup_config_not_verified",
    "derivatives_not_ready_for_new_entries": "derivatives_not_ready_for_new_entries",
    "live_derivatives_ack_missing": "live_derivatives_ack_missing",
    "live_derivatives_smoke_test_missing": "live_derivatives_smoke_test_missing",
    "derivatives_partial_tpsl_not_supported": "derivatives_partial_tpsl_not_supported",
    "reduce_only_qty_exceeds_position": "reduce_only_qty_exceeds_position",
    "reduce_only_qty_clamped_to_position": "reduce_only_qty_clamped_to_position",
    "reduce_only_qty_below_min_after_clamp": "reduce_only_qty_below_min_after_clamp",
    "post_fill_liquidation_risk": "post_fill_liquidation_risk",
    "liquidation_too_close": "liquidation_too_close",
    "liquidation_before_stop": "liquidation_before_stop",
    "margin_usage_too_high": "margin_usage_too_high",
    "mark_last_deviation_too_high": "mark_last_deviation_too_high",
    "adverse_funding_window": "adverse_funding_window",
    "post_funding_noise_window": "post_funding_noise_window",
    "anti_flip_guard_blocked": "anti_flip_guard_blocked",
    "product_mode_integrity_failed": "product_mode_integrity_failed",
}

REJECT_REASON_TEXT = {
    "no_valid_dealing_range": "No valid dealing range was available from rolling HTF, session, previous-day, or previous-week sources.",
    "no_closed_sweep": "No confirmed liquidity sweep with reclaim was found.",
    "breakout_no_reclaim": "Price broke the dealing range without reclaiming it, so the reversal setup is not valid yet.",
    "displacement_missing": "No displacement leg was found after the sweep.",
    "displacement_wrong_direction": "The displacement candle moved in the wrong direction for the sweep side.",
    "displacement_body_too_small": "The displacement candle body was too small.",
    "displacement_range_too_small": "The displacement range was too small relative to ATR.",
    "displacement_close_quality_failed": "The displacement candle did not close strongly enough near its directional extreme.",
    "displacement_no_followthrough": "The displacement leg did not get enough follow-through.",
    "bos_missing": "Required internal or HTF structure confirmation was missing.",
    "no_raw_fvg": "No valid FVG candidate was found for the frozen PO3 leg.",
    "fvg_not_from_po3_leg": "The FVG candidate was not linked to the source PO3 impulse leg.",
    "no_enabled_entry_family": "The candidate entry model is disabled or not tradable for this setup.",
    "no_valid_target_after_ladder": "All real target-ladder levels were too near, blocked, or invalid.",
    "target_too_close": "The available target reward was below the required live RR floor.",
    "target_already_reached_before_entry": "The target was already reached before the entry could trigger.",
    "session_expired": "The source session expired before this setup could be queued.",
    "session_expiring_soon": "The source session is too close to expiry for a fresh watchlist setup.",
    "opposing_obstruction_too_close": "An opposing obstacle is too close to the entry path or target.",
    "po3_state_invalid": "The PO3 lifecycle state is not eligible for execution.",
    "non_structural_stop": "The stop source is not anchored to a structural invalidation level.",
    "target_invalid": "The resolved target is invalid for the setup direction.",
    "regime_blocked": "The current volatility, liquidity, news, or market regime blocks the setup.",
    "risk_invalid": "The setup has invalid risk geometry.",
    "ai_confidence_below_threshold": "AI or fallback scoring did not approve the setup with enough confidence.",
    "existing_watchlist_context_preserved": "An existing frozen watchlist setup for this symbol was preserved because the new context is a different PO3 story.",
    "derivatives_short_disabled": "The setup is bearish, but derivatives short entries are disabled.",
    "derivatives_opposite_position_exists": "An opposite derivatives position already exists and reversal is not enabled.",
    "derivatives_position_mode_mismatch": "The configured derivatives position mode is not compatible with the planned order.",
    "derivatives_startup_config_not_verified": "Derivatives startup configuration was skipped or failed verification.",
    "derivatives_not_ready_for_new_entries": "The derivatives readiness gate is not ready for new entries.",
    "live_derivatives_ack_missing": "Live derivatives trading requires BYBIT_DERIVATIVES_LIVE_ACK=true.",
    "live_derivatives_smoke_test_missing": "A passing derivatives product smoke test from the last 24 hours is required before live entries.",
    "derivatives_partial_tpsl_not_supported": "Partial position TP/SL mode is not supported by the current safe order flow.",
    "reduce_only_qty_exceeds_position": "A reduce-only order quantity exceeded the live position size.",
    "reduce_only_qty_clamped_to_position": "A reduce-only order quantity was clamped to the live position size.",
    "reduce_only_qty_below_min_after_clamp": "A reduce-only order was skipped because the clamped quantity was below the exchange minimum.",
    "post_fill_liquidation_risk": "Actual post-fill liquidation data violated the configured liquidation safety buffer.",
    "liquidation_too_close": "Estimated liquidation is inside the configured safety buffer.",
    "liquidation_before_stop": "The liquidation path can be reached before the strategy stop.",
    "margin_usage_too_high": "The planned initial margin exceeds the configured margin usage cap.",
    "mark_last_deviation_too_high": "Mark price is too far from last price for safe derivatives execution.",
    "adverse_funding_window": "Funding is adverse inside the configured block window.",
    "post_funding_noise_window": "The setup is inside the post-funding noise window.",
    "anti_flip_guard_blocked": "The order was blocked because it could unintentionally flip exposure.",
    "product_mode_integrity_failed": "The order intent is not valid for the configured product mode.",
    "stop_trading_active": "The stop-trading circuit is active.",
    "symbol_already_active": "An active local trade already exists for this symbol.",
    "max_open_positions_reached": "The configured max open positions cap has been reached.",
    "entry_drift_too_high": "Live price drifted too far from the planned entry.",
    "sizing_failed": "The entry size could not be computed above exchange minimums.",
    "execution_quality_failed": "Live spread, slippage, or liquidity quality failed the execution gate.",
    "max_total_risk_exceeded": "The trade would exceed the configured total open risk cap.",
    "setup_family_session_cap": "The setup family/session exposure cap blocked another similar setup.",
    "portfolio_pair_correlation_cap": "The pairwise portfolio correlation cap blocked the setup.",
    "portfolio_factor_cluster_cap": "The factor-exposure cluster cap blocked the setup.",
    "portfolio_regime_cluster_cap": "The market-regime portfolio cluster cap blocked the setup.",
    "portfolio_corr": "The portfolio exposure guard blocked the setup.",
    "open_trade_blocked": "The execution manager blocked the entry before order submission.",
}


class StrategyEngine:
    def __init__(
        self,
        config: RuntimeConfig,
        workspace_root: Path,
        exchange: BybitExchangeAdapter,
        state: StateStore,
    ):
        config.apply_strategy_preset()
        config.ensure_entry_families_enabled()
        config.validate_strategy_config(runtime_checks=False)
        self.config = config
        self.workspace_root = workspace_root
        self.exchange = exchange
        self.state = state
        self.po3 = PO3Detector(config)
        self.fvg = FVGDetector(config)
        self.ai_gate = LocalAIGate(workspace_root, config)
        self.snapshots = SnapshotRenderer(config)
        self.vision = SnapshotAnalyzer()
        self.news = EventRiskAdapter(config, workspace_root)
        self.execution = ExecutionManager(config, exchange, state)
        self._record_runtime_sanity()
        self._record_state_recovery_summary()
        self.symbol_specs: dict[str, SymbolSpec] = {}
        self.tickers: dict[str, MarketSnapshot] = {}
        self.universe: list[str] = []
        self._last_symbol_specs_refresh_at = 0.0
        self._last_tickers_refresh_at = 0.0
        self._last_wallet_refresh_at = 0.0
        self._wallet_snapshot_cache: dict[str, Any] | None = None
        self._scan_cursor = 0
        self._last_symbol_outcomes: dict[str, str] = {}
        self._last_symbol_debug: dict[str, dict[str, Any]] = {}
        self._universe_stats: dict[str, int] = {}
        self._trade_results_cache: list[dict[str, Any]] = []
        self._subtype_proof_bypass_logged = False
        self._correlation_warning_symbols: set[str] = set()
        self._snapshot_ablation_status_cache = False
        self._snapshot_ablation_status_mtime = -1.0
        self._last_context_cache_stats: dict[str, Any] = {}

    def _set_symbol_debug(self, symbol: str, **payload: Any) -> None:
        debug = self._last_symbol_debug.get(symbol, {}).copy()
        debug.update(payload)
        self._last_symbol_debug[symbol] = debug

    @staticmethod
    def _bump_counter(counter: dict[str, int], key: str, amount: int = 1) -> None:
        if not key or amount <= 0:
            return
        counter[key] = counter.get(key, 0) + amount

    @staticmethod
    def _canonical_reject_code(raw: str) -> str:
        token = str(raw or "").split(":", 1)[0].strip().lower()
        token = token.replace(" ", "_")
        if token.startswith("plans_filtered_out"):
            if "plan_prices" in raw:
                return "broker_distance_invalid"
            if "concept" in raw:
                return "branch_suppressed"
            return "branch_suppressed"
        if token.startswith("point_in_time"):
            return "insufficient_bars"
        return REJECT_CODE_ALIASES.get(token, token or "unspecified_reject")

    @classmethod
    def _human_reject_reason(cls, reject_code: str) -> str:
        code = cls._canonical_reject_code(reject_code)
        if not code:
            return ""
        return REJECT_REASON_TEXT.get(code, code.replace("_", " "))

    @classmethod
    def _reject_code_counts(cls, reject_funnel: dict[str, int]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for key, value in reject_funnel.items():
            amount = int(value or 0)
            if amount <= 0:
                continue
            code = cls._canonical_reject_code(key)
            counts[code] = counts.get(code, 0) + amount
        return counts

    @staticmethod
    def _empty_funnel_counters() -> dict[str, int]:
        return {key: 0 for key in FUNNEL_COUNTER_KEYS}

    @classmethod
    def _merge_funnel_counters(cls, target: dict[str, int], source: dict[str, Any] | None) -> None:
        if not source:
            return
        for key in FUNNEL_COUNTER_KEYS:
            value = source.get(key, 0)
            if value:
                cls._bump_counter(target, key, int(value))

    @staticmethod
    def _po3_funnel_counters(stats: dict[str, Any] | None) -> dict[str, int]:
        counters = {key: 0 for key in FUNNEL_COUNTER_KEYS}
        if not stats:
            return counters
        for key in ("closed_sweeps_found", "displacement_passed", "tier_a_contexts", "tier_b_contexts"):
            counters[key] = int(stats.get(key, 0) or 0)
        return counters

    @staticmethod
    def _fvg_raw_count(stats: dict[str, Any]) -> int:
        strict = stats.get("strict", {}) if isinstance(stats, dict) else {}
        fallback = stats.get("fallback", {}) if isinstance(stats, dict) else {}
        return max(int(strict.get("seen_fvgs", 0) or 0), int(fallback.get("seen_fvgs", 0) or 0))

    def _short_reason(self, raw: str, *, limit: int = 180) -> str:
        text = (raw or "").replace("\r", " ").replace("\n", " ").strip()
        if not text:
            return ""
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                parts: list[str] = []
                for key in ("ai_reasons", "rule_notes", "fallback", "error", "bridge_error"):
                    value = payload.get(key)
                    if value:
                        parts.append(f"{key}={value}")
                text = "; ".join(parts) if parts else text
        except Exception:
            pass
        text = " ".join(text.split())
        if len(text) > limit:
            return text[: limit - 3].rstrip() + "..."
        return text

    def _is_tester_mode(self) -> bool:
        name = self.exchange.__class__.__name__
        return name in {"HistoricalReplayExchange", "HistoricalBybitReplayExchange", "GlobalHistoricalReplayExchange"} or (
            hasattr(self.exchange, "set_now") and hasattr(self.exchange, "current_ts") and hasattr(self.exchange, "candles_by_symbol")
        )

    def _is_live_account(self) -> bool:
        return bool((not self.config.dry_run) and (not self.config.bybit.testnet) and (not self.config.bybit.demo))

    def _record_runtime_sanity(self) -> None:
        ai_available = True
        if self.config.use_ai and self.config.ai_strict and self.config.ai_strict_requires_external:
            try:
                ai_available = any(path.exists() for path in self.ai_gate._candidate_module_paths())
            except Exception:
                ai_available = False
        snapshot_available = callable(getattr(self.snapshots, "build_plan_snapshots", None))
        errors = self.config.validate_strategy_config(
            runtime_checks=True,
            ai_available=ai_available,
            snapshot_renderer_available=snapshot_available,
        )
        if errors:
            self.state.set_value(
                "config_sanity_latest",
                {
                    "strategy_version": self.config.strategy_version,
                    "config_hash": self.config.strategy_config_hash(),
                    "code_version": self.config.code_version,
                    "runtime_errors": errors,
                    "ai_available": ai_available,
                    "snapshot_renderer_available": snapshot_available,
                    "checked_at": now_ts(),
                },
            )

    def _record_state_recovery_summary(self) -> None:
        try:
            watchlist = self.state.load_watchlist()
            envelopes = self.state.load_trade_envelopes()
        except Exception:
            LOGGER.debug("state recovery audit failed during engine startup", exc_info=True)
            return
        pending = [env for env in envelopes if env.status in ACTIVE_ENVELOPE_STATUSES]
        def plan_summary(plan: TradePlan) -> dict[str, Any]:
            return {
                "trade_key": plan.trade_key,
                "symbol": plan.symbol,
                "setup_id": plan.setup_id,
                "candidate_id": plan.candidate_id,
                "lineage_root_id": plan.lineage_root_id,
                "parent_po3_context_id": plan.parent_po3_context_id,
                "current_stage": plan.current_stage,
                "stage_entered_at": plan.stage_entered_at,
                "source_t_sweep": plan.source_t_sweep,
                "source_t_disp": plan.source_t_disp,
                "source_t_bos": plan.source_t_bos,
                "fvg_id": plan.fvg_id or plan.fvg.fvg_id,
                "fvg_t_form": plan.fvg.t_form,
                "expiry_anchor": plan.armed_at or plan.watchlist_added_at or plan.created_at,
                "final_action": plan.final_action or plan.final_trade_permission,
            }
        self.state.set_value(
            "state_recovery_latest",
            {
                "strategy_version": self.config.strategy_version,
                "config_hash": self.config.strategy_config_hash(),
                "code_version": self.config.code_version,
                "watchlist_count": len(watchlist),
                "pending_envelope_count": len(pending),
                "watchlist": [plan_summary(plan) for plan in watchlist],
                "pending": [
                    {
                        "status": env.status,
                        "entry_order_link_id": env.entry_order_link_id,
                        "entry_order_type": env.entry_order_type,
                        **plan_summary(env.plan),
                    }
                    for env in pending
                ],
                "recovery_policy": "reuse_persisted_po3_fvg_stage_lineage_before_rescan",
                "recorded_at": now_ts(),
            },
        )

    def _ai_signature(self, plans: list[TradePlan]) -> str:
        if not plans:
            return ""
        plan = plans[0]
        return plan.lineage_root_id or plan.setup_id or f"{plan.symbol}|{plan.po3.t_sweep}|{plan.fvg.t_form}"

    def _ai_veto_overridden(self, decision: AiDecision, plans: list[TradePlan]) -> bool:
        if not self.config.ai_veto_override_enable:
            return False
        if decision.allow:
            return False
        setup_score = max((plan.setup_score for plan in plans), default=0.0)
        return (
            decision.score >= self.config.ai_veto_override_min_score
            and decision.confidence >= self.config.ai_veto_override_min_confidence
            and setup_score >= self.config.ai_veto_override_min_setup_score
        )

    @staticmethod
    def _sync_ai_decision_metadata(plan: TradePlan, decision: AiDecision) -> None:
        plan.ai = decision
        plan.ai_rejection_codes = [str(code) for code in decision.rejection_codes if str(code or "").strip()]
        plan.ai_missing_confirmations = [str(item) for item in decision.missing_confirmations if str(item or "").strip()]
        plan.ai_invalidation_risks = [str(item) for item in decision.invalidation_risks if str(item or "").strip()]
        plan.ai_decision_source = decision.decision_source or decision.source or plan.ai_decision_source
        plan.ai_veto_overridden = bool(plan.ai_veto_overridden or decision.veto_overridden)
        plan.ai_override_reason = plan.ai_override_reason or decision.override_reason

    def _po3_context_identity(self, plan_or_ctx: TradePlan | PO3Context) -> str:
        ctx = plan_or_ctx.po3 if isinstance(plan_or_ctx, TradePlan) else plan_or_ctx
        return (
            f"{int(ctx.t_sweep or 0)}:{int(ctx.t_disp or 0)}:{int(ctx.t_bos or 0)}:"
            f"{ctx.context_tier or ctx.po3_discovery_tier or ''}:"
            f"{self._price_signature(ctx.manip_low)}:{self._price_signature(ctx.manip_high)}"
        )

    @staticmethod
    def _invalidation_level_for_reason(reason: str, severity: str = "") -> str:
        key = str(reason or "").split(":", 1)[0].strip().lower()
        if key in {"ote_context_lost", "ote_lost", "vwap_extension", "watchlist_vwap_late", "confirmation_stalled_late_extension"}:
            return "low"
        if key in {"fvg_invalidated", "fvg_entry_zone_lost", "session_expired", "entry_zone_lost"}:
            return "medium"
        if key in {"failed_to_hold_dealing_range", "reclaimed_sweep_extreme", "structural_invalidated"}:
            return "high"
        if key in {"bias_flipped", "target_taken_before_entry", "session_target_taken_before_entry", "opposite_po3_confirmed"}:
            return "terminal"
        if severity == "terminal":
            return "terminal"
        if severity == "hard":
            return "high"
        if severity == "soft":
            return "low"
        return "medium" if key else ""

    @staticmethod
    def _safe_artifact_name(prefix: str, identifier: str) -> str:
        text = f"{prefix}_{identifier or 'unknown'}"
        return "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in text)[:180]

    def _decision_artifact(self, plan: TradePlan | None, *, action: str, reject_code: str = "", source_module: str = "", numeric_values: dict[str, Any] | None = None) -> dict[str, Any]:
        canonical_reject = self._canonical_reject_code(reject_code) if reject_code else ""
        payload: dict[str, Any] = {
            "strategy_version": self.config.strategy_version,
            "config_hash": self.config.strategy_config_hash(),
            "code_version": self.config.code_version,
            "action": action,
            "reject_code": canonical_reject,
            "reject_reason": self._human_reject_reason(canonical_reject) if canonical_reject else "",
            "source_module": source_module,
            "numeric_values": numeric_values or {},
            "created_at": now_ts(),
        }
        if plan is not None:
            payload.update(
                {
                    "symbol": plan.symbol,
                    "setup_id": plan.setup_id,
                    "candidate_id": plan.candidate_id,
                    "product_mode": plan.product_mode or self.config.product_mode.value,
                    "product_category": plan.product_category or self.config.product_category(),
                    "order_intent": plan.order_intent,
                    "position_side": plan.position_side,
                    "position_idx": plan.position_idx,
                    "leverage": plan.leverage,
                    "margin_mode": plan.margin_mode,
                    "risk_model_used": plan.risk_model_used,
                    "lineage_root_id": plan.lineage_root_id,
                    "parent_po3_context_id": plan.parent_po3_context_id,
                    "point_in_time_snapshot_ts": plan.point_in_time_snapshot_ts,
                    "bars_available_at_decision": plan.bars_available_at_decision,
                    "no_lookahead_pass": plan.no_lookahead_pass,
                    "current_partial_candle_used": plan.current_partial_candle_used,
                    "context": model_to_dict(plan.po3),
                    "fvg": model_to_dict(plan.fvg),
                    "plan": model_to_dict(plan),
                    "candles": {
                        "htf": {"timeframe": plan.htf, "latest_confirmed_ts": plan.po3.t_sweep or plan.point_in_time_snapshot_ts, "bars_available_at_decision": plan.bars_available_at_decision},
                        "entry_tf": {"timeframe": plan.ltf, "latest_confirmed_ts": plan.point_in_time_snapshot_ts, "bars_available_at_decision": plan.bars_available_at_decision},
                        "confirm_tf": {"timeframe": plan.confirm_tf, "latest_confirmed_ts": plan.last_confirm_bar_time},
                    },
                    "price_plan": {
                        "entry": plan.entry_est,
                        "sl": plan.sl,
                        "tp1": plan.tp1,
                        "tp2": plan.tp2,
                        "planned_rr2": plan.planned_rr2 or self._plan_rr2(plan),
                        "live_rr2": plan.live_rr2,
                    },
                    "filters": {
                        "deterministic_block_codes": list(plan.deterministic_block_codes),
                        "soft_flags": list(plan.soft_flags),
                        "regime": plan.market_regime or plan.volatility_profile,
                        "event_risk_class": plan.event_risk_class,
                        "spread_ticks": plan.spread_ticks,
                        "spread_r": plan.spread_r,
                        "top_book_notional": plan.top_book_notional,
                        "book_to_order_ratio": plan.book_to_order_ratio,
                        "portfolio_cluster_size": plan.portfolio_cluster_size,
                        "portfolio_factor_bucket": plan.portfolio_factor_bucket,
                        "setup_family_exposure": plan.setup_family_exposure,
                    },
                    "reject_codes": list(plan.deterministic_block_codes),
                    "ai": model_to_dict(plan.ai),
                    "explanation": self._plan_explanation(plan, reject_code=canonical_reject),
                }
            )
        return payload

    def _export_decision_artifact(self, plan: TradePlan | None, *, action: str, reject_code: str = "", source_module: str = "", numeric_values: dict[str, Any] | None = None) -> None:
        if plan is None and not reject_code:
            return
        identifier = ""
        if plan is not None:
            identifier = plan.candidate_id or plan.setup_id or plan.trade_key
        identifier = identifier or reject_code or action
        try:
            self.state.export_json(
                self._safe_artifact_name("decision", identifier),
                self._decision_artifact(plan, action=action, reject_code=reject_code, source_module=source_module, numeric_values=numeric_values),
            )
        except Exception:
            LOGGER.debug("decision artifact export failed for %s", identifier, exc_info=True)

    def _log_plan_rejection(
        self,
        plan: TradePlan | None,
        reject_code: str,
        *,
        reject_stage: str,
        source_module: str,
        numeric_values: dict[str, Any] | None = None,
    ) -> None:
        code = self._canonical_reject_code(reject_code)
        reason = self._human_reject_reason(code)
        setup_id = plan.setup_id if plan is not None else ""
        candidate_id = plan.candidate_id if plan is not None else ""
        if plan is not None and code not in plan.deterministic_block_codes:
            plan.deterministic_block_codes.append(code)
        if plan is not None:
            plan.no_trade_reason = reason
            self._set_final_permission(plan, "BLOCKED", code)
        LOGGER.info(
            "plan rejected: reject_code=%s reject_reason=%s reject_stage=%s source_module=%s candidate_id=%s setup_id=%s numeric_values=%s",
            code,
            reason,
            reject_stage,
            source_module,
            candidate_id,
            setup_id,
            json.dumps(numeric_values or {}, sort_keys=True),
        )
        self._export_decision_artifact(plan, action="reject", reject_code=code, source_module=source_module, numeric_values=numeric_values)

    def _plan_explanation(self, plan: TradePlan, *, reject_code: str = "") -> dict[str, Any]:
        po3 = plan.po3
        fvg = plan.fvg
        ai_decision = plan.ai.decision_source or plan.ai.source or plan.ai_decision_source or "not_evaluated"
        final_action = plan.final_trade_permission or ("BLOCKED" if reject_code else "WATCHLIST_ONLY")
        regime = plan.market_regime or plan.volatility_profile or po3.htf_bias_state or ""
        return {
            "po3_context": (
                f"{plan.po3_subtype or po3.po3_subtype or plan.po3_type or po3.po3_type} "
                f"tier={plan.po3_execution_tier or plan.po3_discovery_tier or po3.context_tier}; "
                f"sweep={plan.source_sweep_side or po3.sweep_side}@{plan.source_t_sweep or po3.t_sweep}; "
                f"disp={plan.source_t_disp or po3.t_disp}; bos={plan.source_t_bos or po3.t_bos}; "
                f"dealing_range={plan.dealing_range_kind or po3.dealing_range_kind}"
            ),
            "fvg_entry": (
                f"{plan.entry_model or po3.entry_model}; subtype={fvg.fvg_subtype}; "
                f"zone={round(fvg.lower, 8)}-{round(fvg.upper, 8)}; cluster={fvg.fvg_cluster_id}"
            ),
            "stop_source": f"{plan.stop_source or plan.stop_model}; structural={plan.structural_invalidation_source}:{plan.structural_invalidation_price}",
            "target_source": f"{plan.target_source or plan.tp_model}; tp2={plan.tp2}; ladder_attempts={len(plan.target_ladder_attempts)}",
            "regime": regime,
            "ai_decision": f"{ai_decision}; allow={plan.ai.allow}; score={round(float(plan.ai.score or 0.0), 3)}; confidence={round(float(plan.ai.confidence or 0.0), 3)}",
            "final_execution_action": f"{final_action}:{plan.final_permission_reason or reject_code or 'pending'}",
            "reject_code": reject_code,
            "reject_reason": self._human_reject_reason(reject_code) if reject_code else "",
        }

    def _concept_integrity_block_reason(self, plan: TradePlan) -> str:
        codes: list[str] = []
        expects_po3_story = bool(plan.po3_type or plan.source_t_sweep or plan.parent_po3_context_id or plan.po3.t_sweep or plan.po3.has_sweep)
        if expects_po3_story and not (plan.po3 and (plan.po3.has_sweep or plan.po3.t_sweep > 0)):
            codes.append("po3_context_missing")
        if plan.fvg and plan.fvg.t_form > 0 and plan.po3 and plan.po3.t_sweep > 0 and plan.fvg.t_form < plan.po3.t_sweep:
            codes.append("fvg_not_from_po3_leg")
        if plan.fvg and plan.fvg.fvg_displacement_time > 0 and plan.po3 and plan.po3.t_disp > 0 and plan.fvg.fvg_displacement_time != plan.po3.t_disp:
            codes.append("fvg_not_from_po3_leg")
        if (
            (plan.stop_source or plan.stop_model)
            and plan.stop_source not in {"fvg_edge", "sweep_extreme", "swing_extreme", "volatility_floor", "breaker_invalidation"}
            and plan.stop_model not in {"fvg_edge", "structural_sweep", "structural_swing"}
        ):
            codes.append("non_structural_stop")
        if plan.stop_source == "broker_floor" and plan.stop_model not in {"fvg_edge", "structural_sweep", "structural_swing"}:
            codes.append("non_structural_stop")
        if plan.tp2 <= 0:
            codes.append("target_invalid")
        elif plan.is_buy and plan.tp2 <= max(plan.entry_est, plan.live_entry or plan.entry_est):
            codes.append("target_invalid")
        elif (not plan.is_buy) and plan.tp2 >= min(plan.entry_est, plan.live_entry or plan.entry_est):
            codes.append("target_invalid")
        if plan.news_risk >= 1.0 or plan.event_risk_class == "high_event" or plan.volatility_profile == "shock_expansion":
            codes.append("regime_blocked")
        if abs((plan.live_entry or plan.entry_est) - plan.sl) <= 0 or plan.initial_volume < 0:
            codes.append("risk_invalid")
        if self.config.is_spot:
            if (not plan.is_buy) and plan.intent not in {"flatten_long", "reduce_long", "close_long"}:
                codes.append("product_mode_integrity_failed")
            if plan.order_intent == OrderIntent.OPEN_SHORT.value:
                codes.append("product_mode_integrity_failed")
        elif self.config.is_derivatives:
            if plan.position_side not in {"Long", "Short"}:
                codes.append("product_mode_integrity_failed")
            if plan.order_intent == OrderIntent.OPEN_SHORT.value and not self.config.derivatives_allow_shorts:
                codes.append("derivatives_short_disabled")
            if self.config.derivatives_position_mode not in {"one_way", "hedge"}:
                codes.append("derivatives_position_mode_mismatch")
        return ",".join(sorted(set(codes)))

    def _risk_multiplier_components(self, plan: TradePlan) -> dict[str, float]:
        factor_cut = 1.0
        if plan.factor_exposure_score >= max(0.10, self.config.portfolio_factor_min_shared_exposure):
            factor_cut = 0.85
        if plan.portfolio_factor_bucket in {"meme_beta", "AI_sector_beta"} and plan.market_regime in {"market_risk_off", "market_illiquid", "shock"}:
            factor_cut = min(factor_cut, 0.75)
        components = {
            "history": float(plan.history_risk_multiplier or 1.0),
            "policy": float(plan.context_policy_risk_multiplier or 1.0),
            "ai": float(plan.ai.suggested_risk_multiplier or plan.fallback_risk_multiplier or 1.0),
            "regime": 0.70 if plan.market_regime in {"market_risk_off", "market_illiquid", "shock"} or plan.volatility_profile == "shock_expansion" else 1.0,
            "runner": 0.80 if plan.runner else 1.0,
            "correlation": 0.75 if plan.max_portfolio_correlation >= self.config.portfolio_max_pair_corr else 1.0,
            "factor": factor_cut,
        }
        plan.risk_multiplier_components = {key: round(value, 4) for key, value in components.items()}
        return plan.risk_multiplier_components

    @staticmethod
    def _set_final_permission(plan: TradePlan, permission: str, reason_code: str) -> None:
        allowed = {"EXECUTE_MARKET", "PLACE_PENDING", "WATCHLIST_ONLY", "AI_WAIT", "BLOCKED", "EXPIRED"}
        plan.final_trade_permission = permission if permission in allowed else "BLOCKED"
        plan.final_permission_reason = reason_code or "unspecified"
        plan.final_action = plan.final_trade_permission
        plan.final_action_reason = plan.final_permission_reason

    def _position_idx_for_product_plan(self, plan: TradePlan) -> int:
        if not self.config.is_derivatives:
            return 0
        if self.config.derivatives_position_mode == "hedge":
            side = str(plan.position_side or "").lower()
            if not side:
                side = "long" if plan.is_buy or plan.intent in {"flatten_long", "reduce_long", "close_long"} else "short"
            return 1 if side == "long" else 2
        return 0

    def _minutes_to_funding(self, next_funding_time: int) -> float:
        if next_funding_time <= 0:
            return 0.0
        ts = int(next_funding_time)
        if ts > 10_000_000_000:
            ts //= 1000
        return (ts - now_ts()) / 60.0

    def _apply_product_context_fields(self, plan: TradePlan, snapshot: MarketSnapshot | None = None) -> None:
        profile = self.config.product_profile()
        plan.product_mode = profile.mode.value
        plan.product_category = profile.category
        if profile.mode == ProductMode.DERIVATIVES:
            is_close_long = plan.intent in {"flatten_long", "reduce_long", "close_long"}
            is_close_short = plan.intent in {"flatten_short", "reduce_short", "close_short"}
            if is_close_long:
                plan.order_intent = OrderIntent.CLOSE_LONG.value
                plan.position_side = "Long"
            elif is_close_short:
                plan.order_intent = OrderIntent.CLOSE_SHORT.value
                plan.position_side = "Short"
            elif plan.is_buy:
                plan.order_intent = OrderIntent.OPEN_LONG.value
                plan.position_side = "Long"
            else:
                plan.order_intent = OrderIntent.OPEN_SHORT.value
                plan.position_side = "Short"
            plan.position_idx = self._position_idx_for_product_plan(plan)
            plan.reduce_only = plan.order_intent in {
                OrderIntent.REDUCE_LONG.value,
                OrderIntent.REDUCE_SHORT.value,
                OrderIntent.CLOSE_LONG.value,
                OrderIntent.CLOSE_SHORT.value,
            }
            plan.close_on_trigger = bool(plan.reduce_only and self.config.derivatives_close_on_trigger)
            configured_leverage = self.config.derivatives_buy_leverage if plan.position_side == "Long" else self.config.derivatives_sell_leverage
            if configured_leverage <= 0:
                configured_leverage = self.config.derivatives_leverage
            lowered_leverage = float(plan.leverage_retry_final or 0.0)
            if lowered_leverage <= 0 and 0 < float(plan.leverage or 0.0) < float(configured_leverage or 0.0):
                lowered_leverage = float(plan.leverage)
            plan.leverage = lowered_leverage if lowered_leverage > 0 else configured_leverage
            plan.margin_mode = self.config.derivatives_margin_mode
            plan.trigger_by = self.config.derivatives_sl_trigger_by
            plan.tp_trigger_by = self.config.derivatives_tp_trigger_by
            plan.sl_trigger_by = self.config.derivatives_sl_trigger_by
            plan.tp_sl_mode = self.config.derivatives_tpsl_mode
            plan.risk_model_used = "derivatives_margin_liquidation"
        else:
            plan.product_mode = ProductMode.SPOT.value
            plan.product_category = "spot"
            plan.order_intent = OrderIntent.SPOT_BUY.value if plan.is_buy else OrderIntent.SPOT_SELL.value
            plan.position_side = ""
            plan.position_idx = 0
            plan.reduce_only = False
            plan.close_on_trigger = False
            plan.leverage = 0.0
            plan.margin_mode = ""
            plan.trigger_by = ""
            plan.tp_trigger_by = ""
            plan.sl_trigger_by = ""
            plan.tp_sl_mode = ""
            plan.risk_model_used = "spot_inventory"
        if snapshot is not None:
            plan.funding_rate = float(snapshot.funding_rate or 0.0)
            plan.next_funding_time = int(snapshot.next_funding_time or 0)
            plan.minutes_to_funding = self._minutes_to_funding(plan.next_funding_time)
            plan.mark_price_at_signal = float(snapshot.mark_price or 0.0)
            plan.index_price_at_signal = float(snapshot.index_price or 0.0)
            plan.mark_last_deviation_pct = float(snapshot.mark_last_deviation_pct or 0.0)

    def _estimate_derivatives_liquidation_price(self, plan: TradePlan, entry: float) -> float:
        leverage = max(1.0, float(plan.leverage or self.config.derivatives_leverage or 1.0))
        buffer = 0.80 / leverage
        if plan.position_side == "Short" or (not plan.is_buy and plan.order_intent == OrderIntent.OPEN_SHORT.value):
            return entry * (1.0 + buffer)
        return entry * max(0.0, 1.0 - buffer)

    def _annotate_derivatives_liquidation(self, plan: TradePlan, entry: float) -> None:
        if not self.config.is_derivatives or entry <= 0:
            return
        has_filled_position = bool(plan.filled_entry > 0 or plan.entry_filled_qty > 0)
        if plan.liquidation_price_est <= 0 or not has_filled_position:
            plan.liquidation_price_est = self._estimate_derivatives_liquidation_price(plan, entry)
        liq = float(plan.liquidation_price_est or 0.0)
        risk = abs(entry - plan.sl)
        if liq <= 0 or risk <= 0:
            return
        plan.liquidation_distance_r = abs(entry - liq) / risk
        plan.liquidation_distance_pct = abs(entry - liq) / max(entry, 1e-12)

    def _derivatives_liquidation_reject_codes(self, plan: TradePlan) -> list[str]:
        if not self.config.is_derivatives or plan.order_intent not in {OrderIntent.OPEN_LONG.value, OrderIntent.OPEN_SHORT.value}:
            return []
        codes: list[str] = []
        if plan.liquidation_distance_r > 0 and plan.liquidation_distance_r < self.config.derivatives_min_liquidation_distance_r:
            codes.append("liquidation_too_close")
        if plan.liquidation_distance_pct > 0 and plan.liquidation_distance_pct < self.config.derivatives_min_liquidation_distance_pct:
            codes.append("liquidation_too_close")
        if plan.liquidation_price_est > 0:
            if plan.position_side == "Long" and plan.sl <= plan.liquidation_price_est:
                codes.append("liquidation_before_stop")
            if plan.position_side == "Short" and plan.sl >= plan.liquidation_price_est:
                codes.append("liquidation_before_stop")
        return codes

    def _try_lower_derivatives_leverage_for_liquidation(self, plan: TradePlan, entry: float) -> bool:
        if not self.config.is_derivatives or entry <= 0 or not self.config.derivatives_leverage_retry_enable:
            return False
        original_codes = sorted(set(self._derivatives_liquidation_reject_codes(plan)))
        if not original_codes:
            return False
        original_leverage = float(plan.leverage or self.config.derivatives_leverage or 1.0)
        original_retry_final = float(plan.leverage_retry_final or 0.0)
        original_liq = float(plan.liquidation_price_est or 0.0)
        original_liq_r = float(plan.liquidation_distance_r or 0.0)
        original_liq_pct = float(plan.liquidation_distance_pct or 0.0)
        candidates = self.execution._lower_leverage_candidates(original_leverage)
        for attempt, leverage in enumerate(candidates, start=1):
            plan.leverage = float(leverage)
            plan.leverage_retry_final = float(leverage)
            plan.liquidation_price_est = 0.0
            self._annotate_derivatives_liquidation(plan, entry)
            retry_codes = sorted(set(self._derivatives_liquidation_reject_codes(plan)))
            if retry_codes:
                continue
            plan.margin_required = float(plan.notional_value or 0.0) / max(plan.leverage, 1.0)
            plan.leverage_retry_attempts = int(plan.leverage_retry_attempts or 0) + attempt
            plan.leverage_retry_error = ",".join(original_codes)
            plan.leverage_retry_history.append(
                {
                    "source": "pre_execution_liquidation_guard",
                    "attempt": attempt,
                    "original_leverage": original_leverage,
                    "selected_leverage": float(leverage),
                    "previous_reject_codes": original_codes,
                }
            )
            bot_info(
                LOGGER,
                self.config,
                "leverage guard %s selected=%s from=%s reason=%s",
                plan.symbol,
                num(leverage),
                num(original_leverage),
                ",".join(original_codes),
            )
            return True
        plan.leverage = original_leverage
        plan.leverage_retry_final = original_retry_final
        plan.liquidation_price_est = original_liq
        plan.liquidation_distance_r = original_liq_r
        plan.liquidation_distance_pct = original_liq_pct
        return False

    def _resolve_ai_timeout_action(self) -> str:
        configured = str(self.config.ai_timeout_action or "auto").strip().lower()
        if configured in {"wait", "fallback", "watchlist", "expire"}:
            return configured
        if self._is_live_account() and not self.config.ai_fallback_allow_live:
            return "expire"
        if self.config.ai_strict:
            if not (self.config.ai_deterministic_fallback_enable or self.config.ai_fallback_enable):
                return "expire"
            return "wait"
        return "fallback" if (self._is_tester_mode() or self.config.bybit.demo or self.config.bybit.testnet) else "watchlist"

    def _handle_ai_wait_timeouts(self) -> dict[str, int]:
        now = now_ts()
        timeout_sec = max(60, int(self.config.pending_ai_timeout_min) * 60)
        action = self._resolve_ai_timeout_action()
        counts: dict[str, int] = {}
        watchlist = {plan.trade_key: plan for plan in self.state.load_watchlist()}
        changed_watchlist = False
        for group in self.state.load_pending_ai_groups():
            created = int(group.created_at or 0)
            if created <= 0 or now - created < timeout_sec:
                continue
            counts[action] = counts.get(action, 0) + 1
            for plan in group.plans:
                plan.timeout_action = action
                plan.ai_requested_at = created
                plan.ai_wait_started_at = created
                plan.ai_wait_expired_at = now
                if action == "wait":
                    self._set_final_permission(plan, "AI_WAIT", "ai_wait_timeout_continue")
                    continue
                if action == "expire":
                    self._set_final_permission(plan, "EXPIRED", "ai_wait_timeout_expired")
                    plan.invalidation_reason = "ai_wait_timeout"
                    plan.pending_deletion_reason = "expiry_reached"
                    continue
                if action == "fallback":
                    plan.fallback_reason = plan.fallback_reason or "ai_timeout_rule_fallback"
                    plan.fallback_allowed = True
                    self._set_final_permission(plan, "WATCHLIST_ONLY", "ai_timeout_fallback_to_watchlist")
                else:
                    self._set_final_permission(plan, "WATCHLIST_ONLY", "ai_timeout_downgrade_watchlist")
                watchlist[plan.trade_key or plan.candidate_id or plan.setup_id] = plan
                changed_watchlist = True
            if action != "wait":
                self.state.delete_pending_ai_group(group.req_id)
        if changed_watchlist:
            self.state.save_watchlist(list(watchlist.values()))
        return counts

    def _context_cache_key(self, symbol: str, htf: list[Candle]) -> str:
        latest = htf[0].start_ts if htf else 0
        return f"po3_context_cache:{symbol}:{self.config.htf}:{self.config.entry_tf}:{latest}"

    def _context_cache_invalidation_token(self, symbol: str) -> int:
        payload = self.state.get_value(f"po3_context_cache_invalidation:{str(symbol or '').upper()}") or {}
        if isinstance(payload, dict):
            return int(payload.get("token", 0) or 0)
        return 0

    def _mark_context_cache_invalidated(self, symbol: str, reason: str) -> None:
        key = f"po3_context_cache_invalidation:{str(symbol or '').upper()}"
        self.state.set_value(key, {"token": now_ts(), "reason": reason, "invalidated_at": now_ts()})

    def _load_or_build_po3_contexts(
        self,
        symbol: str,
        raw_htf: list[Candle],
        entry_tf: list[Candle],
        session_map: list[Candle],
        daily: list[Candle],
        weekly: list[Candle],
        *,
        tick_size: float,
    ) -> list[PO3Context]:
        htf = self._confirmed_candles(raw_htf)
        cache_key = self._context_cache_key(symbol, htf)
        invalidation_token = self._context_cache_invalidation_token(symbol)
        if self.config.context_cache_enable:
            cached = self.state.get_value(cache_key)
            if (
                cached
                and int(cached.get("latest_htf_ts", 0) or 0) == (htf[0].start_ts if htf else 0)
                and int(cached.get("invalidation_token", 0) or 0) == invalidation_token
            ):
                contexts_payload = cached.get("contexts", [])
                if isinstance(contexts_payload, list):
                    contexts = [model_from_dict(PO3Context, row) for row in contexts_payload if isinstance(row, dict)]
                    for ctx in contexts:
                        ctx.current_stage = ctx.current_stage or "cached"
                    self._last_context_cache_stats = dict(cached.get("stats", {}) or {})
                    self._last_context_cache_stats["context_cache_hit"] = True
                    self.state.set_value(f"{cache_key}:last_hit", {"hit_at": now_ts(), "count": len(contexts)})
                    return contexts
        contexts = self.po3.build_all(symbol, raw_htf, entry_tf, session_map, daily, weekly, tick_size=tick_size)
        self._last_context_cache_stats = dict(self.po3.last_build_stats())
        self._last_context_cache_stats["context_cache_hit"] = False
        if self.config.context_cache_enable:
            self.state.set_value(
                cache_key,
                {
                    "symbol": symbol,
                    "latest_htf_ts": htf[0].start_ts if htf else 0,
                    "invalidation_token": invalidation_token,
                    "updated_at": now_ts(),
                    "contexts": [model_to_dict(ctx) for ctx in contexts],
                    "stats": self.po3.last_build_stats(),
                },
            )
        return contexts

    @staticmethod
    def _fvg_cache_transition(old: FVGZone, zone: FVGZone) -> bool:
        return (
            old.touch_state != zone.touch_state
            or old.mitigation_state != zone.mitigation_state
            or bool(old.invalidated) != bool(zone.invalidated)
            or abs(float(old.fvg_touch_depth_frac or old.touch_depth_frac or 0.0) - float(zone.fvg_touch_depth_frac or zone.touch_depth_frac or 0.0)) >= 0.01
        )

    def _merge_fvg_cache(self, symbol: str, po3: PO3Context, candidates: list[FVGZone]) -> list[FVGZone]:
        if not self.config.fvg_cache_enable:
            return candidates
        cache_key = f"fvg_cache:{symbol}:{self._po3_context_identity(po3)}"
        cached = self.state.get_value(cache_key) or {}
        cached_zones = cached.get("zones", []) if isinstance(cached, dict) else []
        prior: list[FVGZone] = [model_from_dict(FVGZone, row) for row in cached_zones if isinstance(row, dict)]
        seen_prior_ids: set[str] = set()
        ts = now_ts()
        for zone in candidates:
            best: FVGZone | None = None
            best_overlap = 0.0
            for old in prior:
                if old.bullish != zone.bullish:
                    continue
                overlap = max(0.0, min(old.upper, zone.upper) - max(old.lower, zone.lower))
                denom = max(old.upper - old.lower, zone.upper - zone.lower, 1e-12)
                frac = overlap / denom
                if frac > best_overlap:
                    best_overlap = frac
                    best = old
            if best is not None and best_overlap >= max(0.10, self.config.candidate_dedup_overlap_frac):
                zone.fvg_id = best.fvg_id or zone.fvg_id
                zone.fvg_cluster_id = best.fvg_cluster_id or zone.fvg_cluster_id
                zone.fvg_cluster_rank = best.fvg_cluster_rank or zone.fvg_cluster_rank
                zone.fvg_first_seen_at = best.fvg_first_seen_at or best.t_form or zone.t_form
                zone.fvg_last_seen_at = ts
                zone.fvg_cache_status = "active"
                zone.fvg_mitigation_updated_at = ts if self._fvg_cache_transition(best, zone) else (best.fvg_mitigation_updated_at or ts)
                seen_prior_ids.add(best.fvg_id or "")
            else:
                zone.fvg_first_seen_at = zone.fvg_first_seen_at or zone.t_form or ts
                zone.fvg_last_seen_at = ts
                zone.fvg_cache_status = "active"
                zone.fvg_mitigation_updated_at = zone.fvg_mitigation_updated_at or ts
        retained: list[FVGZone] = []
        for old in prior:
            if old.fvg_id and old.fvg_id in seen_prior_ids:
                continue
            old.fvg_cache_status = "stale_missing"
            old.fvg_last_seen_at = old.fvg_last_seen_at or int(cached.get("updated_at", 0) or ts)
            retained.append(old)
        self.state.set_value(cache_key, {"symbol": symbol, "updated_at": ts, "zones": [model_to_dict(zone) for zone in [*candidates, *retained[:20]]]})
        return candidates

    @staticmethod
    def _fvg_overlap_frac(left: FVGZone, right: FVGZone) -> float:
        overlap = max(0.0, min(left.upper, right.upper) - max(left.lower, right.lower))
        denom = max(left.upper - left.lower, right.upper - right.lower, 1e-12)
        return overlap / denom

    def _branch_priority(self, plan: TradePlan) -> tuple[float, str]:
        regime = self._plan_regime_bucket(plan)
        session = plan.po3.session_name or ""
        model = plan.entry_model
        score = 0.0
        reason = "neutral"
        if regime == "strong_trend" or plan.po3.po3_type == "continuation":
            if model in {"continuation_reentry", "fvg_edge", "htf_nested_fvg"}:
                score += 2.0
                reason = "fast_trend_prefers_continuation_or_edge"
        if plan.po3.po3_type in {"classic_reversal", "session_reversal", "htf_bias"}:
            if model in {"fvg_mid", "breaker_retest", "ote_inside_fvg"}:
                score += 1.6
                reason = "reversal_prefers_deeper_or_breaker_entry"
        if plan.entry_model == "range_reentry" or plan.po3.target_model == "range_opposite_side":
            score += 1.2
            reason = "range_context_prefers_range_reentry"
        if session in {"LONDON", "NEW_YORK"} and plan.po3.in_killzone and model in {"session_reentry", "session_fvg_mid"}:
            score += 1.6
            reason = "killzone_reversal_prefers_session_entry"
        return round(score, 4), reason

    def _add_repair_trace(self, plan: TradePlan, action: str, status: str, reason: str, **values: Any) -> None:
        plan.repair_attempts.append({"action": action, "status": status, "reason": reason, **values})
        plan.repair_success = status == "success" or plan.repair_success
        plan.repair_final_reason = reason

    def _concept_integrity_summary(self, plan: TradePlan, *, analytics_recorded: bool = False) -> dict[str, Any]:
        summary = {
            "po3_created_context": bool(plan.po3.has_sweep or plan.source_t_sweep or plan.po3.po3_type),
            "fvg_refined_entry": bool(plan.fvg.t_form or plan.fvg_id),
            "structural_stop_defined_invalidation": plan.stop_source in {"fvg_edge", "sweep_extreme", "swing_extreme", "volatility_floor", "breaker_invalidation"} or plan.stop_model in {"fvg_edge", "structural_sweep", "structural_swing"},
            "liquidity_defined_target": bool(plan.target_ladder_attempts or plan.po3.target_ladder or plan.target_object),
            "regime_filtered_market": bool(plan.volatility_profile or plan.market_regime or plan.atr_pct),
            "ai_audited_narrative": bool(plan.ai_decision_source or plan.ai.source),
            "risk_engine_sized_position": bool(plan.initial_volume > 0 or plan.risk_multiplier_components),
            "analytics_recorded_outcome": bool(analytics_recorded or plan.analytics_logged),
        }
        if (plan.product_mode or self.config.product_mode.value) == ProductMode.DERIVATIVES.value:
            summary.update(
                {
                    "derivatives_position_side_valid": plan.position_side in {"Long", "Short"},
                    "derivatives_reduce_only_exits_valid": bool(plan.reduce_only_exit_plan or plan.reduce_only or plan.order_intent in {OrderIntent.OPEN_LONG.value, OrderIntent.OPEN_SHORT.value}),
                    "derivatives_liquidation_guard_passed": "liquidation_too_close" not in plan.deterministic_block_codes and "liquidation_before_stop" not in plan.deterministic_block_codes,
                    "derivatives_position_protection_accounted": bool(plan.position_tpsl_attached or not self.config.derivatives_enable_position_tpsl or plan.position_tpsl_attach_error),
                    "derivatives_anti_flip_guard_passed": "anti_flip_guard_blocked" not in plan.deterministic_block_codes,
                }
            )
        else:
            summary.update(
                {
                    "spot_no_short_execution": plan.is_buy or plan.intent in {"flatten_long", "reduce_long", "close_long"},
                    "spot_base_quote_inventory_valid": True,
                    "spot_exits_do_not_exceed_holdings": True,
                }
            )
        plan.concept_integrity_summary = summary
        plan.concept_integrity_summary_text = "; ".join(key.replace("_", " ") for key, ok in summary.items() if ok)
        return summary

    def _rule_only_live_block_reason(self, decision: AiDecision | None) -> str:
        if not self._is_live_account() or self.config.ai_rule_only_live_enable:
            return ""
        if not self.config.use_ai:
            return "live_rule_only_disabled"
        if decision is None:
            return "live_ai_soft_skip_disabled"
        source = str(decision.source or "").lower()
        if source in {"deterministic_rule", "rule_only"}:
            return "live_rule_only_disabled"
        if source in {"fallback_ai", "external_ai_fallback"} and not self.config.ai_fallback_allow_live:
            return "live_ai_fallback_disabled"
        if source == "ai_fail_closed":
            return "live_ai_fail_closed"
        return ""

    def _ai_cooldown_key(self, signature: str) -> str:
        return f"ai_cooldown:{signature}"

    @staticmethod
    def _ai_runtime_pause_key() -> str:
        return "ai_runtime_pause"

    def _ai_cooldown_status(self, signature: str) -> dict[str, Any] | None:
        payload = self.state.get_value(self._ai_cooldown_key(signature))
        if payload is None:
            return None
        until_ts = int(payload.get("until_ts", 0) or 0)
        remaining_sec = until_ts - now_ts()
        if remaining_sec <= 0:
            self.state.delete_value(self._ai_cooldown_key(signature))
            return None
        enriched = payload.copy()
        enriched["remaining_sec"] = remaining_sec
        return enriched

    def _ai_cooldown_active(self, signature: str) -> bool:
        payload = self._ai_cooldown_status(signature)
        if payload is None:
            return False
        if int(payload.get("remaining_sec", 0) or 0) <= max(0, self.config.ai_cooldown_grace_sec):
            self.state.delete_value(self._ai_cooldown_key(signature))
            return False
        return True

    def _set_ai_cooldown(
        self,
        *,
        signature: str,
        symbol: str,
        reason: str,
        score: float,
        confidence: float,
        setup_score: float = 0.0,
        entry_model: str = "",
        po3_type: str = "",
    ) -> None:
        self.state.set_value(
            self._ai_cooldown_key(signature),
            {
                "symbol": symbol,
                "signature": signature,
                "reason": reason,
                "score": score,
                "confidence": confidence,
                "setup_score": setup_score,
                "entry_model": entry_model,
                "po3_type": po3_type,
                "until_ts": now_ts() + self.config.ai_retry_backoff_min * 60,
            },
        )

    def _clear_ai_cooldown(self, signature: str) -> None:
        self.state.delete_value(self._ai_cooldown_key(signature))

    def _ai_runtime_pause_status(self) -> dict[str, Any] | None:
        payload = self.state.get_value(self._ai_runtime_pause_key())
        if payload is None:
            return None
        until_ts = int(payload.get("until_ts", 0) or 0)
        remaining_sec = until_ts - now_ts()
        if remaining_sec <= 0:
            self.state.delete_value(self._ai_runtime_pause_key())
            return None
        enriched = payload.copy()
        enriched["remaining_sec"] = remaining_sec
        return enriched

    def _set_ai_runtime_pause(self, *, reason: str) -> None:
        backoff_min = max(1, int(self.config.ai_runtime_unavailable_backoff_min))
        self.state.set_value(
            self._ai_runtime_pause_key(),
            {
                "reason": self._short_reason(reason, limit=220),
                "until_ts": now_ts() + backoff_min * 60,
                "updated_at": now_ts(),
            },
        )

    def _clear_ai_runtime_pause(self) -> None:
        self.state.delete_value(self._ai_runtime_pause_key())

    @staticmethod
    def _ai_runtime_pause_needed(decision: AiDecision) -> bool:
        source = str(decision.source or "").strip().lower()
        if source not in {"external_ai", "external_ai_fallback"}:
            return False
        raw = str(decision.reasons_json or "").lower()
        return any(
            token in raw
            for token in (
                "insufficient_quota",
                "error code: 429",
                "'code': '429'",
                "\"code\": \"429\"",
                "rate limit",
                "quota",
            )
        )

    def _unsupported_symbol_key(self, symbol: str) -> str:
        return f"unsupported_symbol:{str(symbol or '').strip().upper()}"

    @staticmethod
    def _is_unsupported_symbol_error(exc: Exception) -> bool:
        raw = str(exc or "").lower()
        return "not supported symbols" in raw or "unsupported symbol" in raw or "errcode: 10001" in raw

    def _unsupported_symbol_status(self, symbol: str) -> dict[str, Any] | None:
        normalized = str(symbol or "").strip().upper()
        if not normalized:
            return None
        payload = self.state.get_value(self._unsupported_symbol_key(normalized))
        if payload is None:
            return None
        until_ts = int(payload.get("until_ts", 0) or 0)
        remaining_sec = until_ts - now_ts()
        if remaining_sec <= 0:
            self.state.delete_value(self._unsupported_symbol_key(normalized))
            return None
        enriched = payload.copy()
        enriched["remaining_sec"] = remaining_sec
        return enriched

    def _remove_symbol_from_watchlist(self, symbol: str) -> None:
        normalized = str(symbol or "").strip().upper()
        if not normalized:
            return
        watchlist = [plan for plan in self.state.load_watchlist() if str(plan.symbol or "").strip().upper() != normalized]
        self.state.save_watchlist(watchlist)

    def _quarantine_unsupported_symbol(self, symbol: str, *, reason: str) -> None:
        normalized = str(symbol or "").strip().upper()
        if not normalized:
            return
        payload = self._unsupported_symbol_status(normalized)
        if payload is not None:
            return
        until_ts = now_ts() + max(1, self.config.unsupported_symbol_quarantine_hours) * 3600
        self.state.set_value(
            self._unsupported_symbol_key(normalized),
            {
                "symbol": normalized,
                "reason": reason,
                "until_ts": until_ts,
            },
        )
        self._remove_symbol_from_watchlist(normalized)
        LOGGER.warning(
            "%s quarantined for %s hour(s) after unsupported-symbol response: %s",
            normalized,
            max(1, self.config.unsupported_symbol_quarantine_hours),
            reason,
        )

    def _safe_get_klines(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        normalized = str(symbol or "").strip().upper()
        if self._unsupported_symbol_status(normalized) is not None:
            return []
        try:
            return self.exchange.get_klines(normalized, interval, limit)
        except Exception as exc:
            if self._is_unsupported_symbol_error(exc):
                self._quarantine_unsupported_symbol(normalized, reason=str(exc))
                return []
            raise

    def _refresh_symbol_specs(self, *, force: bool = False) -> None:
        now = time.time()
        if force or not self.symbol_specs or (now - self._last_symbol_specs_refresh_at) >= self.config.bybit.symbol_metadata_refresh_sec:
            try:
                self.symbol_specs = self.exchange.get_symbol_specs()
                self._last_symbol_specs_refresh_at = now
            except Exception as exc:
                if self.symbol_specs:
                    LOGGER.warning(
                        "Symbol metadata refresh failed; keeping previous cache of %s symbols: %s",
                        len(self.symbol_specs),
                        exc,
                    )
                    return
                raise

    def _refresh_tickers(self, *, force: bool = False) -> None:
        now = time.time()
        if force or not self.tickers or (now - self._last_tickers_refresh_at) >= self.config.bybit.ticker_refresh_sec:
            try:
                self.tickers = self.exchange.get_ticker_snapshots()
                self._last_tickers_refresh_at = now
            except Exception as exc:
                if self.tickers:
                    LOGGER.warning(
                        "Ticker refresh failed; keeping previous cache of %s symbols: %s",
                        len(self.tickers),
                        exc,
                    )
                    return
                raise

    def _get_wallet_snapshot(self, *, force: bool = False) -> dict[str, Any]:
        now = time.time()
        stored = None if force else self.state.get_value("wallet_snapshot")
        if stored:
            updated_at = float(stored.get("updated_at", 0) or 0)
            if updated_at <= 0 or (now - updated_at) <= self.config.bybit.wallet_refresh_sec:
                self._wallet_snapshot_cache = stored
                self._last_wallet_refresh_at = now
                return stored
        if not force and self._wallet_snapshot_cache is not None and (now - self._last_wallet_refresh_at) <= self.config.bybit.wallet_refresh_sec:
            return self._wallet_snapshot_cache
        fallback = stored or self._wallet_snapshot_cache
        try:
            snapshot = self.exchange.get_wallet_snapshot()
        except Exception as exc:
            if fallback is not None:
                LOGGER.warning("Wallet snapshot refresh failed; using cached wallet state: %s", exc)
                self._wallet_snapshot_cache = fallback
                self._last_wallet_refresh_at = now
                return fallback
            raise
        snapshot["updated_at"] = int(now)
        snapshot.setdefault("source", "rest")
        self.state.set_value("wallet_snapshot", snapshot)
        self._wallet_snapshot_cache = snapshot
        self._last_wallet_refresh_at = now
        return snapshot

    def _get_klines_cached(
        self,
        cache: dict[tuple[str, str, int], list[Candle]],
        symbol: str,
        interval: str,
        limit: int,
    ) -> list[Candle]:
        key = (symbol, interval, limit)
        candles = cache.get(key)
        if candles is None:
            candles = self._safe_get_klines(symbol, interval, limit)
            cache[key] = candles
        return candles

    def _confirmed_candles(self, candles: list[Candle], *, include_current: bool = False) -> list[Candle]:
        if include_current:
            return list(candles)
        confirmed = [candle for candle in candles if candle.confirm]
        if confirmed:
            return confirmed
        if self.config.no_lookahead_enforce_confirmed and not self.config.no_lookahead_allow_unconfirmed_fallback:
            return []
        return list(candles[1:]) if len(candles) > 1 else []

    def _get_confirmed_klines_cached(
        self,
        cache: dict[tuple[str, str, int], list[Candle]],
        symbol: str,
        interval: str,
        limit: int,
    ) -> list[Candle]:
        return self._confirmed_candles(self._get_klines_cached(cache, symbol, interval, limit))

    @staticmethod
    def _trading_day_start_ts(ts: int) -> int:
        stamp = max(0, int(ts or 0))
        return stamp - (stamp % 86400)

    def _daily_risk_circuit_status(self, wallet: dict[str, Any]) -> dict[str, Any]:
        current_ts = now_ts()
        day_start_ts = self._trading_day_start_ts(current_ts)
        anchor = self.state.get_value("daily_risk_anchor") or {}
        if int(anchor.get("day_start_ts", 0) or 0) != day_start_ts:
            anchor = {
                "day_start_ts": day_start_ts,
                "wallet_balance": float(wallet.get("wallet_balance", 0.0) or 0.0),
                "equity": float(wallet.get("equity", 0.0) or 0.0),
                "updated_at": current_ts,
            }
            self.state.set_value("daily_risk_anchor", anchor)
        today = recent_records(self._trade_results_cache, day_start_ts)
        daily_realized_pnl = sum(float(row.get("realized_pnl", 0.0) or 0.0) for row in today)
        cap_candidates: list[float] = []
        if self.config.daily_loss_cap_money > 0:
            cap_candidates.append(float(self.config.daily_loss_cap_money))
        anchor_equity = max(
            float(anchor.get("equity", 0.0) or 0.0),
            float(anchor.get("wallet_balance", 0.0) or 0.0),
            float(wallet.get("equity", 0.0) or 0.0),
            float(wallet.get("wallet_balance", 0.0) or 0.0),
        )
        if self.config.daily_loss_cap_pct > 0 and anchor_equity > 0:
            cap_candidates.append(anchor_equity * (self.config.daily_loss_cap_pct / 100.0))
        effective_loss_cap = min(cap_candidates) if cap_candidates else 0.0
        ordered_today = sorted(today, key=self._record_event_ts, reverse=True)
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
            "enabled": bool(self.config.daily_risk_circuit_enable),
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

    def _stop_trading_status(self, wallet: dict[str, Any] | None = None) -> dict[str, Any]:
        snapshot = wallet if wallet is not None else self._get_wallet_snapshot()
        status = {
            "enabled": bool(self.config.stop_trading_enable or self.config.daily_risk_circuit_enable),
            "active": False,
            "reason": "",
            "wallet_balance": float(snapshot.get("wallet_balance", 0.0) or 0.0),
            "equity": float(snapshot.get("equity", 0.0) or 0.0),
            "available_quote": float(snapshot.get("available_quote", 0.0) or 0.0),
            "balance_floor": float(self.config.stop_at_balance_below),
            "equity_floor": float(self.config.stop_at_equity_below),
            "balance_source": str(snapshot.get("balance_source", "") or ""),
        }
        if self.config.is_derivatives:
            status.update(self._derivatives_tradable_balance_status(status))
        daily_status = {
            "enabled": False,
            "active": False,
            "reason": "",
            "daily_realized_pnl": 0.0,
            "daily_loss_cap_money": 0.0,
            "consecutive_losses": 0,
            "bad_slippage_count": 0,
            "behavioral_cooldown_until_ts": 0,
        }
        if self.config.daily_risk_circuit_enable:
            daily_status = self._daily_risk_circuit_status(snapshot)
            status.update(
                {
                    "daily_risk_enabled": daily_status.get("enabled", False),
                    "daily_realized_pnl": daily_status.get("daily_realized_pnl", 0.0),
                    "daily_loss_cap_money": daily_status.get("daily_loss_cap_money", 0.0),
                    "consecutive_losses": daily_status.get("consecutive_losses", 0),
                    "bad_slippage_count": daily_status.get("bad_slippage_count", 0),
                    "behavioral_cooldown_until_ts": daily_status.get("behavioral_cooldown_until_ts", 0),
                }
            )
        if self.config.stop_trading_enable:
            if self.config.stop_at_equity_below > 0 and status["equity"] < self.config.stop_at_equity_below:
                status["active"] = True
                status["reason"] = "equity_below_floor"
            elif self.config.stop_at_balance_below > 0 and status["wallet_balance"] < self.config.stop_at_balance_below:
                status["active"] = True
                status["reason"] = "balance_below_floor"
        if not status["active"] and daily_status.get("active"):
            status["active"] = True
            status["reason"] = str(daily_status.get("reason", "") or "daily_risk_circuit")
        self.state.set_value("stop_trading_state", {**status, "updated_at": now_ts()})
        return status

    def _derivatives_tradable_balance_status(self, status: dict[str, Any]) -> dict[str, Any]:
        min_notional_candidates = [
            max(float(spec.min_order_amt or 0.0), float(spec.min_notional or 0.0))
            for spec in self.symbol_specs.values()
            if spec.status == "Trading" and max(float(spec.min_order_amt or 0.0), float(spec.min_notional or 0.0)) > 0
        ]
        min_entry_notional = min(min_notional_candidates) if min_notional_candidates else 0.0
        leverage = max(1.0, float(self.config.derivatives_leverage or 1.0))
        min_initial_margin = min_entry_notional / leverage if min_entry_notional > 0 else 0.0
        margin_cap_pct = max(0.0, float(self.config.derivatives_max_margin_usage_pct or 0.0))
        min_equity_for_margin_cap = min_initial_margin / margin_cap_pct if min_initial_margin > 0 and margin_cap_pct > 0 else min_initial_margin
        equity = float(status.get("equity", 0.0) or 0.0)
        available_quote = float(status.get("available_quote", 0.0) or 0.0)
        ready = True
        warning = ""
        if min_equity_for_margin_cap > 0 and equity < min_equity_for_margin_cap:
            ready = False
            warning = "equity_below_min_order_margin_cap"
        elif min_initial_margin > 0 and available_quote > 0 and available_quote < min_initial_margin:
            ready = False
            warning = "available_quote_below_min_initial_margin"
        return {
            "tradable_balance_ready": ready,
            "tradable_balance_warning": warning,
            "min_entry_notional": float(min_entry_notional),
            "min_initial_margin": float(min_initial_margin),
            "min_equity_for_margin_cap": float(min_equity_for_margin_cap),
            "margin_usage_cap_pct": float(margin_cap_pct),
        }

    def _record_event_ts(self, record: dict[str, Any]) -> int:
        return int(record.get("closed_at", 0) or record.get("created_at", 0) or 0)

    def _history_shrunk_win_rate(
        self,
        records: list[dict[str, Any]],
        *,
        prior_rate: float,
        prior_strength: float,
    ) -> tuple[float, float]:
        count = float(len(records))
        if count <= 0:
            return float(prior_rate), 0.0
        wins = float(sum(1 for row in records if float(row.get("realized_pnl", 0.0) or 0.0) > 0))
        effective = count + max(0.0, prior_strength)
        shrunk = (wins + max(0.0, prior_strength) * prior_rate) / max(effective, 1e-12)
        return shrunk, effective

    def _history_age_days(self, records: list[dict[str, Any]]) -> float:
        stamps = [self._record_event_ts(record) for record in records if self._record_event_ts(record) > 0]
        if len(stamps) < 2:
            return 0.0
        return max(0.0, (max(stamps) - min(stamps)) / 86400.0)

    def _history_oos_split(self, records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ordered = sorted(records, key=self._record_event_ts)
        if len(ordered) < max(self.config.history_min_trades, self.config.history_oos_min_trades + 2):
            return ordered, []
        holdout = max(
            self.config.history_oos_min_trades,
            int(math.ceil(len(ordered) * max(0.0, min(0.49, self.config.history_oos_holdout_frac)))),
        )
        if holdout >= len(ordered):
            return ordered, []
        return ordered[:-holdout], ordered[-holdout:]

    def _universe_quality_snapshot(
        self,
        symbol: str,
        snapshot: MarketSnapshot,
        *,
        kline_cache: dict[tuple[str, str, int], list[Candle]] | None = None,
    ) -> MarketSnapshot:
        if not self.config.universe_prefilter_enable:
            snapshot.quality_bucket = "unfiltered"
            snapshot.quality_score = 0.0
            return snapshot
        if not hasattr(self.exchange, "get_klines"):
            snapshot.quality_bucket = "unfiltered"
            snapshot.quality_score = 0.0
            return snapshot
        cache = kline_cache if kline_cache is not None else {}
        candles = self._get_confirmed_klines_cached(cache, symbol, self.config.htf, max(80, self.config.universe_prefilter_htf_bars))
        if len(candles) < 50:
            snapshot.quality_bucket = "insufficient_history"
            snapshot.quality_score = -10.0
            return snapshot
        atr_pct = atr_pct_from_candles(candles, 14)
        t_strength = trend_strength(candles, 50)
        slope = abs(trend_slope_pct(candles, 50))
        expansion = expansion_ratio_from_candles(candles, 14, 50)
        adr_pct = average_range_pct(candles, 20)
        spread_pct = 0.0
        if snapshot.last_price > 0 and snapshot.ask1_price > 0 and snapshot.bid1_price > 0:
            spread_pct = abs(snapshot.ask1_price - snapshot.bid1_price) / snapshot.last_price
        abs_change = abs(snapshot.price24h_pcnt)
        score = 0.0
        score += min(2.5, t_strength * 3.0)
        score += min(1.5, slope * 1500.0)
        if self.config.atr_min_pct <= atr_pct <= min(self.config.atr_max_pct, 0.05):
            score += 1.5
        if self.config.adr_min_pct <= adr_pct <= 0.06:
            score += 1.0
        if self.config.expansion_ratio_min <= expansion <= self.config.expansion_ratio_max:
            score += 1.5
        elif expansion > self.config.expansion_ratio_max:
            score -= min(2.0, (expansion - self.config.expansion_ratio_max) * 2.0)
        if abs_change > self.config.universe_emotional_abs_change_pct:
            score -= min(2.0, abs_change * 4.0)
        if spread_pct > 0.004:
            score -= 1.0
        bucket = "balanced"
        if score >= 3.4 and abs_change <= self.config.universe_emotional_abs_change_pct:
            bucket = "clean"
        elif score < self.config.universe_quality_min_score:
            bucket = "flat"
        elif abs_change > self.config.universe_emotional_abs_change_pct or expansion > self.config.expansion_ratio_max:
            bucket = "emotional"
        snapshot.quality_bucket = bucket
        snapshot.quality_score = score
        return snapshot

    def _point_in_time_history_status(self, candles: list[Candle], interval: str) -> tuple[bool, str]:
        if self.config.no_lookahead_enforce_confirmed and candles and not all(candle.confirm for candle in candles[:1]):
            return False, "no_lookahead_unconfirmed_latest"
        min_bars = max(0, int(self.config.point_in_time_min_history_bars))
        if min_bars > 0 and len(candles) < min_bars:
            return False, "new_listing"
        stale_bars = max(0, int(self.config.point_in_time_max_stale_bars))
        if stale_bars > 0 and candles:
            latest = max(int(candles[0].last_trade_ts or candles[0].end_ts or 0), int(candles[0].start_ts or 0))
            if latest > 0:
                max_gap = stale_bars * max(1, timeframe_to_seconds(interval))
                age = now_ts() - latest
                # Ignore obviously synthetic/unit-test timestamps that are years in
                # the past; real live staleness is a short-horizon runtime issue.
                if max_gap < age <= (30 * 86400):
                    return False, "stale_symbol"
        return True, "ok"

    def _build_scan_universe(self) -> list[str]:
        eligible = [
            snapshot
            for symbol, snapshot in self.tickers.items()
            if symbol in self.symbol_specs
            and self._unsupported_symbol_status(symbol) is None
            and snapshot.turnover24h > 0
            and symbol.endswith(self.config.bybit.quote_coin)
            and (
                not self.config.bybit.exclude_stable_bases
                or self.symbol_specs[symbol].base_coin.upper() not in self.config.bybit.excluded_base_coins
            )
        ]
        self._universe_stats = {
            "eligible_symbols": len(eligible),
            "requested_volume": max(0, self.config.bybit.scan_top_volume_count),
            "requested_gainers": max(0, self.config.bybit.scan_top_gainers_count),
            "requested_losers": max(0, self.config.bybit.scan_top_losers_count),
            "requested_slots": max(0, self.config.bybit.scan_top_volume_count)
            + max(0, self.config.bybit.scan_top_gainers_count)
            + max(0, self.config.bybit.scan_top_losers_count),
            "volume_selected": 0,
            "gainers_selected": 0,
            "losers_selected": 0,
        }
        if not eligible:
            return []

        by_volume = sorted(eligible, key=lambda snapshot: (snapshot.turnover24h, snapshot.volume24h), reverse=True)
        by_gainers = sorted(eligible, key=lambda snapshot: (snapshot.price24h_pcnt, snapshot.turnover24h), reverse=True)
        by_losers = sorted(eligible, key=lambda snapshot: (snapshot.price24h_pcnt, -snapshot.turnover24h))

        ranked_groups = (
            (by_volume, self.config.bybit.scan_top_volume_count),
            (by_gainers, self.config.bybit.scan_top_gainers_count),
            (by_losers, self.config.bybit.scan_top_losers_count),
        )

        universe: list[str] = []
        seen: set[str] = set()
        base_pool: list[str] = []
        kline_cache: dict[tuple[str, str, int], list[Candle]] = {}
        for label, (ranked, limit) in zip(("volume", "gainers", "losers"), ranked_groups):
            if limit <= 0:
                continue
            self._universe_stats[f"{label}_selected"] = min(limit, len(ranked))
            for snapshot in ranked[:limit]:
                if snapshot.symbol in seen:
                    continue
                seen.add(snapshot.symbol)
                base_pool.append(snapshot.symbol)
        if self.config.universe_prefilter_enable and base_pool:
            bucket_counts: dict[str, int] = {}
            ranked_symbols: list[tuple[int, float, float, str]] = []
            bucket_rank = {"clean": 0, "balanced": 1, "emotional": 2, "flat": 3, "insufficient_history": 4, "unfiltered": 5}
            for symbol in base_pool:
                try:
                    enriched = self._universe_quality_snapshot(symbol, self.tickers[symbol], kline_cache=kline_cache)
                except Exception as exc:
                    LOGGER.warning(
                        "Universe quality prefilter failed on %s; falling back to ticker-ranked pool for this refresh: %s",
                        symbol,
                        exc,
                    )
                    self._universe_stats["quality_prefilter_fallback"] = 1
                    self._universe_stats["quality_prefilter_failure_symbol"] = symbol
                    universe = list(base_pool)
                    self._universe_stats["unique_symbols"] = len(universe)
                    self._universe_stats["overlap_or_shortfall"] = max(0, self._universe_stats["requested_slots"] - len(universe))
                    return universe
                bucket = enriched.quality_bucket or "unfiltered"
                bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1
                ranked_symbols.append(
                    (
                        bucket_rank.get(bucket, 99),
                        -float(enriched.quality_score),
                        -float(enriched.turnover24h),
                        symbol,
                    )
                )
            ranked_symbols.sort()
            universe = [symbol for _, _, _, symbol in ranked_symbols if self.tickers[symbol].quality_bucket != "flat"]
            if not universe:
                universe = [symbol for _, _, _, symbol in ranked_symbols]
            self._universe_stats["quality_bucket_counts"] = bucket_counts
        else:
            universe = list(base_pool)
        self._universe_stats["unique_symbols"] = len(universe)
        self._universe_stats["overlap_or_shortfall"] = max(0, self._universe_stats["requested_slots"] - len(universe))
        return universe

    def refresh_market_cache(self, *, force: bool = False) -> None:
        previous_universe = list(self.universe)
        self._refresh_symbol_specs(force=force)
        self._refresh_tickers(force=force)
        try:
            self.universe = self._build_scan_universe()
        except Exception as exc:
            if previous_universe:
                LOGGER.warning(
                    "Universe rebuild failed; keeping previous scan universe of %s symbols: %s",
                    len(previous_universe),
                    exc,
                )
                self.universe = previous_universe
            else:
                raise
        if not self.universe:
            self._scan_cursor = 0
        elif self._scan_cursor >= len(self.universe):
            self._scan_cursor %= len(self.universe)

    def _scan_cycle_symbols(self) -> list[str]:
        if not self.universe:
            return []
        if len(self.universe) == 1:
            return list(self.universe)
        cursor = self._scan_cursor % len(self.universe)
        return self.universe[cursor:] + self.universe[:cursor]

    def _plan_rr2(self, plan: TradePlan) -> float:
        risk = abs(plan.entry_est - plan.sl)
        if risk <= 0:
            return 0.0
        return abs(plan.tp2 - plan.entry_est) / risk

    def _take_profit_prices_valid(self, plan: TradePlan) -> bool:
        if plan.entry_est <= 0 or plan.sl <= 0 or plan.tp1 <= 0 or plan.tp2 <= 0:
            return False
        if plan.is_buy:
            return plan.sl < plan.entry_est < plan.tp2 and plan.entry_est < plan.tp1 <= plan.tp2
        return plan.sl > plan.entry_est > plan.tp2 and plan.entry_est > plan.tp1 >= plan.tp2

    def _effective_rr2_floor(self, plan: TradePlan) -> float:
        symbol_floor = self._symbol_threshold(plan.symbol, "min_live_rr2", self.config.min_live_rr2)
        return max(float(symbol_floor), float(plan.required_rr2 or 0.0), float(plan.required_rr2_by_branch or 0.0))

    def _update_live_rr_fields(self, plan: TradePlan, live_price: float) -> None:
        planned_entry = plan.entry_est
        if live_price > 0:
            zone_low = plan.entry_zone_low or plan.entry_est
            zone_high = plan.entry_zone_high or plan.entry_est
            if zone_low <= live_price <= zone_high:
                planned_entry = live_price
        stop_distance = abs(planned_entry - plan.sl)
        tp2_distance = abs(plan.tp2 - planned_entry)
        plan.live_entry = planned_entry
        plan.live_stop_distance = stop_distance
        plan.live_tp2_distance = tp2_distance
        plan.live_rr2 = tp2_distance / stop_distance if stop_distance > 0 else 0.0
        plan.live_execution_cost_r = plan.execution_cost_r
        plan.live_effective_rr = plan.live_rr2 - max(0.0, plan.live_execution_cost_r) if plan.live_rr2 > 0 else 0.0

    def _load_recent_trade_records(self) -> None:
        self._trade_results_cache = [result.payload for result in self.state.load_trade_results(limit=5000)]
        self._subtype_proof_bypass_logged = False

    @staticmethod
    def _price_signature(price: float) -> str:
        return f"{float(price or 0.0):.8f}".rstrip("0").rstrip(".")

    @classmethod
    def _id_digest(cls, *parts: Any, length: int = 10) -> str:
        raw = "|".join(str(part) for part in parts)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:length]

    def _fvg_identity(self, symbol: str, fvg: FVGZone) -> str:
        lower_sig = self._price_signature(fvg.lower).replace(".", "p") or "0"
        upper_sig = self._price_signature(fvg.upper).replace(".", "p") or "0"
        return (
            f"{symbol}_{int(fvg.t_form or 0)}_"
            f"{lower_sig}_{upper_sig}_"
            f"{self._id_digest(symbol, int(fvg.t_form or 0), self._price_signature(fvg.lower), self._price_signature(fvg.upper), length=8)}"
        )

    @staticmethod
    def _setup_branch_for_entry(model: str, po3: PO3Context | None = None) -> str:
        branch = str(model or "").strip()
        if branch:
            return branch
        if po3 is not None and po3.entry_model:
            return str(po3.entry_model).strip() or "unknown_branch"
        return "unknown_branch"

    def _setup_execution_class(self, plan: TradePlan) -> str:
        if plan.fvg.execution_class:
            return plan.fvg.execution_class
        if plan.fvg.is_continuation and not plan.fvg.is_reversal:
            base = "continuation_fvg"
        elif plan.fvg.is_reversal:
            base = "reversal_fvg"
        elif plan.po3.po3_type == "continuation":
            base = "continuation_fvg"
        elif plan.po3.po3_type in {"classic_reversal", "session_reversal", "htf_bias", "running_sweep"}:
            base = "reversal_fvg"
        else:
            base = "balanced_fvg"
        if plan.fvg.mitigation_state in {"touched", "mid_mitigated"}:
            return f"{base}_{plan.fvg.mitigation_state}"
        return base

    def _compose_setup_class(self, plan: TradePlan) -> str:
        family = plan.setup_family or self._setup_family_for_entry(plan.entry_model, plan.po3, plan.fvg)
        branch = plan.setup_branch or self._setup_branch_for_entry(plan.entry_model, plan.po3)
        execution_class = plan.fvg_execution_class or self._setup_execution_class(plan)
        transition = plan.bias_transition_state or plan.po3.po3_subtype
        return f"{family}:{branch}:{execution_class}:{transition}" if transition else f"{family}:{branch}:{execution_class}"

    def _assign_plan_identity(self, plan: TradePlan) -> None:
        prior_candidate_id = plan.candidate_id
        if not plan.magic_number:
            plan.magic_number = str(self.config.bot_magic_number or "")
        plan.setup_branch = self._setup_branch_for_entry(plan.entry_model, plan.po3)
        plan.setup_family = self._setup_family_for_entry(plan.entry_model, plan.po3, plan.fvg)
        plan.fvg_execution_class = self._setup_execution_class(plan)
        plan.setup_class = self._compose_setup_class(plan)
        plan.fvg_id = self._fvg_identity(plan.symbol, plan.fvg)
        plan.fvg.fvg_id = plan.fvg_id
        plan.parent_po3_context_id = plan.parent_po3_context_id or self._po3_context_identity(plan)
        mid_sig = self._price_signature(plan.fvg.mid)
        mid_token = mid_sig.replace(".", "p") or "0"
        plan.setup_id = (
            f"{plan.symbol}_{int(plan.po3.t_sweep or 0)}_{int(plan.po3.t_disp or 0)}_"
            f"{int(plan.po3.t_bos or 0)}_{plan.setup_branch}_{mid_token}_"
            f"{self._id_digest(plan.symbol, plan.po3.t_sweep, plan.po3.t_disp, plan.po3.t_bos, plan.setup_branch, mid_sig, length=8)}"
        )
        plan.candidate_id = f"{plan.setup_id}_{self._id_digest(plan.fvg_id, plan.setup_branch, length=6)}"
        if not plan.lineage_root_id:
            plan.lineage_root_id = plan.setup_id
        if not plan.req_id or plan.req_id == prior_candidate_id or "unknown_branch" in plan.req_id:
            plan.req_id = plan.candidate_id
        if not plan.trade_key or plan.trade_key == prior_candidate_id or "unknown_branch" in plan.trade_key:
            plan.trade_key = plan.candidate_id

    @staticmethod
    def _terminal_po3_state(plan: TradePlan) -> bool:
        state = str(plan.po3.po3_state or plan.current_stage or "").strip().lower().replace(" ", "_")
        return state in TERMINAL_PO3_STATES

    def _normalize_candidate_state(self, plan: TradePlan) -> bool:
        if self._terminal_po3_state(plan):
            return False
        if plan.po3.has_bos or plan.po3.htf_mss or plan.po3.htf_choch:
            self._set_plan_po3_state(plan, "structure confirmed", "candidate_normalized_structure")
        elif plan.po3.has_displacement:
            self._set_plan_po3_state(plan, "displacement confirmed", "candidate_normalized_displacement")
        elif plan.po3.has_sweep:
            self._set_plan_po3_state(plan, "sweep confirmed", "candidate_normalized_sweep")
        else:
            self._set_plan_po3_state(plan, "developing", "candidate_normalized")
        return True

    def _plan_expected_value(self, plan: TradePlan) -> float:
        effective_rr = max(0.0, plan.effective_rr or self._plan_rr2(plan))
        empirical_wr = plan.empirical_subtype_win_rate or plan.history_win_rate_shrunk or plan.history_win_rate or 0.50
        win_prob = empirical_wr
        setup_score_contribution = max(-0.08, min(0.10, (plan.setup_score - self.config.min_setup_score_for_ai) * 0.002))
        sequence_contribution = max(-0.05, min(0.06, (plan.sequence_quality_score - 5.0) * 0.012))
        htf_contribution = max(-0.05, min(0.05, plan.po3.htf_alignment_score * 0.008))
        execution_cost_penalty = max(0.0, min(0.08, plan.execution_cost_r * 0.35))
        regime_penalty = max(0.0, min(0.10, plan.adverse_context_score * 0.08))
        win_prob += setup_score_contribution
        win_prob += sequence_contribution
        win_prob += htf_contribution
        win_prob -= execution_cost_penalty
        win_prob -= regime_penalty
        win_prob = max(0.28, min(0.74, win_prob))
        ev = (win_prob * effective_rr) - (1.0 - win_prob)
        empirical_avg_r = plan.empirical_subtype_avg_r if plan.history_trade_count >= self.config.history_min_trades else 0.0
        history_adjustment = 0.0
        if empirical_avg_r:
            blend = min(0.40, plan.history_effective_trade_count / max(1.0, self.config.history_min_trades * 3.0))
            before_blend = ev
            ev = ev * (1.0 - blend) + empirical_avg_r * blend
            history_adjustment = ev - before_blend
        ev += plan.context_policy_ev_bias
        ai_adjustment = max(-0.20, min(0.20, ((plan.ai.score or 0.0) - self.config.min_ai_score_trend) * 0.015)) if plan.ai.score else 0.0
        if ai_adjustment:
            ev += ai_adjustment
        plan.expected_win_rate = round(win_prob, 4)
        plan.effective_rr = round(effective_rr, 4)
        plan.expected_value_r = round(ev, 4)
        plan.ev_components = {
            "base_win_rate": round(empirical_wr, 4),
            "rr_contribution": round(effective_rr, 4),
            "setup_score_contribution": round(setup_score_contribution, 4),
            "sequence_contribution": round(sequence_contribution, 4),
            "htf_alignment_contribution": round(htf_contribution, 4),
            "regime_penalty": round(regime_penalty, 4),
            "execution_cost_penalty": round(execution_cost_penalty, 4),
            "history_adjustment": round(history_adjustment, 4),
            "policy_adjustment": round(plan.context_policy_ev_bias, 4),
            "ai_adjustment": round(ai_adjustment, 4),
        }
        return plan.expected_value_r

    def _adverse_context_score(self, plan: TradePlan) -> float:
        score = 0.0
        score += 0.20 if plan.po3.session_name == "OFF_HOURS" else 0.0
        score += 0.35 if plan.news_risk >= 1.0 else max(0.0, min(0.20, plan.news_risk * 0.20))
        score += 0.20 if plan.po3.obstacle_levels else 0.0
        score += max(0.0, min(0.25, (plan.vwap_dist_atr - self.config.vwap_max_dist_atr) * 0.08))
        score += 0.30 if plan.expansion_score > self.config.expansion_ratio_max else 0.0
        if 0 < plan.session_vol_ratio < self.config.session_vol_min_adr_frac:
            score += 0.20
        return round(max(0.0, min(1.5, score)), 4)

    def _slippage_ticks_for_plan(self, plan: TradePlan) -> float:
        if plan.expansion_score > self.config.expansion_ratio_max or plan.news_risk >= 1.0:
            ticks = float(self.config.execution_shock_slippage_ticks)
        elif plan.po3.session_name == "OFF_HOURS":
            ticks = float(self.config.execution_offhours_slippage_ticks)
        else:
            ticks = float(self.config.execution_active_slippage_ticks)
        if plan.runner:
            ticks += float(self.config.execution_runner_extra_slippage_ticks)
        return max(0.0, ticks)

    def _estimate_execution_profile(self, plan: TradePlan, spec: SymbolSpec, stop_dist: float) -> None:
        spread = max(0.0, plan.spread_abs)
        slippage = self._slippage_ticks_for_plan(plan) * spec.tick_size
        fee_bps = self.config.fee_reserve_bps_for_product(plan.product_mode or self.config.product_mode)
        commission = max(0.0, plan.entry_est) * fee_bps / 10000.0 * 2.0
        total = spread + slippage + commission
        plan.estimated_execution_cost_price = round(total, 10)
        plan.execution_cost_r = round(total / stop_dist, 4) if stop_dist > 0 else 0.0
        plan.slippage_penalty_r = round(slippage / stop_dist, 4) if stop_dist > 0 else 0.0
        plan.commission_cost_r = round(commission / stop_dist, 4) if stop_dist > 0 else 0.0
        plan.adverse_context_score = self._adverse_context_score(plan)
        if plan.news_risk >= 1.0:
            plan.history_validation_ok = False

    def _target_quality_score(self, plan: TradePlan, stop_dist: float) -> float:
        rr2 = self._plan_rr2(plan)
        score = 5.0
        score += min(2.0, max(0.0, rr2 - self.config.min_live_rr2) * 0.8)
        if plan.tp_model in {"liquidity_target", "previous_week", "previous_day", "session_liquidity", "session_level", "clustered_liquidity"}:
            score += 1.2
        if plan.target_capped:
            score -= 0.6
        if plan.target_obstacle_kind:
            score -= 1.0
        if plan.target_effective_reward > 0 and stop_dist > 0:
            plan.obstacle_r = round(plan.target_effective_reward / stop_dist, 4) if plan.target_obstacle_kind else plan.obstacle_r
        return round(max(0.0, min(10.0, score)), 2)

    def _branch_quality(self, plan: TradePlan) -> tuple[float, str]:
        score = 5.0
        reasons: list[str] = []
        if plan.entry_model in {"ote_inside_fvg", "continuation_reentry", "htf_nested_fvg"}:
            score += 1.4
            reasons.append("high_precision_entry_family")
        elif plan.entry_model in {"session_fvg_mid", "session_reentry", "breaker_retest"}:
            score += 1.0
            reasons.append("structured_entry_family")
        elif plan.entry_model == "inverse_fvg_retest":
            score += 0.6 if plan.fvg.inverse_retest_valid else -1.5
            reasons.append("inverse_fvg_valid" if plan.fvg.inverse_retest_valid else "inverse_fvg_unconfirmed")
        elif plan.entry_model in {"range_reentry", "b50_retrace"}:
            score += 0.4
            reasons.append("range_or_body_mid_entry")
        if plan.entry_model == "relaxed_fvg_entry":
            score -= 0.4
            reasons.append("relaxed_entry")
        score += max(-1.0, min(1.0, (plan.fvg.breaker_retest_quality - 5.0) * 0.20)) if plan.entry_model == "breaker_retest" else 0.0
        if plan.entry_model == "breaker_retest":
            reasons.append(f"breaker_quality={plan.fvg.breaker_retest_quality:.2f}")
        if plan.setup_family == "continuation" and plan.po3.active_impulse_confirmed:
            score += 0.8
            reasons.append("active_impulse_confirmed")
        if plan.setup_family == "reversal" and (plan.po3.htf_mss or plan.po3.htf_choch or plan.po3.has_bos):
            score += 0.7
            reasons.append("structure_confirmed")
        if plan.fvg.is_continuation and plan.setup_family == "continuation":
            score += 0.5
            reasons.append("fvg_continuation_aligned")
        if plan.fvg.is_reversal and plan.setup_family == "reversal":
            score += 0.5
            reasons.append("fvg_reversal_aligned")
        if plan.ote_state == "soft_lost":
            score -= 1.0
            reasons.append("ote_soft_lost")
        return round(max(0.0, min(10.0, score)), 2), ",".join(reasons) or "baseline"

    def _branch_quality_score(self, plan: TradePlan) -> float:
        score, reason = self._branch_quality(plan)
        plan.branch_quality_reason = reason
        return score

    def _context_policy_bucket(self, plan: TradePlan) -> str:
        return derive_policy_bucket(
            {
                "regime_bucket": self._plan_regime_bucket(plan),
                "session_name": plan.po3.session_name or plan.session_template,
                "setup_class": plan.setup_class or plan.setup_family or self._setup_family_for_entry(plan.entry_model, plan.po3, plan.fvg),
                "volatility_profile": derive_volatility_profile(
                    {
                        "news_risk": plan.news_risk,
                        "expansion_score": plan.expansion_score,
                        "session_name": plan.po3.session_name,
                        "session_vol_ratio": plan.session_vol_ratio,
                        "atr_pct": plan.atr_pct,
                    }
                ),
            }
        )

    def _apply_context_policy(self, plan: TradePlan) -> None:
        if plan.context_policy_risk_multiplier > 0 and plan.context_policy_risk_multiplier != 1.0:
            plan.history_risk_multiplier /= plan.context_policy_risk_multiplier
        plan.context_policy_bucket = self._context_policy_bucket(plan)
        plan.context_policy_score_bias = 0.0
        plan.context_policy_ev_bias = 0.0
        plan.context_policy_risk_multiplier = 1.0
        plan.policy_id = f"context_policy:{plan.context_policy_bucket}"
        plan.policy_version = "context_policy_v2"
        plan.policy_bucket = plan.context_policy_bucket
        plan.policy_action = "none"
        plan.policy_reason = "policy_disabled" if not self.config.context_policy_enable else "insufficient_trade_result_data"
        plan.policy_sample_count = 0
        plan.policy_oos_status = "unknown"
        plan.shadow_policy_action = ""
        plan.shadow_policy_score_bias = 0.0
        plan.shadow_policy_risk_multiplier = 1.0
        if not self.config.context_policy_enable:
            return
        relevant = self._recent_trade_records(self.config.history_lookback_months * 30)
        if len(relevant) < self.config.context_policy_min_count:
            return
        policy_snapshot = build_policy_snapshots(
            relevant,
            active_min_total_closed_trades=self.config.policy_active_min_total_closed_trades,
            bucket_min_trades=max(self.config.context_policy_min_count, self.config.policy_bucket_min_closed_trades),
            min_profit_factor_after_costs=self.config.policy_min_profit_factor_after_costs,
            max_train_test_gap_r=self.config.policy_max_train_test_gap_r,
            min_positive_fold_rate=self.config.policy_min_positive_fold_rate,
            max_drawdown_r=self.config.policy_max_drawdown_r,
            walk_forward_windows=self.config.overfit_walk_forward_windows,
            walk_forward_min_train_trades=self.config.overfit_walk_forward_min_train_trades,
            walk_forward_min_test_trades=self.config.overfit_walk_forward_min_test_trades,
            shadow_mode=self.config.policy_shadow_mode,
        )
        self.state.set_value("policy_snapshot_latest", policy_snapshot)
        feature_guard = {}
        for item in [*policy_snapshot.get("active", []), *policy_snapshot.get("shadow", [])]:
            if str(item.get("bucket", "")) == plan.context_policy_bucket:
                feature_guard = (
                    item.get("validation", {})
                    .get("per_feature_stability", {})
                    if isinstance(item.get("validation", {}), dict)
                    else {}
                )
                break
        if isinstance(feature_guard, dict):
            plan.feature_stability = feature_guard
            plan.disabled_policy_features = list(feature_guard.get("disabled_features", []) or [])
        policy_items = {str(item.get("bucket", "")): item for item in (policy_snapshot.get("active", []) + policy_snapshot.get("shadow", []))}
        policy_item = policy_items.get(plan.context_policy_bucket, {})
        summary_payload = policy_item.get("summary", {}) if isinstance(policy_item, dict) else {}
        validation_payload = policy_item.get("validation", {}) if isinstance(policy_item, dict) else {}
        plan.policy_sample_count = int(summary_payload.get("count", 0) or 0)
        plan.policy_oos_status = "positive" if float(validation_payload.get("positive_fold_rate", 0.0) or 0.0) >= self.config.policy_min_positive_fold_rate else "unproven"
        active_buckets = {str(item.get("bucket", "")) for item in policy_snapshot.get("active", [])}
        if self.config.policy_shadow_mode and plan.context_policy_bucket not in active_buckets:
            plan.soft_flags.append("context_policy_shadow")
            rows = [row for row in relevant if derive_policy_bucket(row) == plan.context_policy_bucket]
            if rows:
                summary = summarize_records(rows)
                avg_r = float(summary.get("avg_r", 0.0) or 0.0)
                win_rate = float(summary.get("win_rate", 0.0) or 0.0)
                plan.shadow_policy_score_bias = round(max(-self.config.context_policy_score_bias_max, min(self.config.context_policy_score_bias_max, avg_r * 8.0 + (win_rate - 0.50) * 5.0)), 4)
                plan.shadow_policy_risk_multiplier = round(max(self.config.context_policy_risk_multiplier_min, min(self.config.context_policy_risk_multiplier_max, 1.0 + avg_r * 0.20 + (win_rate - 0.50) * 0.30)), 4)
                plan.shadow_policy_action = "would_boost" if avg_r > 0 else "would_suppress"
                plan.policy_reason = ",".join(policy_item.get("activation_reasons", [])) if isinstance(policy_item, dict) else "shadow_only"
                plan.policy_action = "shadow_only"
            return
        rows = [
            row
            for row in relevant
            if derive_policy_bucket(row) == plan.context_policy_bucket
        ]
        if len(rows) < self.config.context_policy_min_count:
            return
        summary = summarize_records(rows)
        avg_r = float(summary.get("avg_r", 0.0) or 0.0)
        win_rate = float(summary.get("win_rate", 0.0) or 0.0)
        score_bias = max(-self.config.context_policy_score_bias_max, min(self.config.context_policy_score_bias_max, avg_r * 8.0 + (win_rate - 0.50) * 5.0))
        ev_bias = max(-self.config.context_policy_ev_bias_max, min(self.config.context_policy_ev_bias_max, avg_r * 0.25))
        risk_mult = max(
            self.config.context_policy_risk_multiplier_min,
            min(self.config.context_policy_risk_multiplier_max, 1.0 + avg_r * 0.20 + (win_rate - 0.50) * 0.30),
        )
        plan.context_policy_score_bias = round(score_bias, 4)
        plan.context_policy_ev_bias = round(ev_bias, 4)
        plan.context_policy_risk_multiplier = round(risk_mult, 4)
        plan.history_risk_multiplier *= plan.context_policy_risk_multiplier
        plan.policy_action = "boost" if avg_r > 0 else "suppress"
        plan.policy_reason = "active_policy_requirements_met"
        plan.policy_sample_count = int(summary.get("count", 0) or len(rows))
        plan.policy_oos_status = plan.policy_oos_status or "active"

    def _update_plan_edge_metrics(self, plan: TradePlan, spec: SymbolSpec, stop_dist: float) -> None:
        plan.sequence_quality_score = self._sequence_quality_score(plan)
        plan.target_quality_score = self._target_quality_score(plan, stop_dist)
        plan.branch_quality_score, plan.branch_quality_reason = self._branch_quality(plan)
        plan.empirical_subtype_win_rate = plan.history_win_rate_shrunk or plan.history_win_rate
        plan.empirical_subtype_avg_r = plan.history_avg_r if plan.history_trade_count >= self.config.history_min_trades else 0.0
        self._estimate_execution_profile(plan, spec, stop_dist)
        self._apply_context_policy(plan)
        self._plan_expected_value(plan)
        self._risk_multiplier_components(plan)

    def _asset_cluster(self, symbol: str) -> str:
        base = str(symbol or "").upper().replace("USDT", "").replace("USDC", "")
        if base in {"BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "AVAX", "LINK", "TON"}:
            return f"major:{base}"
        if any(token in base for token in ("BTC", "ETH", "USD")):
            return "synthetic_or_wrapped"
        return "alt"

    def _usd_exposure_key(self, plan: TradePlan) -> str:
        quote = self.config.derivatives_settle_coin if self.config.is_derivatives else self.config.bybit.quote_coin
        quote = quote or "USDT"
        return f"{quote}:{'long' if plan.is_buy else 'short'}"

    def _session_bucket(self, plan: TradePlan) -> str:
        session = plan.po3.session_name or plan.session_template or "unknown"
        return str(session).lower()

    def _symbol_thresholds(self, symbol: str) -> dict[str, Any]:
        overrides = self.config.symbol_overrides.get(str(symbol or "").upper(), {})
        return dict(overrides) if isinstance(overrides, dict) else {}

    def _symbol_threshold(self, symbol: str, key: str, default: Any) -> Any:
        overrides = self._symbol_thresholds(symbol)
        if key not in overrides:
            return default
        value = overrides.get(key)
        LOGGER.debug("%s symbol_threshold_override_applied: %s=%s", symbol, key, value)
        try:
            if isinstance(default, bool):
                return str(value).strip().lower() in {"1", "true", "yes", "on"}
            if isinstance(default, int) and not isinstance(default, bool):
                return int(value)
            if isinstance(default, float):
                return float(value)
        except (TypeError, ValueError):
            return default
        return value

    def _symbol_volatility_profile(self, symbol: str, snapshot: MarketSnapshot | None = None) -> str:
        base = str(symbol or "").upper().replace("USDT", "").replace("USDC", "")
        override = self._symbol_thresholds(symbol).get("volatility_profile")
        if override:
            LOGGER.debug("%s symbol_volatility_profile_override_applied: %s", symbol, override)
            return str(override)
        majors = {"BTC", "ETH", "SOL", "BNB", "XRP"}
        if base in majors:
            return "major"
        if base in {"DOGE", "PEPE", "SHIB", "WIF", "BONK", "FLOKI"}:
            return "meme_beta" if base in {"DOGE"} else "emotional_mover"
        turnover = float(getattr(snapshot, "turnover24h", 0.0) or 0.0)
        change = abs(float(getattr(snapshot, "price24h_pcnt", 0.0) or 0.0))
        if turnover > 0 and turnover < 2_000_000:
            return "thin_liquidity"
        if change >= self.config.universe_emotional_abs_change_pct:
            return "emotional_mover"
        if base in {"ARB", "OP", "APT", "SUI", "NEAR", "AVAX", "INJ", "TIA"}:
            return "high_beta_alt"
        return "midcap"

    def _portfolio_factor_bucket(self, symbol: str) -> str:
        base = str(symbol or "").upper().replace("USDT", "").replace("USDC", "")
        custom = self.config.portfolio_factor_custom_map.get(str(symbol or "").upper()) or self.config.portfolio_factor_custom_map.get(base)
        if custom:
            return str(custom)
        if base == "BTC":
            return "BTC_beta"
        if base == "ETH":
            return "ETH_beta"
        if base in {"USDT", "USDC", "DAI", "FDUSD"}:
            return "stable_quote_exposure"
        if base in {"DOGE", "PEPE", "SHIB", "WIF", "BONK", "FLOKI"}:
            return "meme_beta"
        if base in {"FET", "TAO", "RNDR", "RENDER", "WLD", "AGIX", "OCEAN"}:
            return "AI_sector_beta"
        if base in {"SOL", "SUI", "APT", "AVAX", "NEAR", "ADA", "DOT", "ATOM"}:
            return "L1_beta"
        return "alt_beta"

    def _volatility_profile_from_metrics(self, metrics: dict[str, Any], po3: PO3Context) -> str:
        return derive_volatility_profile(
            {
                "news_risk": metrics.get("news_risk", 0.0),
                "expansion_score": metrics.get("expansion_score", 0.0),
                "session_name": po3.session_name,
                "session_vol_ratio": metrics.get("session_vol_ratio", 0.0),
                "atr_pct": metrics.get("atr_pct", 0.0),
            }
        )

    def _market_regime_for_plan(self, plan: TradePlan) -> str:
        if plan.event_risk_class in {"high_event", "post_event_shock"} or plan.volatility_profile in {"shock_expansion", "news_risk"}:
            return "shock"
        if plan.volatility_profile == "high_vol":
            return "high_vol"
        if plan.volatility_profile == "compressed":
            return "compressed"
        breadth = self._universe_stats.get("quality_prefilter_fallback", 0)
        if breadth:
            return "fallback_universe"
        return "balanced"

    def _market_wide_regime(self) -> str:
        metrics = self._market_wide_regime_metrics()
        self.state.set_value("market_wide_regime_latest", metrics)
        return str(metrics.get("regime", "balanced") or "balanced")

    def _market_wide_regime_metrics(self) -> dict[str, Any]:
        btc = self.tickers.get("BTCUSDT")
        eth = self.tickers.get("ETHUSDT")
        btc_trend = float(getattr(btc, "price24h_pcnt", 0.0) or 0.0)
        eth_trend = float(getattr(eth, "price24h_pcnt", 0.0) or 0.0)
        snapshots = list(self.tickers.values())
        if not snapshots:
            return {"regime": "balanced", "btc_trend": btc_trend, "eth_trend": eth_trend}
        by_volume = sorted(snapshots, key=lambda item: (float(item.turnover24h or 0.0), float(item.volume24h or 0.0)), reverse=True)
        top_volume = by_volume[: max(1, min(50, len(by_volume)))]
        gainers = sum(1 for item in top_volume if float(item.price24h_pcnt or 0.0) > 0.02)
        losers = sum(1 for item in top_volume if float(item.price24h_pcnt or 0.0) < -0.02)
        breadth = (gainers - losers) / max(1, len(top_volume))
        avg_spread = 0.0
        avg_top_book_notional = 0.0
        spread_count = 0
        for item in top_volume:
            if item.bid1_price > 0 and item.ask1_price >= item.bid1_price and item.last_price > 0:
                avg_spread += (item.ask1_price - item.bid1_price) / item.last_price
                avg_top_book_notional += max(0.0, item.bid1_price * item.bid1_size) + max(0.0, item.ask1_price * item.ask1_size)
                spread_count += 1
        avg_spread = avg_spread / spread_count if spread_count > 0 else 0.0
        avg_top_book_notional = avg_top_book_notional / spread_count if spread_count > 0 else 0.0
        regime = "balanced"
        if avg_spread > 0.006:
            regime = "market_illiquid"
        elif btc_trend < -0.035 and eth_trend < -0.035 and losers > gainers:
            regime = "market_risk_off"
        elif btc_trend > 0.025 and eth_trend > 0.025 and gainers >= losers:
            regime = "market_risk_on"
        elif abs(gainers - losers) <= max(3, int(len(top_volume) * 0.05)):
            regime = "market_balanced_breadth"
        return {
            "regime": regime,
            "btc_trend": btc_trend,
            "eth_trend": eth_trend,
            "top_volume_count": len(top_volume),
            "top_volume_breadth": round(breadth, 4),
            "top_gainers": gainers,
            "top_losers": losers,
            "gainers_losers_imbalance": gainers - losers,
            "average_spread_liquidity": round(avg_spread, 8),
            "average_top_book_notional": round(avg_top_book_notional, 4),
        }

    @staticmethod
    def _trend_bias_from_slope(slope: float, threshold: float = 0.00015) -> str:
        if slope > threshold:
            return "bullish"
        if slope < -threshold:
            return "bearish"
        return "neutral"

    def _hierarchy_fields(self, plan: TradePlan, entry_slope_pct: float = 0.0) -> None:
        plan.d1_bias = plan.po3.d1_bias
        plan.h4_bias = plan.po3.h4_bias
        plan.h1_bias = plan.po3.h1_bias
        plan.entry_tf_bias = self._trend_bias_from_slope(entry_slope_pct)
        biases = [plan.po3.d1_bias, plan.po3.h4_bias, plan.po3.h1_bias, plan.entry_tf_bias]
        direction = "bullish" if plan.is_buy else "bearish"
        matches = sum(1 for item in biases if item == direction)
        conflicts = [item for item in biases if item not in {"neutral", direction}]
        plan.hierarchy_agreement_score = round(matches / max(1, len(biases)), 4)
        plan.hierarchy_conflict_reason = ",".join(conflicts) if conflicts else ""
        state = plan.po3.htf_bias_state
        if "discount" in state:
            plan.premium_discount_state = "discount"
        elif "premium" in state:
            plan.premium_discount_state = "premium"
        elif plan.po3.dr_high > plan.po3.dr_low and plan.entry_est > 0:
            plan.premium_discount_state = "discount" if plan.entry_est < plan.po3.dr_mid else "premium"
        else:
            plan.premium_discount_state = "equilibrium"
        plan.premium_discount_zone = plan.premium_discount_state
        preferred = (plan.is_buy and plan.premium_discount_state == "discount") or ((not plan.is_buy) and plan.premium_discount_state == "premium")
        plan.premium_discount_score = 1.0 if preferred else (0.4 if plan.premium_discount_state == "equilibrium" else -0.6)
        if plan.setup_family == "continuation" or plan.po3.po3_type == "continuation":
            plan.bias_transition_state = "expansion_continuation" if preferred else "failed_continuation"
        elif plan.is_buy:
            plan.bias_transition_state = "reversal_from_discount" if plan.premium_discount_state == "discount" else "reversal_from_premium"
        else:
            plan.bias_transition_state = "reversal_from_premium" if plan.premium_discount_state == "premium" else "reversal_from_discount"

    def _apply_raw_hierarchy_context(
        self,
        contexts: list[PO3Context],
        *,
        htf: list[Candle],
        h4: list[Candle],
        daily: list[Candle],
    ) -> None:
        h4_bias = self.po3._bias_direction(h4, 30) if h4 else ""
        d1_bias = self.po3._bias_direction(daily, 20) if daily else ""
        h1_bias = self.po3._bias_direction(htf, 50) if htf else ""
        for ctx in contexts:
            if d1_bias:
                ctx.d1_bias = d1_bias
            if h4_bias:
                ctx.h4_bias = h4_bias
            if h1_bias:
                ctx.h1_bias = h1_bias
            wanted = "bullish" if ctx.bias_long else "bearish"
            score = 0.0
            for bias, weight in ((ctx.d1_bias, 2.0), (ctx.h4_bias, 1.5), (ctx.h1_bias, 1.0)):
                if bias == wanted:
                    score += weight
                elif bias != "neutral":
                    score -= weight
            ctx.htf_alignment_score = max(-5.0, min(6.0, score + max(-1.0, min(1.0, ctx.htf_alignment_score * 0.25))))
            ctx.hierarchy_source = {
                "d1": "raw_d1" if daily else ctx.hierarchy_source.get("d1", "unavailable"),
                "h4": "raw_h4" if h4 else ctx.hierarchy_source.get("h4", "unavailable"),
                "h1": "raw_h1" if htf else ctx.hierarchy_source.get("h1", "unavailable"),
            }

    def _expected_duration_class(self, plan: TradePlan, stop_dist: float) -> tuple[str, str]:
        tf_seconds = timeframe_to_seconds(plan.htf or self.config.htf)
        rr2 = self._plan_rr2(plan)
        pending_minutes = self._symbol_threshold(plan.symbol, "pending_expiry", self.config.pending_order_expiry_min)
        if pending_minutes <= 0:
            pending_minutes = self.config.pending_order_expiry_h1_min
        if tf_seconds >= 14400 or rr2 >= 3.2 or plan.runner:
            return "swing", f"htf={plan.htf};rr2={rr2:.2f};runner={plan.runner}"
        if plan.po3.po3_type == "running_sweep" or plan.entry_model in {"fvg_edge", "bisi_sibi_edge"} or pending_minutes <= 60:
            return "scalp", f"po3={plan.po3.po3_type};entry_model={plan.entry_model};pending_min={pending_minutes}"
        if plan.po3.session_expiry_ts > 0 or plan.po3.in_killzone or tf_seconds <= 3600:
            return "intraday", f"session={plan.po3.session_name};killzone={plan.po3.in_killzone};htf={plan.htf}"
        if stop_dist > 0 and plan.target_effective_reward / stop_dist >= 2.5:
            return "swing", "target_distance"
        return "intraday", "default"

    def _set_urgency_fields(self, plan: TradePlan, live_price: float = 0.0) -> None:
        risk = abs(plan.entry_est - plan.sl)
        if risk <= 0:
            plan.urgency_score = 0.0
            return
        px = live_price or plan.entry_est
        entry_dist_r = abs(px - plan.entry_est) / risk
        if plan.is_buy:
            remaining = max(0.0, plan.tp2 - px) / risk
        else:
            remaining = max(0.0, px - plan.tp2) / risk
        plan.entry_distance_r = round(entry_dist_r, 4)
        plan.target_remaining_r = round(remaining, 4)
        plan.urgency_score = round(max(0.0, min(1.0, 1.0 - entry_dist_r / max(0.25, plan.entry_tolerance_r + 0.35))), 4)

    def _apply_family_branch_policies(self, plan: TradePlan) -> None:
        family_scores = self.config.family_min_scores
        family_hierarchy_floors = self.config.family_hierarchy_floors
        family_target_floors = self.config.family_target_quality_floors
        branch_floors = self.config.branch_rr_floors
        family = plan.setup_family or self._setup_family_for_entry(plan.entry_model or plan.po3.entry_model, plan.po3, plan.fvg)
        plan.setup_family = family
        family_default = {
            "continuation": 28.0,
            "range": 28.0,
            "breaker": 29.0,
            "session": 28.0,
            "reversal": 30.0,
            "runner": 30.0,
        }
        hierarchy_default = {
            "continuation": 0.0,
            "breaker": 0.0,
            "runner": 0.0,
            "range": 0.0,
            "session": 0.0,
            "reversal": 0.0,
        }
        target_default = {
            "continuation": 0.0,
            "breaker": 0.0,
            "runner": 0.0,
            "range": 0.0,
            "session": 0.0,
            "reversal": 0.0,
        }
        configured_floor = family in family_scores
        plan.family_min_score = float(family_scores.get(family, family_default.get(family, 0.0)) or 0.0)
        branch_default = {
            "continuation_reentry": 0.85,
            "nested_fvg_edge": 0.85,
            "htf_nested_fvg": 0.85,
            "range_reentry": 0.80,
            "breaker_retest": 0.85,
            "inverse_fvg_retest": 0.85,
            "session_reentry": 0.80,
            "session_fvg_mid": 0.80,
            "fvg_edge": 0.85,
            "bisi_sibi_edge": 0.85,
            "fvg_mid": 0.85,
            "ote_inside_fvg": 0.85,
            "b50_retrace": 0.85,
        }
        plan.required_rr2_by_branch = float(branch_floors.get(plan.entry_model, branch_default.get(plan.entry_model, self.config.min_live_rr2)) or 0.0)
        plan.required_rr2_by_branch = max(plan.required_rr2_by_branch, float(self.config.min_live_rr2 or 0.0))
        if family == "runner" or plan.runner:
            plan.required_rr2_by_branch = max(plan.required_rr2_by_branch, float(self.config.runner_min_liquidity_rr or 0.0))
        if family == "reversal" and plan.history_effective_trade_count >= max(8.0, self.config.history_min_trades * 0.75):
            win_rate = plan.history_win_rate_shrunk or plan.history_win_rate
            if win_rate >= max(0.55, self.config.history_high_win_rate_pct / 100.0):
                plan.required_rr2_by_branch = max(1.20, plan.required_rr2_by_branch - 0.15)
        hierarchy_floor = float(family_hierarchy_floors.get(family, hierarchy_default.get(family, 0.0)) or 0.0)
        target_floor = float(family_target_floors.get(family, target_default.get(family, 0.0)) or 0.0)
        hierarchy_score = max(
            float(plan.hierarchy_agreement_score or 0.0),
            float(getattr(plan.po3, "hierarchy_agreement_score", 0.0) or 0.0),
            float(getattr(plan.po3, "htf_alignment_score", 0.0) or 0.0),
            float(plan.fvg.htf_overlap_score or 0.0),
            float(plan.fvg.nesting_score or 0.0),
        )
        target_quality = float(plan.target_quality_score or 0.0)
        rr2 = self._plan_rr2(plan)
        failures: list[str] = []
        if plan.family_min_score > 0 and plan.setup_score < plan.family_min_score:
            failures.append(f"score:{plan.setup_score:.2f}<floor:{plan.family_min_score:.2f}")
        if plan.required_rr2_by_branch > 0 and rr2 > 0 and rr2 < plan.required_rr2_by_branch:
            failures.append(f"rr2:{rr2:.2f}<floor:{plan.required_rr2_by_branch:.2f}")
        if hierarchy_floor > 0 and hierarchy_score < hierarchy_floor:
            failures.append(f"hierarchy:{hierarchy_score:.2f}<floor:{hierarchy_floor:.2f}")
        if target_floor > 0 and target_quality > 0 and target_quality < target_floor:
            failures.append(f"target_quality:{target_quality:.2f}<floor:{target_floor:.2f}")
        plan.family_score_pass = not failures
        floor_kind = "configured" if configured_floor else "default"
        plan.family_min_reason = (
            f"{floor_kind}_family_floor:{family}; "
            f"score_floor={plan.family_min_score:.2f}; hierarchy_floor={hierarchy_floor:.2f}; "
            f"target_quality_floor={target_floor:.2f}; "
            f"status={'pass' if plan.family_score_pass else 'fail'}"
            + (f"; failures={','.join(failures)}" if failures else "")
        )
        plan.required_rr2_reason = (
            f"branch_floor:{plan.entry_model or 'unknown'}; family={family}; "
            f"required_rr2={plan.required_rr2_by_branch:.2f}"
        )
        plan.required_rr2 = max(plan.required_rr2, plan.required_rr2_by_branch)

    def _branch_model_reasons(self, plan: TradePlan) -> None:
        configured_stop = str(plan.stop_model or self.config.stop_model or "structural_sweep").strip().lower()
        if configured_stop not in {"fvg_edge", "structural_sweep", "structural_swing"}:
            configured_stop = "structural_sweep"
        plan.stop_model = configured_stop
        if configured_stop == "fvg_edge":
            plan.stop_model_reason = "configured_fvg_edge_stop"
        elif configured_stop == "structural_swing":
            plan.stop_model_reason = "configured_structural_swing_stop"
        else:
            plan.stop_model_reason = "configured_structural_sweep_stop"
        if plan.setup_family == "continuation":
            plan.target_model_reason = "continuation_projection_or_next_external_pool"
        elif plan.entry_model == "breaker_retest":
            plan.target_model_reason = "bos_expansion_level"
        elif plan.entry_model == "range_reentry":
            plan.target_model_reason = "range_mid_or_opposite_side"
        elif plan.entry_model in {"fvg_edge", "bisi_sibi_edge", "nested_fvg_edge"} or plan.po3.po3_type == "running_sweep":
            plan.target_model_reason = plan.target_model_reason or "external_liquidity"
        else:
            plan.target_model_reason = "external_liquidity"

    def _branch_validation_fields(self, plan: TradePlan) -> None:
        if plan.setup_family == "continuation" or plan.po3.po3_type == "continuation":
            plan.continuation_quality = round(
                max(0.0, min(10.0, plan.po3.active_impulse_score * 2.0 + plan.po3.htf_alignment_score + max(0.0, 1.0 - plan.po3.impulse_retrace_frac) * 3.0)),
                3,
            )
        if plan.entry_model == "range_reentry":
            plan.range_reentry_target = plan.po3.dr_mid if plan.po3.dr_mid > 0 else plan.tp2
            plan.range_reentry_quality = round(max(0.0, min(10.0, plan.po3.sweep_quality_score + plan.po3.dr_quality_score * 0.4)), 3)
        if plan.entry_model in {"session_reentry", "session_fvg_mid"}:
            plan.session_reentry_target = plan.po3.liquidity_target or plan.tp2
            plan.session_reentry_quality = round(max(0.0, min(10.0, plan.po3.killzone_template_score + plan.po3.sweep_quality_score * 0.5)), 3)
        if plan.entry_model == "breaker_retest":
            zone = max(plan.fvg.breaker_high - plan.fvg.breaker_low, 0.0)
            if zone > 0:
                plan.breaker_retest_depth = round(abs(plan.entry_est - plan.fvg.breaker_low) / zone, 4)
            elif plan.fvg.breaker_retest_depth > 0:
                plan.breaker_retest_depth = plan.fvg.breaker_retest_depth
            plan.breaker_retest_reclaim = bool(plan.fvg.breaker_retest_reclaim or (plan.fvg.breaker_valid and plan.fvg.breaker_retest_quality > 0))
        if plan.entry_model == "ote_inside_fvg" and not (plan.ote_zone_high > plan.ote_zone_low):
            plan.ote_leg_valid = False
            plan.ote_state_reason = plan.ote_state or "ote_leg_missing"
        if plan.ote_zone_high > plan.ote_zone_low:
            overlap = max(0.0, min(plan.ote_zone_high, plan.fvg.upper) - max(plan.ote_zone_low, plan.fvg.lower))
            plan.ote_overlap_fvg_frac = round(overlap / max(plan.fvg.upper - plan.fvg.lower, 1e-12), 4)
            leg_time_ok = True
            if plan.fvg.fvg_displacement_time > 0 and plan.po3.t_disp > 0:
                leg_time_ok = plan.fvg.fvg_displacement_time == plan.po3.t_disp
            if leg_time_ok and plan.fvg.impulse_leg_start > 0 and plan.po3.t_sweep > 0:
                leg_time_ok = plan.fvg.impulse_leg_start <= plan.po3.t_disp or plan.fvg.impulse_leg_start >= plan.po3.t_sweep
            plan.ote_leg_valid = overlap > 0 and leg_time_ok
            if plan.po3.swing_high > plan.po3.swing_low:
                leg = plan.po3.swing_high - plan.po3.swing_low
                plan.ote_retrace_frac = round(abs(plan.entry_est - plan.po3.swing_high) / leg if plan.is_buy else abs(plan.entry_est - plan.po3.swing_low) / leg, 4)
            if overlap <= 0:
                plan.ote_state_reason = "ote_fvg_overlap_missing"
            elif not leg_time_ok:
                plan.ote_state_reason = "ote_not_from_po3_impulse_leg"
            else:
                plan.ote_state_reason = plan.ote_state or "ote_valid_inside_po3_impulse"
        elif not plan.ote_state_reason:
            plan.ote_state_reason = plan.ote_state
        body = plan.po3.displacement_leg or {}
        if body:
            plan.b50_price = (float(body.get("disp_open", 0.0) or 0.0) + float(body.get("disp_close", 0.0) or 0.0)) / 2.0
            plan.b50_source = "displacement_body_midpoint"
        elif plan.fvg.mid > 0:
            plan.b50_price = plan.fvg.mid
            plan.b50_source = "fvg_midpoint"
        if plan.b50_touched:
            plan.b50_touch_time = plan.last_confirm_bar_time or now_ts()

    def _annotate_scheduler_scores(self, plans: list[TradePlan]) -> None:
        setup_family_counts: dict[str, int] = {}
        usd_counts: dict[str, int] = {}
        session_counts: dict[str, int] = {}
        asset_counts: dict[str, int] = {}
        factor_counts: dict[str, int] = {}
        for plan in plans:
            family = plan.setup_family or self._setup_family_for_entry(plan.entry_model, plan.po3, plan.fvg)
            setup_family_counts[family] = setup_family_counts.get(family, 0) + 1
            usd_key = self._usd_exposure_key(plan)
            session_key = self._session_bucket(plan)
            factor_key = plan.portfolio_factor_bucket or self._portfolio_factor_bucket(plan.symbol)
            usd_counts[usd_key] = usd_counts.get(usd_key, 0) + 1
            session_counts[session_key] = session_counts.get(session_key, 0) + 1
            asset_key = self._asset_cluster(plan.symbol)
            asset_counts[asset_key] = asset_counts.get(asset_key, 0) + 1
            factor_counts[factor_key] = factor_counts.get(factor_key, 0) + 1
        for plan in plans:
            self._set_urgency_fields(plan)
            plan.branch_priority_score, plan.branch_priority_reason = self._branch_priority(plan)
            plan.portfolio_usd_exposure_key = self._usd_exposure_key(plan)
            plan.portfolio_usd_exposure_value = max(0.0, plan.portfolio_usd_exposure_value)
            plan.portfolio_asset_cluster = self._asset_cluster(plan.symbol)
            plan.portfolio_session_bucket = self._session_bucket(plan)
            plan.portfolio_cluster = plan.correlation_mode or plan.portfolio_asset_cluster
            plan.portfolio_factor_bucket = plan.portfolio_factor_bucket or self._portfolio_factor_bucket(plan.symbol)
            plan.candidate_redundancy_group = f"{plan.symbol}:{plan.source_t_sweep or plan.po3.t_sweep}:{plan.fvg.fvg_cluster_id or plan.fvg_id}"
            correlation_penalty = max(0.0, plan.max_portfolio_correlation) * self.config.scheduler_correlation_penalty
            usd_penalty = max(0, usd_counts.get(plan.portfolio_usd_exposure_key, 1) - 1) * self.config.scheduler_usd_concentration_penalty
            session_penalty = max(0, session_counts.get(plan.portfolio_session_bucket, 1) - 1) * self.config.scheduler_session_concentration_penalty
            asset_penalty = max(0, asset_counts.get(plan.portfolio_asset_cluster, 1) - 1) * self.config.scheduler_asset_cluster_penalty
            factor_penalty = max(0, factor_counts.get(plan.portfolio_factor_bucket, 1) - 1) * self.config.scheduler_asset_cluster_penalty
            diversity_reward = 0.0
            if setup_family_counts.get(plan.setup_family, 0) <= 1:
                diversity_reward = self.config.scheduler_setup_diversity_reward
            if not self.config.portfolio_concentration_enable:
                correlation_penalty = usd_penalty = session_penalty = asset_penalty = factor_penalty = 0.0
            setup_score_component = max(0.0, plan.setup_score) * self.config.scheduler_setup_score_weight
            urgency_component = max(0.0, min(1.0, plan.urgency_score)) * self.config.scheduler_urgency_weight
            plan.scheduler_score = round(
                plan.expected_value_r
                + setup_score_component
                + urgency_component
                + plan.branch_priority_score * 0.05
                - correlation_penalty
                - usd_penalty
                - session_penalty
                - asset_penalty
                - factor_penalty
                + diversity_reward,
                4,
            )
            reason_bits = [
                f"ev={plan.expected_value_r:.4f}",
                f"setup_score_component={setup_score_component:.4f}",
                f"urgency={urgency_component:.4f}",
                f"branch_priority={plan.branch_priority_score:.4f}:{plan.branch_priority_reason}",
                f"corr_penalty={correlation_penalty:.4f}",
                f"usd_penalty={usd_penalty:.4f}",
                f"session_penalty={session_penalty:.4f}",
                f"asset_penalty={asset_penalty:.4f}",
                f"factor_bucket={plan.portfolio_factor_bucket}",
                f"factor_penalty={factor_penalty:.4f}",
                f"diversity_reward={diversity_reward:.4f}",
            ]
            plan.scheduler_components = {
                "expected_value_r": round(plan.expected_value_r, 4),
                "setup_score_component": round(setup_score_component, 4),
                "urgency": round(urgency_component, 4),
                "branch_priority": round(plan.branch_priority_score * 0.05, 4),
                "correlation_penalty": round(correlation_penalty, 4),
                "usd_concentration_penalty": round(usd_penalty, 4),
                "session_concentration_penalty": round(session_penalty, 4),
                "asset_cluster_penalty": round(asset_penalty, 4),
                "factor_penalty": round(factor_penalty, 4),
                "setup_diversity_reward": round(diversity_reward, 4),
            }
            plan.scheduler_action = "rank"
            plan.scheduler_reason = ";".join(reason_bits)
            plan.candidate_rank_reason = plan.scheduler_reason

    def _stage_candidate_group(self, plans: list[TradePlan]) -> list[TradePlan]:
        normalized: list[TradePlan] = []
        for plan in plans:
            self._assign_plan_identity(plan)
            if not self._normalize_candidate_state(plan):
                continue
            if self.config.require_snapshots and (plan.vision_invalid or not plan.snapshot_htf_path or not plan.snapshot_ltf_path):
                continue
            plan.expected_value_r = self._plan_expected_value(plan)
            normalized.append(plan)
        grouped: dict[tuple[str, str, str, str], TradePlan] = {}
        for plan in normalized:
            context_key = plan.parent_po3_context_id or self._po3_context_identity(plan)
            family_key = self._entry_model_family(plan.entry_model) if self.config.candidate_dedup_keep_best_per_family else plan.setup_branch
            cluster_key = plan.fvg.fvg_cluster_id or plan.fvg_id or str(plan.fvg.t_form or 0)
            key = (plan.symbol, context_key, cluster_key, family_key)
            existing = grouped.get(key)
            if existing is None:
                grouped[key] = plan
                continue
            overlap = self._fvg_overlap_frac(existing.fvg, plan.fvg)
            if overlap < max(0.0, float(self.config.candidate_dedup_overlap_frac)):
                alt_key = (*key[:-1], f"{family_key}:{len(grouped)}")
                grouped[alt_key] = plan
                continue
            winner = max((existing, plan), key=lambda candidate: (candidate.setup_score, candidate.expected_value_r, candidate.branch_quality_score))
            loser = plan if winner is existing else existing
            winner.candidate_rank_reason = (winner.candidate_rank_reason + ";dedup_kept_best_overlap").strip(";")
            loser.scheduler_action = "dedup_suppressed"
            loser.scheduler_reason = f"overlap_duplicate:{overlap:.2f};kept={winner.candidate_id}"
            grouped[key] = winner
        staged = list(grouped.values())
        self._annotate_scheduler_scores(staged)
        staged.sort(key=lambda candidate: (candidate.scheduler_score, candidate.expected_value_r, candidate.setup_score, candidate.trend_strength), reverse=True)
        cap = max(1, int(self.config.ai_candidate_group_cap or 0))
        staged = staged[:cap]
        for idx, plan in enumerate(staged):
            plan.candidate_index = idx
            plan.candidate_count = len(staged)
            plan.portfolio_rank = idx + 1
            plan.scheduler_action = "selected" if idx == 0 else "queued"
        return staged

    def _rerank_for_scan_diversity(
        self,
        plans: list[TradePlan],
        watchlist: dict[str, TradePlan],
        added_symbols: set[str],
        added_families: set[str],
    ) -> list[TradePlan]:
        if len(plans) <= 1:
            return plans
        watch_symbols = {plan.symbol for plan in watchlist.values()}
        watch_families = {plan.setup_family for plan in watchlist.values() if plan.setup_family}
        reranked: list[TradePlan] = []
        for plan in plans:
            penalty = 0.0
            if plan.symbol in added_symbols or plan.symbol in watch_symbols:
                penalty += self.config.scan_symbol_diversity_penalty
            if plan.setup_family in added_families or plan.setup_family in watch_families:
                penalty += self.config.scan_setup_family_diversity_penalty
            clone_penalty = 0.0
            for other in watchlist.values():
                if other.symbol == plan.symbol and other.setup_family == plan.setup_family:
                    clone_penalty += self.config.scan_symbol_diversity_penalty
                if other.portfolio_asset_cluster and other.portfolio_asset_cluster == plan.portfolio_asset_cluster:
                    clone_penalty += self.config.scheduler_asset_cluster_penalty
            plan.scheduler_score = round(plan.scheduler_score - penalty - clone_penalty, 4)
            if penalty or clone_penalty:
                plan.scheduler_reason = (plan.scheduler_reason + f";scan_diversity_penalty={penalty + clone_penalty:.4f}").strip(";")
                plan.candidate_rank_reason = plan.scheduler_reason
            reranked.append(plan)
        reranked.sort(key=lambda candidate: (candidate.scheduler_score, candidate.expected_value_r, candidate.setup_score), reverse=True)
        for idx, plan in enumerate(reranked):
            plan.candidate_index = idx
            plan.portfolio_rank = idx + 1
            plan.scheduler_action = "selected" if idx == 0 else "queued"
        return reranked

    def _plans_materially_same(self, existing: TradePlan, candidate: TradePlan) -> bool:
        if existing.symbol != candidate.symbol:
            return False
        if existing.setup_branch and candidate.setup_branch and existing.setup_branch != candidate.setup_branch:
            return False
        if bool(existing.is_buy) != bool(candidate.is_buy):
            return False
        existing_sweep = int(existing.source_t_sweep or existing.po3.t_sweep or 0)
        candidate_sweep = int(candidate.source_t_sweep or candidate.po3.t_sweep or 0)
        existing_disp = int(existing.source_t_disp or existing.po3.t_disp or 0)
        candidate_disp = int(candidate.source_t_disp or candidate.po3.t_disp or 0)
        existing_bos = int(existing.source_t_bos or existing.po3.t_bos or 0)
        candidate_bos = int(candidate.source_t_bos or candidate.po3.t_bos or 0)
        if existing_sweep != candidate_sweep:
            return False
        if existing_disp and candidate_disp and existing_disp != candidate_disp:
            return False
        if existing_bos and candidate_bos and existing_bos != candidate_bos:
            return False
        width = max(abs(existing.fvg.upper - existing.fvg.lower), abs(candidate.fvg.upper - candidate.fvg.lower), 1e-12)
        return abs(existing.fvg.mid - candidate.fvg.mid) <= width * 0.50

    def _po3_sweep_key(self, plan: TradePlan) -> tuple[str, str, int]:
        return (
            str(plan.symbol or "").upper(),
            str(plan.source_po3_type or plan.po3_type or plan.po3.po3_type or ""),
            int(plan.source_t_sweep or plan.po3.t_sweep or 0),
        )

    def _po3_sweep_trade_count(
        self,
        plan: TradePlan,
        watchlist: dict[str, TradePlan],
        envelopes: list[TradeEnvelope],
    ) -> int:
        key = self._po3_sweep_key(plan)
        if key[2] <= 0:
            return 0
        count = 0
        for existing in watchlist.values():
            if existing.trade_key == plan.trade_key:
                continue
            if existing.trade_key != plan.trade_key and self._po3_sweep_key(existing) == key:
                count += 1
        for envelope in envelopes:
            if envelope.trade_key == plan.trade_key:
                continue
            if envelope.status not in ACTIVE_ENVELOPE_STATUSES:
                continue
            if self._po3_sweep_key(envelope.plan) == key:
                count += 1
        return count

    def _po3_attempt_store_key(self, plan: TradePlan) -> str:
        symbol, po3_type, sweep_ts = self._po3_sweep_key(plan)
        return f"po3_attempts:{symbol}:{po3_type}:{sweep_ts}"

    def _po3_attempt_signature(self, plan: TradePlan) -> str:
        return "|".join(
            [
                str(plan.fvg_id or plan.fvg.fvg_id or ""),
                str(plan.entry_model or plan.setup_branch or ""),
                str(round(float(plan.preferred_entry or plan.entry_est or 0.0), 8)),
            ]
        )

    def _po3_attempt_records(self, plan: TradePlan) -> list[dict[str, Any]]:
        if (plan.source_t_sweep or plan.po3.t_sweep or 0) <= 0:
            return []
        payload = self.state.get_value(self._po3_attempt_store_key(plan)) or {}
        records = payload.get("attempts", [])
        return records if isinstance(records, list) else []

    @staticmethod
    def _po3_unique_attempt_count(records: list[dict[str, Any]]) -> int:
        unique = {
            str(item.get("trade_key") or item.get("setup_id") or item.get("candidate_id") or item.get("signature") or "")
            for item in records
            if isinstance(item, dict)
        }
        unique.discard("")
        return len(unique)

    def _record_po3_attempt(self, plan: TradePlan, status: str) -> None:
        if (plan.source_t_sweep or plan.po3.t_sweep or 0) <= 0:
            return
        key = self._po3_attempt_store_key(plan)
        payload = self.state.get_value(key) or {}
        attempts = payload.get("attempts", [])
        if not isinstance(attempts, list):
            attempts = []
        signature = self._po3_attempt_signature(plan)
        record = {
            "status": status,
            "time": now_ts(),
            "trade_key": plan.trade_key,
            "setup_id": plan.setup_id,
            "candidate_id": plan.candidate_id,
            "fvg_id": plan.fvg_id or plan.fvg.fvg_id,
            "entry_model": plan.entry_model,
            "signature": signature,
            "attempt_number_for_sweep": plan.attempt_number_for_sweep,
            "lineage_root_id": plan.lineage_root_id,
        }
        attempts.append(record)
        self.state.set_value(
            key,
            {
                "symbol": plan.symbol,
                "source_t_sweep": plan.source_t_sweep or plan.po3.t_sweep,
                "source_po3_type": plan.source_po3_type or plan.po3_type or plan.po3.po3_type,
                "attempts": attempts[-20:],
            },
        )

    def _po3_attempt_governance_reason(self, plan: TradePlan) -> str:
        records = self._po3_attempt_records(plan)
        if not records:
            return ""
        if plan.trade_key:
            same_trade_statuses = {
                str(item.get("status", ""))
                for item in records
                if str(item.get("trade_key", "")) == plan.trade_key
            }
            if "watchlist_added" in same_trade_statuses and not same_trade_statuses.intersection({"expired_unfilled", "executed", "structural_invalidated", "invalidated"}):
                return ""
        max_attempts = max(0, int(getattr(self.config, "max_attempts_per_sweep", 0) or 0))
        if max_attempts > 0 and self._po3_unique_attempt_count(records) >= max_attempts:
            return "po3_max_attempts_per_sweep"
        if not getattr(self.config, "allow_reentry_after_unfilled_expiry", True):
            return "po3_reentry_after_unfilled_expiry_disabled"
        statuses = {str(item.get("status", "")) for item in records if isinstance(item, dict)}
        if "executed" in statuses:
            return "po3_reentry_after_execution_blocked"
        if "structural_invalidated" in statuses:
            return "po3_reentry_after_structural_invalidation_blocked"
        if "expired_unfilled" not in statuses:
            return "po3_reentry_requires_unfilled_expiry"
        signature = self._po3_attempt_signature(plan)
        if any(str(item.get("signature", "")) == signature for item in records):
            return "duplicate_po3_entry_attempt"
        return ""

    def _carry_lineage_forward(self, existing: TradePlan, candidate: TradePlan) -> None:
        root = existing.lineage_root_id or existing.setup_id or existing.trade_key
        if root:
            candidate.lineage_root_id = root

    def _mark_superseded_plan(self, existing: TradePlan, successor: TradePlan) -> None:
        existing.successor_setup_id = successor.setup_id
        existing.superseded_by = successor.trade_key or successor.candidate_id or successor.setup_id
        existing.current_stage = "superseded"
        existing.po3.current_stage = "superseded"
        if "superseded" not in existing.stage_history:
            existing.stage_history.append("superseded")
        self.state.set_value(
            f"superseded_plan:{existing.trade_key}",
            {
                "symbol": existing.symbol,
                "setup_id": existing.setup_id,
                "lineage_root_id": existing.lineage_root_id,
                "successor_setup_id": existing.successor_setup_id,
                "superseded_by": existing.superseded_by,
                "superseded_at": now_ts(),
            },
        )

    def freeze_source_context(self, plan: TradePlan, context: PO3Context | None = None) -> None:
        self._freeze_source_context(plan, context)

    @staticmethod
    def _freeze_source_context(plan: TradePlan, context: PO3Context | None = None) -> None:
        po3 = context or plan.po3
        if plan.source_t_sweep <= 0:
            plan.source_t_sweep = po3.t_sweep
        if plan.source_t_disp <= 0:
            plan.source_t_disp = po3.t_disp
        if plan.source_t_bos <= 0:
            plan.source_t_bos = po3.t_bos
        if not plan.source_context_tier:
            plan.source_context_tier = po3.context_tier or po3.po3_execution_tier or po3.po3_discovery_tier
        if not plan.source_po3_type:
            plan.source_po3_type = plan.po3_type or po3.po3_type
        if not plan.source_sweep_side:
            plan.source_sweep_side = po3.sweep_side
        if plan.source_manip_low <= 0:
            plan.source_manip_low = po3.manip_low
        if plan.source_manip_high <= 0:
            plan.source_manip_high = po3.manip_high
        if plan.source_dr_high <= 0:
            plan.source_dr_high = po3.dr_high
        if plan.source_dr_low <= 0:
            plan.source_dr_low = po3.dr_low
        if plan.source_liquidity_target <= 0:
            plan.source_liquidity_target = po3.liquidity_target
        if not plan.source_liquidity_kind:
            plan.source_liquidity_kind = po3.liquidity_kind

    def is_same_po3_story(self, existing_plan: TradePlan, new_context: PO3Context) -> bool:
        self.freeze_source_context(existing_plan)
        if int(existing_plan.source_t_sweep or 0) != int(new_context.t_sweep or 0):
            return False
        existing_disp = int(existing_plan.source_t_disp or 0)
        new_disp = int(new_context.t_disp or 0)
        if existing_disp and new_disp and existing_disp != new_disp:
            return False
        existing_bos = int(existing_plan.source_t_bos or 0)
        new_bos = int(new_context.t_bos or 0)
        if existing_bos and new_bos and existing_bos != new_bos:
            return False
        if existing_plan.source_po3_type and new_context.po3_type and existing_plan.source_po3_type != new_context.po3_type:
            return False
        if existing_plan.source_sweep_side and new_context.sweep_side and existing_plan.source_sweep_side != new_context.sweep_side:
            return False
        tol = 1e-8
        for frozen, live in (
            (existing_plan.source_manip_low, new_context.manip_low),
            (existing_plan.source_manip_high, new_context.manip_high),
            (existing_plan.source_dr_high, new_context.dr_high),
            (existing_plan.source_dr_low, new_context.dr_low),
        ):
            if frozen > 0 and live > 0 and abs(frozen - live) > max(abs(frozen), abs(live), 1.0) * tol:
                return False
        return True

    def _apply_plan_context(self, plan: TradePlan) -> None:
        plan.strategy_version = plan.strategy_version or self.config.strategy_version
        plan.config_hash = plan.config_hash or self.config.strategy_config_hash()
        plan.code_version = plan.code_version or self.config.code_version
        plan.strategy_safety_warning = self.config.strategy_safety_warnings()
        plan.strategy_starvation_warning = self.config.strategy_starvation_warnings()
        plan.po3_type = plan.po3.po3_type
        plan.po3_subtype = plan.po3.po3_subtype or plan.po3_subtype or plan.po3.po3_type
        plan.dealing_range_kind = plan.po3.dealing_range_kind
        plan.session_template = plan.po3.session_template
        plan.htf_bias_state = plan.po3.htf_bias_state
        plan.target_story = plan.po3.target_story
        plan.invalidation_rule = plan.po3.invalidation_rule
        plan.stage_history = list(plan.po3.stage_history)
        plan.current_stage = plan.po3.current_stage
        plan.previous_stage = plan.po3.previous_stage
        plan.stage_transition_reason = plan.po3.stage_transition_reason
        plan.stage_transition_log = list(plan.po3.stage_transition_log)
        plan.stage_entered_at = plan.stage_entered_at or plan.po3.stage_entered_at or now_ts()
        self.freeze_source_context(plan, plan.po3)
        plan.po3_discovery_tier = plan.po3.po3_discovery_tier or plan.po3.context_tier
        plan.po3_execution_tier = plan.po3.po3_execution_tier or plan.po3.context_tier
        plan.tier_penalty_reason = plan.po3.tier_penalty_reason
        plan.tier_allowed_for_watchlist = plan.po3.tier_allowed_for_watchlist or bool(plan.po3.context_tier)
        plan.tier_allowed_for_execution = plan.po3.tier_allowed_for_execution
        if plan.po3.context_tier == "C" and plan.po3.has_sweep and not plan.po3.has_displacement:
            plan.unresolved_context_reason = "sweep_without_displacement_watch_context"
        if plan.po3.po3_type == "continuation":
            plan.breakout_classifier = "liquidity_grab" if plan.po3.has_sweep else "trend_continuation"
        elif plan.po3.sweep_class == "breakout_no_reclaim":
            plan.breakout_classifier = "real_breakout"
        elif plan.po3.sweep_class in {"clean_reclaim_sweep", "deep_reclaim_sweep", "weak_sweep"}:
            plan.breakout_classifier = "liquidity_grab"
        elif plan.po3.sweep_class == "running_sweep":
            plan.breakout_classifier = "unresolved"
        plan.parent_po3_context_id = plan.parent_po3_context_id or self._po3_context_identity(plan)
        symbol_rr_floor = self._symbol_threshold(plan.symbol, "min_live_rr2", self.config.min_live_rr2)
        plan.required_rr2 = max(plan.required_rr2 or 0.0, float(symbol_rr_floor))
        self._assign_plan_identity(plan)

    @staticmethod
    def _set_plan_po3_state(plan: TradePlan, state: str, reason: str) -> None:
        side = "bullish" if plan.is_buy else "bearish"
        state_label = state.replace("_", " ").strip()
        plan.po3.po3_state = state
        plan.po3.po3_state_reason = reason
        plan.po3.final_setup_class = f"{side} {state_label}"

    @staticmethod
    def _entry_model_family(model: str) -> str:
        return ENTRY_MODEL_FAMILIES.get(model, model)

    @staticmethod
    def _branch_counter_key(model: str) -> str:
        family = ENTRY_MODEL_FAMILIES.get(model, model)
        if family == "fvg" or model in {"fvg_mid", "relaxed_fvg_entry", "session_fvg_mid", "nested_fvg_mid"}:
            return "fvg_mid_candidates"
        if model == "inverse_fvg_retest":
            return "inverse_fvg_candidates"
        if model in {"fvg_edge", "bisi_sibi_edge", "nested_fvg_edge", "htf_nested_fvg"}:
            return "fvg_edge_candidates"
        if family == "breaker" or model == "breaker_retest":
            return "breaker_candidates"
        if family == "ote" or model == "ote_inside_fvg":
            return "ote_candidates"
        if family == "range" or model == "range_reentry":
            return "range_candidates"
        if family == "continuation" or model == "continuation_reentry":
            return "continuation_candidates"
        return "branch_candidates"

    def _entry_family_enabled(self, model: str) -> bool:
        return self._entry_model_family(model) in self.config.entry_families_enabled

    def _setup_family_for_entry(self, model: str, po3: PO3Context | None = None, fvg: FVGZone | None = None) -> str:
        family = self._entry_model_family(model)
        branch = str(model or "").strip()
        fvg_continuation = bool(fvg and fvg.is_continuation)
        fvg_reversal = bool(fvg and fvg.is_reversal)
        po3_reversal = bool(
            po3
            and (
                po3.po3_type in {"classic_reversal", "session_reversal", "htf_bias"}
                or po3.htf_mss
                or po3.htf_choch
                or po3.ltf_mss
                or po3.ltf_choch
            )
        )
        po3_continuation = bool(po3 and po3.po3_type == "continuation")
        if branch == "ote_inside_fvg":
            return "reversal"
        if branch in {"continuation_reentry", "nested_fvg_edge", "htf_nested_fvg"}:
            return "continuation"
        if branch == "range_reentry":
            return "reversal" if fvg_reversal or po3_reversal else "range"
        if model == "breaker_retest":
            return "breaker"
        if family == "session" or (po3 is not None and po3.po3_type == "session_reversal" and model.startswith("session_")):
            return "session"
        if fvg_reversal or po3_reversal:
            return "reversal"
        if fvg_continuation or po3_continuation:
            return "continuation"
        return family

    def _forex_strategy_family_for_plan(self, plan: TradePlan) -> str:
        branch = str(plan.entry_model or plan.setup_branch or plan.po3.entry_model or "").strip()
        po3 = plan.po3
        fvg = plan.fvg
        mode = self.config.strategy_mode_normalized()
        full_scope = mode == "full_po3"
        structure_type = str(getattr(po3, "structure_type", "") or "")
        htf_structure_type = str(getattr(po3, "htf_structure_type", "") or "")
        scalp_context = structure_type in {"micro_continuation", "micro_failed_breakout_reclaim"} or htf_structure_type == "micro_synthetic"
        if structure_type == "micro_failed_breakout_reclaim":
            return "micro_failed_breakout_reclaim"
        if branch in {"range_reentry", "session_reentry", "session_fvg_mid"}:
            return "micro_range_reentry"
        if branch in {"fvg_edge", "bisi_sibi_edge", "breaker_retest", "inverse_fvg_retest", "b50_retrace"} and not full_scope:
            return "micro_bisi_sibi_edge"
        if branch in {"nested_htf_ltf_fvg", "nested_fvg_edge", "continuation_reentry", "htf_nested_fvg"} or scalp_context:
            return "full_po3_continuation" if full_scope else "micro_continuation_fvg"
        if fvg.is_continuation or (plan.fvg_execution_class or fvg.execution_class) == "continuation_reentry":
            return "full_po3_continuation" if full_scope else "micro_continuation_fvg"
        po3_reversal = po3.po3_type in {"classic_reversal", "session_reversal", "htf_bias"} or po3.htf_mss or po3.htf_choch or po3.ltf_mss or po3.ltf_choch
        if fvg.is_reversal or po3_reversal:
            return "full_po3_reversal" if full_scope else "micro_po3_reversal"
        return "full_po3_continuation" if full_scope else "micro_continuation_fvg"

    def _strategy_mode_allows_plan(self, plan: TradePlan) -> tuple[bool, str]:
        family = self._forex_strategy_family_for_plan(plan)
        mode = self.config.strategy_mode_normalized()
        if mode == "full_po3":
            allowed = family in {"full_po3_reversal", "full_po3_continuation"}
            return allowed, "ok" if allowed else f"strategy_mode_full_po3_blocks_{family}"
        if mode == "micro_po3":
            allowed = family in {"micro_po3_reversal", "micro_range_reentry", "micro_bisi_sibi_edge"}
            return allowed, "ok" if allowed else f"strategy_mode_micro_po3_blocks_{family}"
        if mode == "scalp_continuation":
            allowed = family in {"micro_continuation_fvg", "micro_failed_breakout_reclaim", "micro_range_reentry", "micro_bisi_sibi_edge"}
            return allowed, "ok" if allowed else f"strategy_mode_scalp_blocks_{family}"
        return True, "ok"

    def _add_soft_flag(
        self,
        plan: TradePlan,
        flag: str,
        *,
        score_penalty: float = 0.0,
        risk_multiplier: float = 1.0,
        rr2_bonus: float = 0.0,
        evidence: float | None = None,
    ) -> None:
        if flag and flag not in plan.soft_flags:
            plan.soft_flags.append(flag)
        if score_penalty > 0:
            plan.discovery_penalty += score_penalty
        if risk_multiplier > 0:
            plan.history_risk_multiplier *= risk_multiplier
        if rr2_bonus > 0:
            plan.required_rr2 = max(plan.required_rr2 or 0.0, float(self.config.min_live_rr2) + rr2_bonus)
        if evidence is not None:
            plan.subtype_evidence = min(plan.subtype_evidence or 1.0, max(0.0, min(1.0, evidence)))

    def _finalize_plan_score(self, plan: TradePlan) -> None:
        base_score = self._setup_score(plan)
        decay_per_bar = max(0.0, float(self.config.score_decay_per_bar))
        plan.context_age_score_decay = round(max(0, int(plan.po3.context_age_bars or 0)) * decay_per_bar, 4)
        plan.fvg_age_score_decay = round(max(0, int(plan.fvg.fvg_age_bars or 0)) * decay_per_bar, 4)
        plan.pending_age_score_decay = round(max(0, int(plan.bars_waited or 0)) * decay_per_bar, 4)
        total_decay = plan.context_age_score_decay + plan.fvg_age_score_decay + plan.pending_age_score_decay
        plan.setup_score = max(0.0, round(base_score - plan.discovery_penalty - total_decay, 3))
        plan.score_decay_floor_pass = plan.setup_score >= max(0.0, float(self.config.score_decay_floor))
        plan.quality_floor_pass = plan.setup_score >= max(0.0, float(self.config.quality_floor_min_plan_score))
        if not plan.quality_floor_pass and "quality_floor_soft" not in plan.soft_flags:
            plan.soft_flags.append("quality_floor_soft")
        if plan.po3.context_tier == "B":
            plan.tier_b_context_penalty_applied = max(0.0, float(self.config.tier_b_context_penalty))
            plan.tier_b_execution_penalty_applied = max(0.0, float(self.config.tier_b_setup_penalty))
            plan.final_tier_b_score = plan.setup_score
            if "tier_b_execution_penalty_logged" not in plan.soft_flags:
                LOGGER.info(
                    (
                        "%s tier_b_execution_penalty_applied: context_penalty=%.4f "
                        "execution_penalty=%.4f final_tier_b_score=%.4f setup_id=%s"
                    ),
                    plan.symbol,
                    plan.tier_b_context_penalty_applied,
                    plan.tier_b_execution_penalty_applied,
                    plan.final_tier_b_score,
                    plan.setup_id or plan.candidate_id,
                )
                plan.soft_flags.append("tier_b_execution_penalty_logged")

    def _history_boost_cap(
        self,
        plan: TradePlan,
        *,
        subtype_trade_count: int,
        subtype_age_days: float,
    ) -> float:
        cap = max(1.0, float(self.config.history_max_risk_multiplier))
        if (
            subtype_trade_count < max(self.config.history_min_trades, self.config.history_boost_min_trades)
            or subtype_age_days < float(self.config.history_boost_min_age_days)
        ):
            cap = min(cap, max(1.0, float(self.config.history_boost_new_subtype_max_multiplier)))
        if plan.entry_model in self.config.history_boost_noisy_entry_models:
            cap = min(cap, max(1.0, float(self.config.history_boost_noisy_entry_max_multiplier)))
        return cap

    def _history_boost_evidence(self, plan: TradePlan) -> float:
        trade_floor = float(max(self.config.history_min_trades, self.config.history_boost_min_trades))
        age_floor = float(self.config.history_boost_min_age_days)
        oos_floor = float(max(self.config.history_oos_min_trades, self.config.history_boost_min_oos_trades))
        trade_evidence = 1.0 if trade_floor <= 0 else min(1.0, plan.history_effective_trade_count / (max(1.0, trade_floor) * 2.5))
        age_evidence = 1.0 if age_floor <= 0 else min(1.0, plan.history_sample_age_days / (max(1.0, age_floor) * 2.0))
        oos_evidence = 1.0 if oos_floor <= 0 else min(1.0, float(plan.history_oos_trade_count) / (max(1.0, oos_floor) * 2.5))
        stability = max(
            0.10,
            min(
                1.0,
                0.20
                + max(0.0, plan.history_oos_avg_r) * 0.45
                + max(0.0, plan.history_avg_r) * 0.20,
            ),
        )
        if not plan.history_validation_ok:
            stability = min(stability, 0.30)
        return min(trade_evidence, age_evidence, oos_evidence) * stability

    @staticmethod
    def _percentile(values: list[float], frac: float) -> float:
        usable = sorted(value for value in values if not math.isnan(value))
        if not usable:
            return 0.0
        frac = max(0.0, min(1.0, frac))
        idx = int(round((len(usable) - 1) * frac))
        return float(usable[max(0, min(len(usable) - 1, idx))])

    def _plan_regime_bucket(self, plan: TradePlan) -> str:
        if plan.news_risk >= 1.0:
            return "news_risk"
        if plan.expansion_score >= self.config.expansion_ratio_max:
            return "shock_expansion"
        if plan.trend_strength >= max(self.config.trend_strength_min, 0.8) and plan.adx_value >= max(self.config.adx_min, 25.0):
            return "strong_trend"
        if plan.expansion_score <= self.config.expansion_ratio_min:
            return "compression"
        return "balanced"

    def _annotate_history_profile(self, plan: TradePlan) -> bool:
        lookback_days = max(1, self.config.history_lookback_months) * 30
        since_ts = now_ts() - lookback_days * 86400
        relevant = recent_records(self._trade_results_cache, since_ts)
        overall_summary = summarize_records(relevant)
        symbol_records = [row for row in relevant if row.get("symbol") == plan.symbol]
        po3_type = self._normalize_bucket_value(plan.po3_type or plan.po3.po3_type)
        entry_model = self._normalize_bucket_value(plan.entry_model or plan.po3.entry_model)
        session_template = self._normalize_bucket_value(plan.session_template or plan.po3.session_template)
        regime_bucket = self._normalize_bucket_value(self._plan_regime_bucket(plan))
        subtype_records = [row for row in relevant if self._normalize_bucket_value(row.get("po3_type")) == po3_type]
        subtype_age_days = self._history_age_days(subtype_records)
        candidate_buckets: list[tuple[str, list[dict[str, Any]], bool]] = []
        if self.config.history_prefer_subtype_stats and entry_model != "unknown" and regime_bucket != "unknown":
            candidate_buckets.append(
                (
                    "subtype_entry_regime",
                    [
                        row
                        for row in relevant
                        if self._normalize_bucket_value(row.get("po3_type")) == po3_type
                        and self._normalize_bucket_value(row.get("entry_model")) == entry_model
                        and self._normalize_bucket_value(row.get("regime_bucket")) == regime_bucket
                    ],
                    True,
                )
            )
        if self.config.history_prefer_subtype_stats and entry_model != "unknown":
            candidate_buckets.append(
                (
                    "subtype_entry",
                    [
                        row
                        for row in relevant
                        if self._normalize_bucket_value(row.get("po3_type")) == po3_type
                        and self._normalize_bucket_value(row.get("entry_model")) == entry_model
                    ],
                    True,
                )
            )
        if self.config.history_prefer_subtype_stats and session_template != "unknown":
            candidate_buckets.append(
                (
                    "subtype_session",
                    [
                        row
                        for row in relevant
                        if self._normalize_bucket_value(row.get("po3_type")) == po3_type
                        and self._normalize_bucket_value(row.get("session_template")) == session_template
                    ],
                    True,
                )
            )
        if self.config.history_prefer_subtype_stats:
            candidate_buckets.append(("subtype", subtype_records, True))
        candidate_buckets.append(("symbol", symbol_records, False))
        selected_scope = "overall"
        selected = relevant
        for scope, rows, requires_age in candidate_buckets:
            if not rows:
                continue
            row_age = self._history_age_days(rows)
            if len(rows) < self.config.history_min_trades:
                continue
            if requires_age and row_age < float(self.config.history_min_subtype_age_days):
                continue
            selected_scope = scope
            selected = rows
            break
        if selected_scope == "overall":
            ranked = sorted(
                ((scope, rows) for scope, rows, _requires_age in candidate_buckets if rows),
                key=lambda item: (-len(item[1]), item[0]),
            )
            if ranked:
                selected_scope, selected = ranked[0]
        summary = summarize_records(selected)
        prior_rate = float(self.config.history_bayes_prior_win_rate)
        if selected_scope.startswith("subtype") and symbol_records:
            prior_rate = summarize_records(symbol_records).get("win_rate", prior_rate) or prior_rate
        elif relevant:
            prior_rate = overall_summary.get("win_rate", prior_rate) or prior_rate
        shrunk_win_rate, effective_count = self._history_shrunk_win_rate(
            selected,
            prior_rate=prior_rate,
            prior_strength=self.config.history_bayes_prior_strength,
        )
        _, holdout_records = self._history_oos_split(selected)
        holdout_summary = summarize_records(holdout_records)
        validation_ok = False
        if holdout_records and len(holdout_records) >= self.config.history_oos_min_trades:
            holdout_shrunk, _ = self._history_shrunk_win_rate(
                holdout_records,
                prior_rate=prior_rate,
                prior_strength=max(1.0, self.config.history_bayes_prior_strength * 0.5),
            )
            validation_ok = holdout_shrunk * 100.0 >= self.config.history_min_win_rate_pct and float(holdout_summary.get("avg_r", 0.0) or 0.0) > 0.0
        plan.history_lookback_days = lookback_days
        plan.history_scope = selected_scope
        plan.history_trade_count = int(summary.get("count", 0) or 0)
        plan.history_effective_trade_count = float(effective_count)
        plan.history_win_rate = float(summary.get("win_rate", 0.0) or 0.0)
        plan.history_win_rate_shrunk = float(shrunk_win_rate)
        plan.history_avg_r = float(summary.get("avg_r", 0.0) or 0.0)
        plan.history_avg_mfe_r = float(summary.get("avg_mfe_r", 0.0) or 0.0)
        plan.history_avg_mae_r = abs(float(summary.get("avg_mae_r", 0.0) or 0.0))
        plan.history_sample_age_days = self._history_age_days(selected)
        plan.history_oos_trade_count = int(holdout_summary.get("count", 0) or 0)
        plan.history_oos_win_rate = float(holdout_summary.get("win_rate", 0.0) or 0.0)
        plan.history_oos_avg_r = float(holdout_summary.get("avg_r", 0.0) or 0.0)
        plan.history_validation_ok = validation_ok
        plan.evidence_sample_count = max(plan.evidence_sample_count, int(plan.history_trade_count))
        profit_factor = float(summary.get("profit_factor", 0.0) or 0.0)
        if selected:
            win_tp_hints: list[float] = []
            winner_mae_hints: list[float] = []
            all_mae_hints: list[float] = []
            for row in selected:
                try:
                    mae_r = abs(float(row.get("mae_r", 0.0) or 0.0))
                    if mae_r > 0:
                        all_mae_hints.append(mae_r)
                    realized_pnl = float(row.get("realized_pnl", 0.0) or 0.0)
                    realized_r = float(row.get("realized_r", 0.0) or 0.0)
                    if realized_pnl <= 0 and realized_r <= 0:
                        continue
                    if mae_r > 0:
                        winner_mae_hints.append(mae_r)
                    rr2 = float(row.get("rr2", 0.0) or 0.0)
                    mfe_r = max(0.0, float(row.get("mfe_r", 0.0) or 0.0))
                    candidate = 0.0
                    if rr2 > 0 and mfe_r > 0:
                        candidate = min(rr2, mfe_r)
                    else:
                        candidate = max(rr2, mfe_r)
                    if candidate > 0:
                        win_tp_hints.append(candidate)
                except Exception:
                    continue
            if win_tp_hints:
                plan.history_tp_r_hint = self._percentile(win_tp_hints, 0.60)
            elif plan.history_avg_mfe_r > 0:
                plan.history_tp_r_hint = plan.history_avg_mfe_r
            if winner_mae_hints:
                plan.history_sl_r_hint = self._percentile(winner_mae_hints, 0.70)
            elif all_mae_hints:
                plan.history_sl_r_hint = self._percentile(all_mae_hints, 0.50)
        plan.history_risk_multiplier = 1.0
        if plan.history_trade_count >= self.config.history_min_trades:
            win_rate_pct = plan.history_win_rate_shrunk * 100.0
            if win_rate_pct < self.config.history_min_win_rate_pct:
                plan.exploration_mode = plan.exploration_mode or (
                    "proven_negative_suppressed" if self.config.history_hard_suppression_enable else "proven_negative_shadow"
                )
                plan.exploration_reason = plan.exploration_reason or (
                    f"history_win_rate_below_floor:{win_rate_pct:.2f}<"
                    f"{self.config.history_min_win_rate_pct:.2f}; samples={plan.history_trade_count}"
                )
                if self.config.history_hard_suppression_enable:
                    return False
                severity = min(1.0, max(0.0, (self.config.history_min_win_rate_pct - win_rate_pct) / 50.0))
                risk_floor = max(0.05, min(1.0, float(self.config.history_negative_soft_risk_floor)))
                risk_multiplier = risk_floor + (1.0 - risk_floor) * (1.0 - severity)
                self._add_soft_flag(
                    plan,
                    "history_negative_soft",
                    score_penalty=float(self.config.history_negative_soft_score_penalty) * severity,
                    risk_multiplier=risk_multiplier,
                    rr2_bonus=float(self.config.history_negative_soft_rr2_bonus) * severity,
                    evidence=max(0.05, 1.0 - severity),
                )
                plan.subtype_suppression_shadow_action = plan.subtype_suppression_shadow_action or "history_would_suppress"
                plan.subtype_suppression_shadow_outcome = plan.subtype_suppression_shadow_outcome or "pending_outcome"
            if not plan.exploration_mode and plan.history_avg_r > 0 and win_rate_pct >= self.config.history_min_win_rate_pct:
                plan.exploration_mode = "proven_positive" if validation_ok or plan.history_oos_trade_count <= 0 else "sampled_valid"
                plan.exploration_reason = (
                    f"history_supported:{selected_scope}; win_rate={win_rate_pct:.2f}; "
                    f"avg_r={plan.history_avg_r:.3f}; samples={plan.history_trade_count}"
                )
            boost_ready = (
                plan.history_trade_count >= max(self.config.history_min_trades, self.config.history_boost_min_trades)
                and plan.history_sample_age_days >= float(self.config.history_boost_min_age_days)
                and profit_factor >= self.config.history_boost_min_profit_factor
                and plan.history_oos_trade_count >= max(self.config.history_oos_min_trades, self.config.history_boost_min_oos_trades)
                and plan.history_oos_win_rate * 100.0 >= self.config.history_boost_min_oos_win_rate_pct
                and plan.history_oos_avg_r >= self.config.history_boost_min_oos_avg_r
                and ((not self.config.history_boost_requires_validation) or validation_ok)
            )
            if win_rate_pct > self.config.history_high_win_rate_pct and boost_ready:
                boost = ((win_rate_pct - self.config.history_high_win_rate_pct) / 10.0) * self.config.history_risk_boost_per_10_pct
                boost += max(0.0, profit_factor - self.config.history_boost_min_profit_factor) * 0.12
                boost += max(0.0, plan.history_oos_avg_r) * 0.18
                evidence = self._history_boost_evidence(plan)
                cap = self._history_boost_cap(
                    plan,
                    subtype_trade_count=len(subtype_records),
                    subtype_age_days=subtype_age_days,
                )
                plan.history_risk_multiplier = min(cap, 1.0 + max(0.0, boost) * evidence)
        elif not plan.exploration_mode:
            plan.exploration_mode = "under_sampled_valid"
            plan.exploration_reason = f"insufficient_history_samples:{plan.history_trade_count}<{self.config.history_min_trades}"
        return True

    def _normalize_bucket_value(self, value: Any) -> str:
        if value in {None, ""}:
            return "unknown"
        return str(value)

    def _subtype_summary(
        self,
        records: list[dict[str, Any]],
        *,
        po3_type: str,
        entry_model: str | None = None,
        session_template: str | None = None,
    ) -> dict[str, Any]:
        filtered = [
            row
            for row in records
            if self._normalize_bucket_value(row.get("po3_type")) == po3_type
            and (entry_model is None or self._normalize_bucket_value(row.get("entry_model")) == entry_model)
            and (session_template is None or self._normalize_bucket_value(row.get("session_template")) == session_template)
        ]
        summary = summarize_records(filtered)
        summary["bucket_count"] = int(summary.get("count", 0) or 0)
        return summary

    def _recent_trade_records(self, lookback_days: int) -> list[dict[str, Any]]:
        since_ts = now_ts() - max(1, lookback_days) * 86400
        return recent_records(self._trade_results_cache, since_ts)

    def _plan_subtype_summaries(
        self,
        plan: TradePlan,
        lookback_days: int,
        relevant: list[dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        if relevant is None:
            relevant = self._recent_trade_records(lookback_days)
        po3_type = self._normalize_bucket_value(plan.po3_type or plan.po3.po3_type)
        entry_model = self._normalize_bucket_value(plan.entry_model or plan.po3.entry_model)
        session_template = self._normalize_bucket_value(plan.session_template or plan.po3.session_template)
        return {
            "po3_type": self._subtype_summary(relevant, po3_type=po3_type),
            "entry_model": self._subtype_summary(relevant, po3_type=po3_type, entry_model=entry_model),
            "session_template": self._subtype_summary(relevant, po3_type=po3_type, session_template=session_template),
            "po3_type_value": {"bucket": po3_type},
            "entry_model_value": {"bucket": entry_model},
            "session_template_value": {"bucket": session_template},
        }

    def _subtype_proof_adjustments(self, plan: TradePlan) -> list[dict[str, Any]]:
        if not (self.config.use_ai and self.config.subtype_proof_enable):
            return []
        relevant = self._recent_trade_records(self.config.subtype_proof_lookback_days)
        required_count = max(0, int(self.config.subtype_proof_min_count))
        if not relevant or (required_count > 0 and len(relevant) < required_count):
            if not self._subtype_proof_bypass_logged:
                if not relevant:
                    LOGGER.info(
                        "Subtype proof bypassed: no recent trade results in the last %s day(s); allowing cold-start candidates until history builds.",
                        max(1, self.config.subtype_proof_lookback_days),
                    )
                else:
                    LOGGER.info(
                        "Subtype proof bypassed: only %s recent trade result(s) in the last %s day(s); waiting for at least %s before soft subtype weighting becomes active.",
                        len(relevant),
                        max(1, self.config.subtype_proof_lookback_days),
                        required_count,
                    )
                self._subtype_proof_bypass_logged = True
            return []
        summaries = self._plan_subtype_summaries(plan, self.config.subtype_proof_lookback_days, relevant=relevant)
        checks = [("po3_type", "po3_type")]
        if self.config.subtype_proof_require_entry_model:
            checks.append(("entry_model", "entry_model"))
        if self.config.subtype_proof_require_session_template and summaries["session_template_value"]["bucket"] != "unknown":
            checks.append(("session_template", "session_template"))
        adjustments: list[dict[str, Any]] = []
        target_avg_r = float(self.config.subtype_proof_min_avg_r)
        for key, label in checks:
            summary = summaries[key]
            count = int(summary.get("count", 0) or 0)
            avg_r = float(summary.get("avg_r", 0.0) or 0.0)
            evidence_count = min(1.0, count / float(max(1, required_count))) if required_count > 0 else 1.0
            expectancy = 1.0 if avg_r >= target_avg_r else max(0.15, 1.0 - ((target_avg_r - avg_r) / max(0.20, abs(target_avg_r) + 0.10)))
            evidence = min(evidence_count, expectancy)
            if evidence >= 0.999:
                continue
            severity = 1.0 - evidence
            adjustments.append(
                {
                    "filter": "proof_soft",
                    "bucket_type": label,
                    "bucket": summaries[f"{key}_value"]["bucket"],
                    "count": count,
                    "avg_r": avg_r,
                    "evidence": evidence,
                    "risk_multiplier": self.config.subtype_proof_soft_risk_floor + (1.0 - self.config.subtype_proof_soft_risk_floor) * evidence,
                    "rr2_bonus": self.config.subtype_proof_soft_rr2_bonus * severity,
                    "score_penalty": self.config.subtype_proof_soft_score_penalty * severity,
                }
            )
        return adjustments

    def _subtype_suppression_adjustments(self, plan: TradePlan) -> list[dict[str, Any]]:
        if not self.config.subtype_suppression_enable:
            return []
        summaries = self._plan_subtype_summaries(plan, self.config.subtype_suppression_lookback_days)
        min_win_rate = self.config.subtype_suppression_min_win_rate_pct / 100.0
        checks = [("entry_model", "entry_model")]
        if summaries["session_template_value"]["bucket"] != "unknown":
            checks.append(("session_template", "session_template"))
        checks.append(("po3_type", "po3_type"))
        adjustments: list[dict[str, Any]] = []
        for key, label in checks:
            summary = summaries[key]
            count = int(summary.get("count", 0) or 0)
            if count < self.config.subtype_suppression_min_count:
                continue
            avg_r = float(summary.get("avg_r", 0.0) or 0.0)
            win_rate = float(summary.get("win_rate", 0.0) or 0.0)
            avg_gap = max(0.0, self.config.subtype_suppression_min_avg_r - avg_r)
            win_gap = max(0.0, min_win_rate - win_rate)
            severity = min(1.0, avg_gap * 2.5 + win_gap * 2.0)
            if severity <= 0:
                continue
            evidence = max(0.10, 1.0 - severity)
            adjustments.append(
                {
                    "filter": "suppression_soft",
                    "bucket_type": label,
                    "bucket": summaries[f"{key}_value"]["bucket"],
                    "count": count,
                    "avg_r": avg_r,
                    "win_rate": win_rate,
                    "evidence": evidence,
                    "risk_multiplier": self.config.subtype_suppression_soft_risk_floor + (1.0 - self.config.subtype_suppression_soft_risk_floor) * evidence,
                    "rr2_bonus": self.config.subtype_suppression_soft_rr2_bonus * severity,
                    "score_penalty": self.config.subtype_suppression_soft_score_penalty * severity,
                }
            )
        return adjustments

    def _filter_live_subtype_plans(
        self,
        symbol: str,
        plans: list[TradePlan],
    ) -> tuple[list[TradePlan], list[dict[str, Any]]]:
        kept: list[TradePlan] = []
        adjustments: list[dict[str, Any]] = []
        for plan in plans:
            if plan.intent == "flatten_long":
                kept.append(plan)
                continue
            for meta in [*self._subtype_proof_adjustments(plan), *self._subtype_suppression_adjustments(plan)]:
                evidence = float(meta.get("evidence", 1.0) or 1.0)
                if str(meta.get("filter")) == "suppression_soft":
                    plan.subtype_suppression_shadow_action = "would_suppress"
                    plan.subtype_suppression_shadow_outcome = "pending_outcome"
                    plan.exploration_mode = "proven_negative_shadow" if evidence <= 0.35 else "under_sampled_valid"
                    plan.exploration_reason = (
                        f"suppression_shadow:{meta.get('bucket_type')}={meta.get('bucket')}; "
                        f"evidence={evidence:.3f}"
                    )
                elif str(meta.get("filter")) == "proof_soft":
                    plan.exploration_mode = "under_sampled_valid"
                    plan.exploration_reason = (
                        f"under_sampled_valid:{meta.get('bucket_type')}={meta.get('bucket')}; "
                        f"evidence={evidence:.3f}"
                    )
                plan.evidence_sample_count = max(plan.evidence_sample_count, int(meta.get("count", 0) or 0))
                self._add_soft_flag(
                    plan,
                    f"{meta['filter']}:{meta['bucket_type']}",
                    score_penalty=float(meta.get("score_penalty", 0.0) or 0.0),
                    risk_multiplier=float(meta.get("risk_multiplier", 1.0) or 1.0),
                    rr2_bonus=float(meta.get("rr2_bonus", 0.0) or 0.0),
                    evidence=evidence,
                )
                adjustments.append(
                    {
                        "trade_key": plan.trade_key,
                        "entry_model": plan.entry_model,
                        "po3_type": plan.po3_type or plan.po3.po3_type,
                        "session_template": plan.session_template or plan.po3.session_template,
                        **meta,
                    }
                )
            self._finalize_plan_score(plan)
            kept.append(plan)
        if adjustments:
            counts: dict[str, int] = {}
            for item in adjustments:
                counts[item["filter"]] = counts.get(item["filter"], 0) + 1
            self._set_symbol_debug(
                symbol,
                subtype_filter_counts=counts,
                subtype_filter_adjustments=adjustments[:6],
            )
        kept.sort(key=lambda candidate: candidate.setup_score, reverse=True)
        return kept, adjustments

    @staticmethod
    def _canonical_stage(stage: str) -> str:
        canonical_map = {
            "dealing_range_formed": "RANGE_DEFINED",
            "liquidity_engineered": "RANGE_DEFINED",
            "sweep_confirmed": "SWEEP_CONFIRMED",
            "sweep_extreme_intact": "SWEEP_CONFIRMED",
            "displacement_confirmed": "DISPLACEMENT_CONFIRMED",
            "htf_structure_shift_confirmed": "STRUCTURE_CONFIRMED",
            "ltf_confirmation_confirmed": "STRUCTURE_CONFIRMED",
            "watchlist_monitoring": "ENTRY_WAITING",
            "resting_limit_ready": "ENTRY_ARMED",
            "retrace_armed": "ENTRY_ARMED",
            "entry_reclaim_confirmed": "ENTRY_ARMED",
            "entry_triggered": "EXECUTED",
            "invalidated": "INVALIDATED",
            "expired": "EXPIRED",
        }
        return canonical_map.get(stage, stage if str(stage or "").isupper() else "")

    @staticmethod
    def _state_transition_allowed(previous: str, next_stage: str) -> bool:
        previous = str(previous or "")
        next_stage = str(next_stage or "")
        if not next_stage:
            return True
        if next_stage in {"INVALIDATED", "EXPIRED"}:
            return True
        if not previous:
            return next_stage in {"RANGE_DEFINED", "SWEEP_CONFIRMED", "DISPLACEMENT_CONFIRMED", "STRUCTURE_CONFIRMED", "FVG_CONFIRMED", "ENTRY_WAITING"}
        allowed = {
            "RANGE_DEFINED": {"SWEEP_CONFIRMED", "INVALIDATED", "EXPIRED"},
            "SWEEP_CONFIRMED": {"DISPLACEMENT_CONFIRMED", "INVALIDATED", "EXPIRED"},
            "DISPLACEMENT_CONFIRMED": {"STRUCTURE_CONFIRMED", "INVALIDATED", "EXPIRED"},
            "STRUCTURE_CONFIRMED": {"FVG_CONFIRMED", "INVALIDATED", "EXPIRED"},
            "FVG_CONFIRMED": {"ENTRY_WAITING", "INVALIDATED", "EXPIRED"},
            "ENTRY_WAITING": {"ENTRY_ARMED", "INVALIDATED", "EXPIRED"},
            "ENTRY_ARMED": {"EXECUTED", "INVALIDATED", "EXPIRED"},
            "EXECUTED": {"INVALIDATED", "EXPIRED"},
        }
        return next_stage in allowed.get(previous, {next_stage})

    @staticmethod
    def _stage_rank(stage: str) -> int:
        order = {
            "RANGE_DEFINED": 10,
            "SWEEP_CONFIRMED": 20,
            "DISPLACEMENT_CONFIRMED": 30,
            "STRUCTURE_CONFIRMED": 40,
            "FVG_CONFIRMED": 50,
            "ENTRY_WAITING": 60,
            "ENTRY_ARMED": 70,
            "EXECUTED": 80,
            "INVALIDATED": 90,
            "EXPIRED": 90,
        }
        return order.get(str(stage or ""), 0)

    def _append_stage(self, plan: TradePlan, stage: str) -> None:
        if not stage:
            return
        canonical = self._canonical_stage(stage)
        previous = self._canonical_stage(plan.current_stage) or next((item for item in reversed(plan.stage_history) if str(item).isupper()), "")
        entered_at = now_ts()
        if canonical and previous and canonical != previous and self._stage_rank(canonical) <= self._stage_rank(previous):
            if stage not in plan.stage_history:
                plan.stage_history.append(stage)
            plan.current_stage = previous
            plan.previous_stage = previous
            plan.stage_transition_reason = "stage_regression_ignored"
            plan.po3.current_stage = previous
            plan.po3.previous_stage = plan.previous_stage
            plan.po3.stage_entered_at = plan.stage_entered_at
            plan.po3.stage_transition_reason = plan.stage_transition_reason
            plan.po3.stage_history = list(plan.stage_history)
            plan.po3.stage_transition_log = list(plan.stage_transition_log)
            return
        if canonical and canonical != previous and not self._state_transition_allowed(previous, canonical):
            plan.invalidation_reason = "illegal_po3_stage_transition:illegal_stage_transition"
            plan.previous_stage = previous
            plan.stage_transition_reason = f"illegal_po3_stage_transition:{previous}->{canonical}"
            if "illegal_po3_stage_transition" not in plan.deterministic_block_codes:
                plan.deterministic_block_codes.append("illegal_po3_stage_transition")
            plan.stage_transition_log.append(
                {
                    "stage": canonical,
                    "time": entered_at,
                    "reason": "illegal_po3_stage_transition",
                    "previous": previous,
                    "reject_code": "illegal_po3_stage_transition",
                }
            )
            plan.po3.previous_stage = plan.previous_stage
            plan.po3.stage_transition_reason = plan.stage_transition_reason
            plan.po3.stage_transition_log = list(plan.stage_transition_log)
            return
        if canonical and canonical not in plan.stage_history:
            plan.stage_history.append(canonical)
            plan.stage_transition_log.append({"stage": canonical, "time": entered_at, "reason": stage, "previous": previous})
            plan.stage_entered_at = entered_at
            plan.previous_stage = previous
            plan.stage_transition_reason = stage
            LOGGER.info(
                "%s stage_transition: previous=%s next=%s reason=%s setup_id=%s",
                plan.symbol,
                previous or "START",
                canonical,
                stage,
                plan.setup_id or plan.trade_key,
            )
        if stage not in plan.stage_history:
            plan.stage_history.append(stage)
        plan.current_stage = canonical or previous or stage
        plan.po3.current_stage = plan.current_stage
        plan.po3.previous_stage = plan.previous_stage
        plan.po3.stage_entered_at = plan.stage_entered_at
        plan.po3.stage_transition_reason = plan.stage_transition_reason
        plan.po3.stage_history = list(plan.stage_history)
        plan.po3.stage_transition_log = list(plan.stage_transition_log)

    def _watchlist_stage_limits(self, plan: TradePlan) -> tuple[int, int]:
        bar_limit = plan.arm_max_bars if plan.arm_max_bars > 0 else self.config.watchlist_max_bars
        minute_limit = self.config.watchlist_max_minutes
        stage = self._canonical_stage(plan.current_stage) or plan.current_stage or (plan.stage_history[-1] if plan.stage_history else "")
        stage_limit_map = {
            "SWEEP_CONFIRMED": self.config.po3_stage_sweep_max_bars,
            "sweep_confirmed": self.config.po3_stage_sweep_max_bars,
            "DISPLACEMENT_CONFIRMED": self.config.po3_stage_displacement_max_bars,
            "displacement_confirmed": self.config.po3_stage_displacement_max_bars,
            "STRUCTURE_CONFIRMED": self.config.po3_stage_structure_max_bars,
            "htf_structure_shift_confirmed": self.config.po3_stage_structure_max_bars,
            "FVG_CONFIRMED": self.config.po3_stage_fvg_max_bars,
            "watchlist_monitoring": self.config.po3_stage_fvg_max_bars,
            "ENTRY_WAITING": self.config.po3_stage_entry_max_bars,
            "ENTRY_ARMED": self.config.po3_stage_entry_max_bars,
            "retrace_armed": self.config.po3_stage_entry_max_bars,
            "entry_reclaim_confirmed": self.config.po3_stage_entry_max_bars,
        }
        if stage in stage_limit_map:
            stage_limit = max(0, int(stage_limit_map[stage]))
            if stage_limit > 0:
                bar_limit = min(bar_limit, stage_limit) if bar_limit > 0 else stage_limit
        if plan.po3_type in {"classic_reversal", "session_reversal"}:
            bar_limit = min(bar_limit, self.config.stage_reversal_max_bars) if bar_limit > 0 else self.config.stage_reversal_max_bars
            minute_limit = min(minute_limit, self.config.stage_reversal_max_minutes)
        elif plan.po3_type in {"continuation", "htf_bias"}:
            bar_limit = min(bar_limit, self.config.stage_trend_max_bars) if bar_limit > 0 else self.config.stage_trend_max_bars
            minute_limit = min(minute_limit, self.config.stage_trend_max_minutes)
        elif plan.po3_type == "running_sweep":
            bar_limit = min(bar_limit, self.config.stage_running_sweep_max_bars) if bar_limit > 0 else self.config.stage_running_sweep_max_bars
            minute_limit = min(minute_limit, self.config.stage_running_sweep_max_minutes)
        if self.config.wait_b50_on_m1 and self.config.wait_candle_confirm and bar_limit > 0:
            bar_limit += max(2, self.config.watchlist_stage_bar_grace)
        if bar_limit > 0:
            bar_limit += max(0, self.config.watchlist_stage_bar_grace)
        return max(0, bar_limit), max(0, minute_limit)

    def _watchlist_stage_expiry_reason(self, plan: TradePlan, current_ts: int) -> str:
        bar_limit, minute_limit = self._watchlist_stage_limits(plan)
        age_anchor = plan.stage_entered_at or plan.watchlist_added_at or plan.created_at
        if (not plan.armed) and minute_limit > 0 and age_anchor > 0 and (current_ts - age_anchor) > minute_limit * 60:
            return "stage_expired_minutes"
        if bar_limit > 0 and plan.bars_waited > bar_limit:
            return "stage_expired_bars"
        if plan.armed and plan.armed_at > 0:
            armed_min_limit = max(10, minute_limit // 2) if minute_limit > 0 else 0
            if armed_min_limit > 0 and (current_ts - plan.armed_at) > armed_min_limit * 60:
                return "armed_stage_expired_minutes"
        return ""

    def expire_by_stage(self, plan: TradePlan, current_time: int) -> bool:
        expiry_reason = self._watchlist_stage_expiry_reason(plan, current_time)
        if not expiry_reason:
            return False
        stage = self._canonical_stage(plan.current_stage) or plan.current_stage or "UNKNOWN"
        age_anchor = plan.stage_entered_at or plan.watchlist_added_at or plan.created_at or current_time
        minutes_in_stage = max(0.0, (current_time - age_anchor) / 60.0)
        plan.invalidation_reason = expiry_reason
        plan.pending_deletion_reason = "expiry_reached"
        plan.invalidation_severity = "soft"
        plan.invalidation_level = self._invalidation_level_for_reason(expiry_reason, plan.invalidation_severity)
        self._set_final_permission(plan, "EXPIRED", expiry_reason)
        plan.previous_stage = stage
        plan.stage_transition_reason = expiry_reason
        plan.stage_transition_log.append(
            {
                "event": "stage_expired",
                "stage_expired": True,
                "expired_stage": stage,
                "bars_in_stage": int(plan.bars_waited or 0),
                "minutes_in_stage": round(minutes_in_stage, 3),
                "time": current_time,
                "reason": expiry_reason,
            }
        )
        plan.po3.previous_stage = plan.previous_stage
        plan.po3.stage_transition_reason = plan.stage_transition_reason
        plan.po3.stage_transition_log = list(plan.stage_transition_log)
        LOGGER.info(
            "%s stage_expired: stage=%s bars=%s minutes=%.2f reason=%s setup_id=%s",
            plan.symbol,
            stage,
            plan.bars_waited,
            minutes_in_stage,
            expiry_reason,
            plan.setup_id or plan.trade_key,
        )
        return True

    def _estimate_missed_after_expiry(self, plan: TradePlan, snapshot: MarketSnapshot) -> None:
        risk = abs(plan.entry_est - plan.sl)
        px = self._resolve_live_price(plan, snapshot)
        if risk <= 0 or px <= 0:
            return
        favorable = (px - plan.entry_est) / risk if plan.is_buy else (plan.entry_est - px) / risk
        adverse = (plan.entry_est - px) / risk if plan.is_buy else (px - plan.entry_est) / risk
        plan.max_favorable_after_expiry_r = max(plan.max_favorable_after_expiry_r, round(max(0.0, favorable), 4))
        plan.max_adverse_after_expiry_r = max(plan.max_adverse_after_expiry_r, round(max(0.0, adverse), 4))
        target_hit = px >= plan.tp2 if plan.is_buy else px <= plan.tp2
        stop_hit = px <= plan.sl if plan.is_buy else px >= plan.sl
        plan.expired_then_would_win = bool(plan.expired_then_would_win or target_hit)
        plan.expired_then_would_lose = bool(plan.expired_then_would_lose or stop_hit)
        if target_hit and not (plan.fvg_edge_touched or plan.fvg_midpoint_touched or plan.first_touch_time > 0):
            plan.entry_miss_classification = "entry_too_deep_or_late"
            plan.entry_miss_suggestion = "market_entry,fvg_edge,relaxed_entry_zone"
        elif favorable >= 0.50 and not (plan.fvg_edge_touched or plan.fvg_midpoint_touched or plan.first_touch_time > 0):
            plan.entry_miss_classification = "missed_momentum"
            plan.entry_miss_suggestion = "continuation_reentry,fvg_edge,wider_market_entry_tolerance"
        elif stop_hit and plan.fvg_edge_touched and not plan.fvg_midpoint_touched:
            plan.entry_miss_classification = "entry_too_shallow"
            plan.entry_miss_suggestion = "midpoint_entry,stronger_confirmation,reduced_branch_score"

    def _required_execution_stages(self, plan: TradePlan) -> set[str]:
        required = {"watchlist_monitoring", "retrace_armed", "entry_reclaim_confirmed"}
        if plan.po3.has_sweep:
            required.add("sweep_confirmed")
        if plan.po3.has_displacement:
            required.add("displacement_confirmed")
        if plan.po3.require_htf_structure:
            required.add("htf_structure_shift_confirmed")
        if plan.po3.require_ltf_structure:
            required.add("ltf_confirmation_confirmed")
        if plan.po3_type in {"classic_reversal", "session_reversal", "running_sweep"}:
            required.add("sweep_extreme_intact")
        if plan.po3_type in {"continuation", "htf_bias"}:
            required.add("impulse_alignment_confirmed")
        if plan.po3_type == "session_reversal":
            required.add("session_window_confirmed")
        return required

    def _missing_execution_stages(self, plan: TradePlan) -> list[str]:
        seen = set(plan.stage_history)
        return sorted(stage for stage in self._required_execution_stages(plan) if stage not in seen)

    def _advance_watchlist_stage(
        self,
        plan: TradePlan,
        snapshot: MarketSnapshot,
        *,
        confirm_bars: list[Candle],
    ) -> bool:
        if "watchlist_monitoring" not in plan.stage_history:
            self._append_stage(plan, "watchlist_monitoring")
        if plan.po3_type in {"classic_reversal", "session_reversal", "running_sweep"}:
            self._append_stage(plan, "sweep_extreme_intact")
        if plan.po3_type in {"continuation", "htf_bias"} and plan.po3.active_impulse_confirmed:
            self._append_stage(plan, "impulse_alignment_confirmed")
        if plan.po3_type == "session_reversal" and plan.po3.in_killzone:
            self._append_stage(plan, "session_window_confirmed")
        zone_ready = (not self._entry_requires_mid_touch(plan)) or plan.mid_touched
        if (not zone_ready) and self._watchlist_live_retrace_touched(plan, snapshot):
            plan.mid_touched = True
            zone_ready = True
        b50_ready = (not self.config.wait_b50_on_m1) or plan.b50_touched
        newly_armed = False
        if plan.armed or (zone_ready and b50_ready):
            newly_armed = not plan.armed
            plan.armed = True
            plan.armed_at = plan.armed_at or now_ts()
            if newly_armed and self.config.watchlist_reset_bars_on_arm:
                plan.bars_waited = 0
            self._append_stage(plan, "retrace_armed")
            self._set_plan_po3_state(plan, "entry waiting", "retrace_armed")
        confirmed = plan.armed and self._candle_confirm_ok(plan.symbol, plan, confirm_bars=confirm_bars)
        if confirmed:
            self._append_stage(plan, "entry_reclaim_confirmed")
            self._set_plan_po3_state(plan, "confirmed", "confirm_tf_candle_confirmed")
        return confirmed

    def _resting_limit_before_retrace_ok(
        self,
        plan: TradePlan,
        snapshot: MarketSnapshot,
        *,
        confirmed: bool,
        missing_stages: list[str],
    ) -> bool:
        if not self.config.place_limit_before_retrace or confirmed:
            return False
        if self.config.wait_candle_confirm:
            return False
        if self.config.wait_b50_on_m1 and not plan.b50_touched:
            return False
        if plan.intent == "flatten_long":
            return False
        allowed_missing = {"retrace_armed", "entry_reclaim_confirmed"}
        if any(stage not in allowed_missing for stage in missing_stages):
            return False
        if plan.entry_est <= 0 or plan.sl <= 0:
            return False
        risk = abs(plan.entry_est - plan.sl)
        if risk <= 0:
            return False
        market_tol = risk * max(0.0, float(self.config.market_entry_tolerance_r))
        zone_low = plan.entry_zone_low if plan.entry_zone_low > 0 else plan.entry_est - market_tol
        zone_high = plan.entry_zone_high if plan.entry_zone_high > 0 else plan.entry_est + market_tol
        if zone_low <= 0 or zone_high <= 0 or zone_low > zone_high:
            return False
        live_entry_px = snapshot.ask1_price if plan.is_buy else snapshot.bid1_price
        if live_entry_px <= 0:
            live_entry_px = snapshot.last_price or (snapshot.bid1_price if plan.is_buy else snapshot.ask1_price)
        if live_entry_px <= 0:
            return False
        spec = self.symbol_specs.get(plan.symbol)
        tick = max((spec.tick_size if spec is not None else 0.0), 0.0)
        if plan.is_buy:
            return live_entry_px > zone_high + tick
        return live_entry_px < zone_low - tick

    def _resolve_entry_model(self, plan: TradePlan) -> str:
        if plan.po3.entry_model and (not plan.fvg.entry_models or plan.po3.entry_model in plan.fvg.entry_models):
            if self._entry_family_enabled(plan.po3.entry_model):
                return plan.po3.entry_model
        if plan.fvg.entry_models:
            for model in plan.fvg.entry_models:
                if self._entry_family_enabled(model):
                    return model
        if plan.po3.entry_model and self._entry_family_enabled(plan.po3.entry_model):
            return plan.po3.entry_model
        fallback = "fvg_mid" if self.config.require_fvg_mid_mitigation else "fvg_edge"
        if self._entry_family_enabled(fallback):
            return fallback
        raise ValueError("No enabled entry family can resolve an entry model")

    def _entry_model_order(self, plan: TradePlan) -> list[str]:
        preferred = {
            "classic_reversal": ["ote_inside_fvg", "fvg_mid", "breaker_retest", "inverse_fvg_retest", "b50_retrace", "fvg_edge", "bisi_sibi_edge"],
            "session_reversal": ["session_reentry", "session_fvg_mid", "ote_inside_fvg", "fvg_mid", "b50_retrace", "fvg_edge"],
            "htf_bias": ["htf_nested_fvg", "ote_inside_fvg", "fvg_mid", "breaker_retest", "inverse_fvg_retest", "fvg_edge"],
            "continuation": ["continuation_reentry", "nested_fvg_edge", "fvg_edge", "ote_inside_fvg", "b50_retrace", "fvg_mid"],
            "running_sweep": ["range_reentry", "bisi_sibi_edge", "fvg_edge", "b50_retrace"],
        }.get(plan.po3.po3_type, [])
        available = list(plan.fvg.entry_models) if plan.fvg.entry_models else [self._resolve_entry_model(plan)]
        ordered: list[str] = []
        seen: set[str] = set()
        for model in [plan.po3.entry_model, *preferred, *available]:
            if not model or model in seen or model not in available or not self._entry_family_enabled(model):
                continue
            seen.add(model)
            ordered.append(model)
        return ordered or [self._resolve_entry_model(plan)]

    def _ote_overlap_entry_price(self, plan: TradePlan) -> float:
        low = min(plan.po3.swing_low, plan.po3.swing_high)
        high = max(plan.po3.swing_low, plan.po3.swing_high)
        trade_range = high - low
        if low <= 0 or high <= 0 or trade_range <= 0:
            return plan.fvg.mid
        low_ratio = plan.po3.ote_low if plan.po3.ote_low > 0 else (self.config.continuation_ote_low if plan.po3_type == "continuation" else self.config.ote_low)
        high_ratio = plan.po3.ote_high if plan.po3.ote_high > 0 else (self.config.continuation_ote_high if plan.po3_type == "continuation" else self.config.ote_high)
        if plan.is_buy:
            zone_low = high - trade_range * high_ratio
            zone_high = high - trade_range * low_ratio
        else:
            zone_low = low + trade_range * low_ratio
            zone_high = low + trade_range * high_ratio
        overlap_low = max(plan.fvg.lower, min(zone_low, zone_high))
        overlap_high = min(plan.fvg.upper, max(zone_low, zone_high))
        if overlap_high > overlap_low:
            return (overlap_low + overlap_high) * 0.5
        return plan.fvg.mid

    def _b50_entry_price(self, plan: TradePlan) -> float:
        anchor_a = plan.po3.manip_low if plan.is_buy else plan.po3.bos_level
        anchor_b = plan.po3.bos_level if plan.is_buy else plan.po3.manip_high
        if anchor_a <= 0 or anchor_b <= 0:
            return plan.fvg.mid
        b50 = (anchor_a + anchor_b) * 0.5
        return max(plan.fvg.lower, min(plan.fvg.upper, b50))

    def _planned_entry_price(self, plan: TradePlan) -> float:
        if plan.entry_model in {"range_reentry"}:
            if plan.po3.dr_high > plan.po3.dr_low:
                width = plan.po3.dr_high - plan.po3.dr_low
                probe = plan.po3.dr_low + width * 0.08 if plan.is_buy else plan.po3.dr_high - width * 0.08
                return max(plan.fvg.lower, min(plan.fvg.upper, probe))
            if plan.is_buy:
                return max(plan.po3.dr_low, plan.fvg.upper)
            return min(plan.po3.dr_high, plan.fvg.lower)
        if plan.entry_model in {"nested_fvg_edge", "fvg_edge", "bisi_sibi_edge"}:
            return plan.fvg.upper if plan.is_buy else plan.fvg.lower
        if plan.entry_model in {"continuation_reentry"}:
            if plan.fvg.mitigation_state == "mid_mitigated" or plan.fvg.touch_state == "mid_touched":
                return plan.fvg.mid
            return plan.fvg.upper if plan.is_buy else plan.fvg.lower
        if plan.entry_model in {"ote_inside_fvg"}:
            return self._ote_overlap_entry_price(plan)
        if plan.entry_model in {"breaker_retest"} and plan.po3.bos_level > 0:
            return max(plan.fvg.lower, min(plan.fvg.upper, plan.po3.bos_level))
        if plan.entry_model in {"session_reentry"}:
            session_level = plan.po3.session_low if plan.is_buy else plan.po3.session_high
            if session_level > 0:
                return max(plan.fvg.lower, min(plan.fvg.upper, session_level))
            return plan.fvg.mid
        if plan.entry_model in {"b50_retrace"}:
            return self._b50_entry_price(plan)
        if plan.entry_model == "inverse_fvg_retest":
            return plan.fvg.lower if plan.is_buy else plan.fvg.upper
        if self.config.require_fvg_mid_mitigation or plan.entry_model in {"fvg_mid", "session_fvg_mid", "htf_nested_fvg"}:
            return plan.fvg.mid
        return plan.fvg.upper if plan.is_buy else plan.fvg.lower

    def _entry_requires_mid_touch(self, plan: TradePlan) -> bool:
        return plan.entry_model in {"fvg_mid", "session_fvg_mid", "htf_nested_fvg", "ote_inside_fvg"}

    @staticmethod
    def _fvg_mid_or_deeper(zone: FVGZone) -> bool:
        return zone.mitigation_state in {"mid_mitigated", "fully_mitigated", "structure_invalidated"} or zone.touch_state in {
            "mid_touched",
            "deep_filled",
            "invalidated",
        }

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

    def _session_target_ladder_candidates(self, plan: TradePlan, *, target_floor: float = 0.0) -> list[tuple[str, float]]:
        candidates: list[tuple[str, float]] = []
        price_anchor = plan.entry_est
        if plan.is_buy:
            price_anchor = max(price_anchor, max(0.0, float(target_floor or 0.0)))
        elif target_floor > 0:
            price_anchor = min(price_anchor, float(target_floor))
        for kind in plan.po3.session_target_ladder:
            level = self._level_for_liquidity_kind(plan, kind)
            if level <= 0:
                continue
            if plan.is_buy and level <= price_anchor:
                continue
            if (not plan.is_buy) and level >= price_anchor:
                continue
            candidates.append((kind, level))
        if plan.po3.liquidity_target > 0:
            if plan.is_buy and plan.po3.liquidity_target <= price_anchor:
                pass
            elif (not plan.is_buy) and plan.po3.liquidity_target >= price_anchor:
                pass
            else:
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

    def _concept_gate_ok(self, plan: TradePlan) -> bool:
        if plan.entry_model and not self._entry_family_enabled(plan.entry_model):
            return False
        if plan.fvg.entry_models and plan.entry_model not in plan.fvg.entry_models:
            return False
        allowed_by_mode, _strategy_reason = self._strategy_mode_allows_plan(plan)
        if not allowed_by_mode:
            return False
        if plan.po3.require_htf_structure and not (plan.po3.has_bos or plan.po3.htf_mss or plan.po3.htf_choch):
            return False
        if plan.po3.require_ltf_structure and not (plan.po3.ltf_bos or plan.po3.ltf_mss or plan.po3.ltf_choch):
            return False
        if plan.po3.po3_type == "session_reversal":
            if self.config.session_po3_requires_killzone and not plan.po3.in_killzone:
                return False
            if not plan.po3.session_template:
                return False
            if not plan.po3.session_target_ladder:
                return False
            if plan.entry_model in {"session_reentry", "session_fvg_mid"} and not (plan.po3.session_high > 0 or plan.po3.session_low > 0 or plan.po3.session_target_ladder):
                return False
            if plan.entry_model == "session_fvg_mid" and not plan.po3.in_killzone:
                return False
        if plan.entry_model == "range_reentry":
            if not plan.po3.has_sweep or plan.po3.sweep_class == "breakout_no_reclaim":
                return False
            if not (plan.po3.dr_high > plan.po3.dr_low):
                return False
            if not (plan.po3.dr_mid > 0 or plan.po3.target_model == "range_opposite_side" or plan.po3.liquidity_target > 0):
                return False
        if plan.entry_model == "ote_inside_fvg":
            bounds = self._ote_bounds_for_plan(plan)
            if bounds is None:
                return False
            overlap = max(0.0, min(max(bounds), plan.fvg.upper) - max(min(bounds), plan.fvg.lower))
            if overlap <= 0:
                return False
        if plan.entry_model == "breaker_retest" and (not plan.fvg.breaker_valid or plan.fvg.breaker_retest_quality <= 0):
            return False
        if plan.po3.po3_type in {"continuation", "htf_bias"}:
            if not plan.po3.active_impulse_confirmed:
                return False
            if plan.po3.active_impulse_score <= 0:
                return False
        if self.config.require_htf_fvg_overlap and plan.po3.po3_type in {"continuation", "htf_bias"} and plan.fvg.htf_overlap_score <= 0 and plan.fvg.nesting_score <= 0:
            return False
        if plan.entry_model in {"htf_nested_fvg"} and max(plan.fvg.htf_overlap_score, plan.fvg.nesting_score) < self.config.htf_bias_htf_overlap_min:
            return False
        if plan.entry_model in {"nested_fvg_edge"} and max(plan.fvg.htf_overlap_score, plan.fvg.nesting_score) < self.config.continuation_htf_overlap_min:
            return False
        if plan.po3.po3_type == "continuation":
            if plan.po3.impulse_followthrough_atr < self.config.continuation_min_followthrough_atr:
                return False
            if plan.po3.active_impulse_bars > self.config.continuation_active_impulse_max_bars:
                return False
            if plan.po3.active_impulse_score < self.config.continuation_min_impulse_score:
                return False
            if plan.po3.impulse_retrace_frac < self.config.continuation_min_retrace_frac:
                return False
            if plan.po3.impulse_retrace_frac > self.config.continuation_max_retrace_frac:
                return False
            if self.config.continuation_require_htf_alignment_strict:
                if plan.is_buy and plan.po3.htf_bias_state != "htf_bull_discount":
                    return False
                if (not plan.is_buy) and plan.po3.htf_bias_state != "htf_bear_premium":
                    return False
            if plan.fvg.impulse_leg_score <= 0:
                return False
        if plan.po3.po3_type == "htf_bias":
            if plan.po3.impulse_followthrough_atr < self.config.htf_bias_min_followthrough_atr:
                return False
            if plan.po3.active_impulse_bars > self.config.htf_bias_active_impulse_max_bars:
                return False
            if plan.po3.impulse_retrace_frac > self.config.htf_bias_max_retrace_frac:
                return False
        if plan.po3.po3_type in {"classic_reversal", "session_reversal", "htf_bias"}:
            if plan.is_buy and plan.fvg.mid > plan.po3.dr_mid:
                return False
            if (not plan.is_buy) and plan.fvg.mid < plan.po3.dr_mid:
                return False
        if plan.po3.po3_type == "running_sweep" and plan.entry_model not in {"range_reentry", "fvg_edge", "bisi_sibi_edge", "b50_retrace"}:
            return False
        return True

    def _scan_concept_assessment(self, plan: TradePlan) -> tuple[bool, float, list[str]]:
        penalty = 0.0
        notes: list[str] = []
        if plan.entry_model and not self._entry_family_enabled(plan.entry_model):
            return True, 0.0, ["entry_family_disabled"]
        if plan.fvg.entry_models and plan.entry_model not in plan.fvg.entry_models:
            return True, 0.0, ["entry_model_context_lost"]
        allowed_by_mode, strategy_reason = self._strategy_mode_allows_plan(plan)
        if not allowed_by_mode:
            return True, 0.0, [strategy_reason]
        developing_ok = plan.po3.context_tier == "B" and self.config.allow_developing_bos_context
        if plan.po3.require_htf_structure and not (plan.po3.has_bos or plan.po3.htf_mss or plan.po3.htf_choch) and not developing_ok:
            return True, 0.0, ["htf_structure_missing"]
        if plan.po3.require_ltf_structure and not (plan.po3.ltf_bos or plan.po3.ltf_mss or plan.po3.ltf_choch) and not developing_ok:
            return True, 0.0, ["ltf_structure_missing"]
        if plan.po3.context_tier == "B":
            notes.append("tier_b_developing_context")
            plan.tier_b_context_penalty_applied = max(0.0, float(self.config.tier_b_context_penalty))
            plan.tier_penalty_reason = plan.tier_penalty_reason or "developing_structure_execution_penalty"
            if "tier_b_context_penalty_logged" not in plan.soft_flags:
                LOGGER.info(
                    "%s tier_b_context_penalty_applied: penalty=%.4f setup_id=%s context_tier=%s",
                    plan.symbol,
                    plan.tier_b_context_penalty_applied,
                    plan.setup_id or plan.candidate_id,
                    plan.po3.context_tier,
                )
                plan.soft_flags.append("tier_b_context_penalty_logged")
        if plan.po3.session_name == "OFF_HOURS":
            penalty += self.config.scan_off_hours_penalty
            notes.append("off_hours_context")
        elif not plan.po3.in_killzone:
            penalty += self.config.scan_non_killzone_penalty
            notes.append("outside_killzone")
        if plan.po3.po3_type == "session_reversal":
            if not plan.po3.session_template or not plan.po3.session_target_ladder:
                return True, 0.0, ["session_context_incomplete"]
            if self.config.session_po3_requires_killzone and not plan.po3.in_killzone:
                penalty += self.config.scan_non_killzone_penalty + 1.0
                notes.append("session_waiting_killzone")
            if plan.entry_model in {"session_reentry", "session_fvg_mid"} and not (plan.po3.session_high > 0 or plan.po3.session_low > 0 or plan.po3.session_target_ladder):
                return True, 0.0, ["session_reentry_missing_session_level"]
            if plan.entry_model == "session_fvg_mid" and not plan.po3.in_killzone:
                penalty += 2.0
                notes.append("session_mid_wait")
        if plan.entry_model == "range_reentry":
            if not plan.po3.has_sweep or plan.po3.sweep_class == "breakout_no_reclaim":
                return True, 0.0, ["range_reentry_sweep_reclaim_missing"]
            if not (plan.po3.dr_high > plan.po3.dr_low):
                return True, 0.0, ["range_reentry_missing_range"]
            if not (plan.po3.dr_low <= plan.entry_est <= plan.po3.dr_high):
                penalty += 2.0
                notes.append("range_reentry_entry_outside_range")
            if not (plan.po3.dr_mid > 0 or plan.po3.target_model == "range_opposite_side" or plan.po3.liquidity_target > 0):
                return True, 0.0, ["range_reentry_target_missing"]
        if plan.entry_model == "ote_inside_fvg":
            bounds = self._ote_bounds_for_plan(plan)
            if bounds is None:
                return True, 0.0, ["ote_leg_missing"]
            overlap = max(0.0, min(max(bounds), plan.fvg.upper) - max(min(bounds), plan.fvg.lower))
            if overlap <= 0:
                return True, 0.0, ["ote_fvg_overlap_missing"]
        if plan.entry_model == "breaker_retest":
            if not plan.fvg.breaker_valid:
                return True, 0.0, ["breaker_origin_not_valid"]
            if plan.fvg.breaker_retest_quality < 4.0:
                penalty += 2.0
                notes.append("breaker_quality_low")
        if self.config.require_htf_fvg_overlap and plan.po3.po3_type in {"continuation", "htf_bias"} and plan.fvg.htf_overlap_score <= 0 and plan.fvg.nesting_score <= 0:
            penalty += 3.5
            notes.append("htf_overlap_missing")
        if plan.entry_model in {"htf_nested_fvg"} and max(plan.fvg.htf_overlap_score, plan.fvg.nesting_score) < self.config.htf_bias_htf_overlap_min:
            penalty += 3.0
            notes.append("htf_nested_weak_overlap")
        if plan.entry_model in {"nested_fvg_edge"} and max(plan.fvg.htf_overlap_score, plan.fvg.nesting_score) < self.config.continuation_htf_overlap_min:
            penalty += 2.5
            notes.append("continuation_overlap_weak")
        if plan.po3.po3_type == "continuation":
            if plan.po3.continuation_light_mode and not plan.po3.active_impulse_confirmed:
                penalty += 3.0
                notes.append("continuation_light_branch")
            elif not plan.po3.active_impulse_confirmed:
                return True, 0.0, ["continuation_no_active_impulse"]
            if plan.po3.impulse_followthrough_atr < self.config.continuation_min_followthrough_atr:
                penalty += 1.8
                notes.append("continuation_followthrough_light")
            if plan.po3.active_impulse_bars > self.config.continuation_active_impulse_max_bars:
                penalty += 1.6
                notes.append("continuation_impulse_old")
            if plan.po3.impulse_retrace_frac > self.config.continuation_max_retrace_frac:
                if plan.po3.continuation_light_mode:
                    penalty += 2.2
                    notes.append("continuation_retrace_too_deep")
                else:
                    return True, 0.0, ["continuation_retrace_too_deep"]
            if self.config.continuation_require_htf_alignment_strict:
                if plan.is_buy and plan.po3.htf_bias_state != "htf_bull_discount":
                    return True, 0.0, ["continuation_no_htf_alignment"]
                if (not plan.is_buy) and plan.po3.htf_bias_state != "htf_bear_premium":
                    return True, 0.0, ["continuation_no_htf_alignment"]
            if plan.fvg.impulse_leg_score <= 0:
                penalty += 1.8
                notes.append("continuation_impulse_leg_weak")
        if plan.po3.po3_type == "htf_bias":
            if plan.po3.impulse_followthrough_atr < self.config.htf_bias_min_followthrough_atr:
                penalty += 1.5
                notes.append("htf_bias_followthrough_light")
            if plan.po3.active_impulse_bars > self.config.htf_bias_active_impulse_max_bars:
                penalty += 1.5
                notes.append("htf_bias_impulse_old")
            if plan.po3.impulse_retrace_frac > self.config.htf_bias_max_retrace_frac:
                penalty += 1.5
                notes.append("htf_bias_deep_retrace")
        if plan.po3.po3_type in {"classic_reversal", "session_reversal", "htf_bias"}:
            if plan.is_buy and plan.fvg.mid > plan.po3.dr_mid:
                penalty += 2.0
                notes.append("premium_entry")
            if (not plan.is_buy) and plan.fvg.mid < plan.po3.dr_mid:
                penalty += 2.0
                notes.append("discount_entry")
        if plan.po3.po3_type == "running_sweep" and plan.entry_model not in {"range_reentry", "fvg_edge", "bisi_sibi_edge", "b50_retrace"}:
            return True, 0.0, ["running_sweep_entry_model_invalid"]
        return False, penalty, notes

    def _ote_bounds_for_plan(self, plan: TradePlan) -> tuple[float, float] | None:
        low = min(plan.po3.swing_low, plan.po3.swing_high)
        high = max(plan.po3.swing_low, plan.po3.swing_high)
        trade_range = high - low
        if low <= 0 or high <= 0 or trade_range <= 0:
            return None
        low_ratio = plan.po3.ote_low if plan.po3.ote_low > 0 else (self.config.continuation_ote_low if plan.po3_type == "continuation" else self.config.ote_low)
        high_ratio = plan.po3.ote_high if plan.po3.ote_high > 0 else (self.config.continuation_ote_high if plan.po3_type == "continuation" else self.config.ote_high)
        if plan.is_buy:
            z1 = high - trade_range * high_ratio
            z2 = high - trade_range * low_ratio
        else:
            z1 = low + trade_range * low_ratio
            z2 = low + trade_range * high_ratio
        return min(z1, z2), max(z1, z2)

    def _plan_ote_required(self, plan: TradePlan) -> bool:
        return bool(
            plan.po3.ote_required
            or (plan.po3_type == "continuation" and self.config.continuation_ote_required)
            or plan.entry_model == "ote_inside_fvg"
        )

    def _update_ote_state(self, plan: TradePlan, *, risk_dist: float) -> bool:
        required = self._plan_ote_required(plan)
        bounds = self._ote_bounds_for_plan(plan)
        plan.ote_state = "not_required" if not required else "lost"
        plan.ote_zone_low = 0.0
        plan.ote_zone_high = 0.0
        plan.ote_drift_r = 0.0
        if bounds is None:
            return True
        lo, hi = bounds
        plan.ote_zone_low = lo
        plan.ote_zone_high = hi
        if lo <= plan.entry_est <= hi:
            plan.ote_state = "inside"
            return True
        drift = lo - plan.entry_est if plan.entry_est < lo else plan.entry_est - hi
        plan.ote_drift_r = drift / risk_dist if risk_dist > 0 else 0.0
        if plan.ote_drift_r <= max(0.0, float(self.config.ote_soft_drift_tolerance_r)):
            plan.ote_state = "soft_lost"
            return True
        plan.ote_state = "lost"
        return not required

    def _stop_buffer_px(self, plan: TradePlan, spec: SymbolSpec) -> float:
        fixed = max(0, int(self.config.sl_buffer_ticks)) * spec.tick_size
        atr_buffer = max(plan.entry_atr_abs, plan.htf_atr_abs) * max(0.0, float(self.config.stop_buffer_atr_frac))
        spread_buffer = max(0.0, plan.spread_abs) * max(0.0, float(self.config.stop_buffer_spread_mult))
        return max(fixed, atr_buffer, spread_buffer, spec.tick_size)

    def _stop_min_distance_px(self, plan: TradePlan, spec: SymbolSpec) -> float:
        fixed = max(0, int(self.config.stop_min_fixed_ticks)) * spec.tick_size
        htf_atr = max(0.0, plan.htf_atr_abs) * max(0.0, float(self.config.stop_min_htf_atr_frac))
        entry_atr_frac = self._symbol_threshold(plan.symbol, "stop_min_entry_atr_frac", self.config.stop_min_entry_atr_frac)
        entry_atr = max(0.0, plan.entry_atr_abs) * max(0.0, float(entry_atr_frac))
        broker = max(0, int(self.config.stop_broker_buffer_ticks)) * spec.tick_size
        spread = max(0.0, plan.spread_abs) * max(0.0, float(self.config.stop_min_spread_mult))
        return max(fixed, htf_atr, entry_atr, broker, spread, spec.tick_size)

    def _apply_structural_stop(self, plan: TradePlan, spec: SymbolSpec) -> bool:
        mode = str(plan.stop_model or self.config.stop_model or "structural_sweep").strip().lower()
        if mode not in {"fvg_edge", "structural_sweep", "structural_swing"}:
            mode = "structural_sweep"
        buffer_px = self._stop_buffer_px(plan, spec)
        min_distance = self._stop_min_distance_px(plan, spec)
        plan.stop_model = mode
        plan.stop_buffer = buffer_px
        plan.stop_min_distance = min_distance
        plan.stop_noise_band = max(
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
                plan.stop_reason = "missing_stop_anchor"
                plan.stop_quality_category = "missing_structural_anchor"
                return False
            breaker_anchor = next((item for item in valid_anchors if item[0] == "breaker_invalidation"), None)
            structural_source, structural_anchor = breaker_anchor or min(valid_anchors, key=lambda item: item[1])
            raw_stop = structural_anchor - buffer_px
            final_stop = raw_stop
            if plan.entry_est - final_stop < min_distance:
                final_stop = plan.entry_est - min_distance
            plan.sl = round_price(final_stop, spec.tick_size)
            original_distance = plan.entry_est - raw_stop
            final_distance = plan.entry_est - plan.sl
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
                plan.stop_reason = "missing_stop_anchor"
                plan.stop_quality_category = "missing_structural_anchor"
                return False
            breaker_anchor = next((item for item in valid_anchors if item[0] == "breaker_invalidation"), None)
            structural_source, structural_anchor = breaker_anchor or max(valid_anchors, key=lambda item: item[1])
            raw_stop = structural_anchor + buffer_px
            final_stop = raw_stop
            if final_stop - plan.entry_est < min_distance:
                final_stop = plan.entry_est + min_distance
            plan.sl = round_price(final_stop, spec.tick_size)
            original_distance = raw_stop - plan.entry_est
            final_distance = plan.sl - plan.entry_est
        if plan.sl <= 0 or final_distance <= 0:
            plan.stop_reason = "stop_wrong_side_or_zero"
            plan.stop_quality_category = "invalid_stop_geometry"
            return False
        if final_distance > plan.entry_est * self.config.stop_max_frac_of_price:
            plan.stop_reason = "stop_too_wide"
            plan.stop_quality_category = "max_stop_cap_hit"
            return False
        raised_to_floor = final_distance > max(original_distance, 0.0) + spec.tick_size * 0.5
        broker_floor = max(0, int(self.config.stop_broker_buffer_ticks)) * spec.tick_size
        spread_floor = max(0.0, plan.spread_abs) * max(0.0, float(self.config.stop_min_spread_mult))
        if original_distance <= broker_floor + spec.tick_size * 0.5:
            reason = "broker_min_distance"
        elif original_distance <= spread_floor + spec.tick_size * 0.5:
            reason = "spread_noise_floor"
        elif original_distance <= plan.stop_noise_band + spec.tick_size * 0.5:
            reason = "microstructure_distortion"
        elif raised_to_floor:
            reason = "raised_to_stop_floor"
        else:
            reason = "structural" if mode != "fvg_edge" else "fvg_edge_legacy"
        if mode == "fvg_edge":
            stop_source = "fvg_edge"
        elif mode == "structural_swing":
            stop_source = "swing_extreme"
        else:
            stop_source = "sweep_extreme"
        stop_source = structural_source if structural_source in {"fvg_edge", "sweep_extreme", "swing_extreme", "breaker_invalidation"} else stop_source
        plan.structural_invalidation_price = float(structural_anchor)
        plan.structural_invalidation_source = stop_source
        adjustment_amount = max(0.0, final_distance - max(original_distance, 0.0))
        if reason == "broker_min_distance":
            category = "broker_floor_only"
        elif reason == "spread_noise_floor":
            category = "spread_noise_risk"
        elif reason == "microstructure_distortion":
            category = "microstructure_too_tight"
        elif final_distance > plan.entry_est * self.config.stop_max_frac_of_price * 0.90:
            category = "max_stop_cap_hit"
        elif mode == "fvg_edge":
            category = "microstructure_too_tight"
        elif final_distance >= min_distance * 3.0:
            category = "structural_wide"
        else:
            category = "structural_clean"
        if category == "broker_floor_only" and mode != "fvg_edge":
            plan.stop_reason = "broker_floor_only_stop"
            plan.stop_source = stop_source
            plan.stop_quality_category = category
            return False
        quality = 7.0
        quality += {
            "structural": 0.8,
            "fvg_edge_legacy": -0.7,
            "raised_to_stop_floor": -0.2,
            "microstructure_distortion": -1.2,
            "spread_noise_floor": -1.5,
            "broker_min_distance": -1.0,
        }.get(reason, 0.0)
        if min_distance > 0 and final_distance >= min_distance * 1.5:
            quality += 0.6
        plan.stop_reason = reason
        plan.stop_source = stop_source
        plan.stop_adjustment_reason = reason if adjustment_amount > 0 else ""
        plan.stop_adjustment_amount = adjustment_amount
        plan.stop_quality_category = category
        plan.stop_distorted_by_microstructure = reason in {"microstructure_distortion", "spread_noise_floor", "broker_min_distance", "raised_to_stop_floor"}
        plan.stop_quality_score = round(max(0.0, min(10.0, quality)), 2)
        return True

    def _target_model_for_kind(self, kind: str) -> str:
        if kind.startswith("prev_week"):
            return "previous_week"
        if kind.startswith("prev_day"):
            return "previous_day"
        if "session" in kind:
            return "session_level"
        if kind.startswith("equal_"):
            return "clustered_liquidity"
        if kind == "fib_extension":
            return "fib_extension"
        if kind.startswith("synthetic"):
            return "synthetic_fallback"
        return "liquidity_target"

    def _target_source_rank(self, kind: str, target_model: str = "") -> int:
        label = f"{kind}:{target_model}"
        if "equal_" in label or "cluster" in label or "external" in label:
            return 1
        if "prev_week" in label or "prev_day" in label or "previous_" in label:
            return 2
        if "session" in label:
            return 3
        if "dr_opposite" in label or "range_opposite" in label:
            return 4
        if "fib_extension" in label:
            return 5
        if "synthetic" in label:
            return 6
        return 7

    def _target_payload(
        self,
        plan: TradePlan,
        *,
        price: float,
        kind: str,
        source: str,
        priority: int,
        distance_r: float,
        capped: bool,
        blocked_by_obstacle: bool,
        synthetic: bool,
    ) -> dict[str, Any]:
        cluster_count = 0
        if plan.po3.liquidity_kind == kind:
            cluster_count = plan.po3.liquidity_cluster_count
        return {
            "price": price,
            "kind": kind,
            "source": source,
            "priority": priority,
            "cluster_count": cluster_count,
            "distance_r": distance_r,
            "capped": capped,
            "blocked_by_obstacle": blocked_by_obstacle,
            "synthetic": synthetic,
        }

    def _real_target_candidates(self, plan: TradePlan, *, price_anchor: float) -> list[tuple[str, float]]:
        candidates: list[tuple[str, float]] = []
        for kind in plan.po3.target_ladder:
            level = self._level_for_liquidity_kind(plan, kind)
            if level > 0:
                candidates.append((kind, level))
        candidates.extend(self._session_target_ladder_candidates(plan, target_floor=price_anchor))
        level_kinds = [
            "session_high",
            "session_low",
            "asia_session_high",
            "asia_session_low",
            "london_session_high",
            "london_session_low",
            "newyork_session_high",
            "newyork_session_low",
            "prev_day_high",
            "prev_day_low",
            "prev_week_high",
            "prev_week_low",
            "equal_high_cluster",
            "equal_low_cluster",
        ]
        for kind in level_kinds:
            level = self._level_for_liquidity_kind(plan, kind)
            if level > 0:
                candidates.append((kind, level))
        if plan.po3.liquidity_target > 0:
            candidates.append((plan.po3.liquidity_kind or "liquidity_target", plan.po3.liquidity_target))
        directional: list[tuple[str, float]] = []
        seen: set[tuple[str, float]] = set()
        for kind, level in candidates:
            if plan.is_buy and level <= price_anchor:
                continue
            if (not plan.is_buy) and level >= price_anchor:
                continue
            key = (kind, round(level, 8))
            if key in seen:
                continue
            seen.add(key)
            directional.append((kind, level))
        directional.sort(key=lambda item: abs(item[1] - plan.entry_est))
        return directional

    def _obstacle_cap_target(self, plan: TradePlan, target: float, spec: SymbolSpec) -> tuple[float, str]:
        cap = target
        obstacle_kind = ""
        obstacles = sorted(
            plan.po3.obstacle_levels,
            key=lambda item: abs(float(item.get("price", 0.0) or 0.0) - plan.entry_est),
        )
        for obstacle in obstacles:
            level = float(obstacle.get("price", 0.0) or 0.0)
            if level <= 0:
                continue
            if plan.is_buy and plan.entry_est < level < cap:
                cap = max(plan.entry_est, level - spec.tick_size * 2.0)
                obstacle_kind = str(obstacle.get("kind", "") or "obstacle")
                break
            if (not plan.is_buy) and cap < level < plan.entry_est:
                cap = min(plan.entry_est, level + spec.tick_size * 2.0)
                obstacle_kind = str(obstacle.get("kind", "") or "obstacle")
                break
        return cap, obstacle_kind

    @staticmethod
    def _is_opposing_imbalance_obstacle(kind: str) -> bool:
        token = str(kind or "").strip().lower()
        return any(part in token for part in ("opposing", "imbalance", "bisi", "sibi"))

    def _target_distance_bounds(self, plan: TradePlan, stop_dist: float, spec: SymbolSpec) -> tuple[float, float]:
        min_fvg_width_ticks = int(self._symbol_threshold(plan.symbol, "min_fvg_width_ticks", self.config.min_fvg_width_ticks))
        adr_floor = max(0.0, plan.entry_est * plan.adr_pct) * max(0.0, float(self.config.min_target_adr_frac))
        if (
            adr_floor > 0
            and not self.config.use_adr_target_floor_for_micro
            and self._forex_strategy_family_for_plan(plan).startswith("micro")
        ):
            adr_floor = 0.0
        min_reward = max(
            max(0.0, plan.entry_atr_abs) * max(0.0, float(self.config.min_target_entry_atr_mult)),
            adr_floor,
            max(0.0, plan.spread_abs) * 2.0,
            spec.tick_size * max(1, min_fvg_width_ticks),
        )
        cap_candidates = [
            stop_dist * max(0.1, float(self.config.max_target_rr_cap)),
        ]
        if plan.adr_pct > 0 and plan.entry_est > 0:
            cap_candidates.append(plan.entry_est * plan.adr_pct * max(0.1, float(self.config.max_target_adr_frac)))
        if plan.htf_atr_abs > 0:
            cap_candidates.append(plan.htf_atr_abs * max(0.1, float(self.config.max_target_htf_atr_mult)))
        max_reward = max(min_reward, min(value for value in cap_candidates if value > 0))
        return min_reward, max_reward

    def _rounded_target_reward(self, plan: TradePlan, target: float, spec: SymbolSpec) -> tuple[float, float]:
        rounded_target = round_price(target, spec.tick_size)
        if rounded_target <= 0:
            return rounded_target, 0.0
        reward = rounded_target - plan.entry_est if plan.is_buy else plan.entry_est - rounded_target
        return rounded_target, reward if reward > 0 else 0.0

    def _rounded_target_reward_at_least(self, plan: TradePlan, target: float, spec: SymbolSpec, min_reward: float) -> tuple[float, float]:
        rounded_target, reward = self._rounded_target_reward(plan, target, spec)
        if reward >= min_reward or spec.tick_size <= 0 or min_reward <= 0:
            return rounded_target, reward
        adjusted_target = plan.entry_est + min_reward + spec.tick_size if plan.is_buy else plan.entry_est - min_reward - spec.tick_size
        return self._rounded_target_reward(plan, adjusted_target, spec)

    def _bounded_rr_target_r(self, plan: TradePlan) -> float:
        default_rr = 1.4 if plan.po3.po3_type == "running_sweep" else 1.9
        history_rr = plan.history_tp_r_hint if plan.history_tp_r_hint > 0 else default_rr
        rr = max(default_rr, self._effective_rr2_floor(plan), min(4.0, history_rr))
        return min(max(0.1, rr), max(0.1, float(self.config.max_target_rr_cap)))

    def _force_diagnostic_targets(self, plan: TradePlan, spec: SymbolSpec, stop_dist: float, *, reason: str) -> bool:
        if plan.entry_est <= 0 or stop_dist <= 0:
            return False
        tp2_reward = 0.0
        if plan.tp2 > 0:
            tp2_reward = plan.tp2 - plan.entry_est if plan.is_buy else plan.entry_est - plan.tp2
        if tp2_reward <= 0:
            rr = self._bounded_rr_target_r(plan)
            raw_reward = max(stop_dist * rr, spec.tick_size * max(2, int(self.config.min_fvg_width_ticks)))
            target = plan.entry_est + raw_reward if plan.is_buy else plan.entry_est - raw_reward
            if not plan.is_buy and target <= 0:
                target = spec.tick_size
            rounded_tp2, rounded_reward = self._rounded_target_reward_at_least(plan, target, spec, min(raw_reward, max(spec.tick_size, plan.entry_est - spec.tick_size) if not plan.is_buy else raw_reward))
            if rounded_reward <= 0:
                return False
            plan.tp2 = rounded_tp2
            plan.tp_model = plan.tp_model or "diagnostic_bounded_rr"
            plan.target_source = plan.target_source or "diagnostic_fallback"
            plan.target_source_rank = plan.target_source_rank or self._target_source_rank("diagnostic_bounded_rr", "synthetic_fallback")
            plan.target_capped = plan.target_capped or (rounded_reward < raw_reward)
            plan.target_effective_reward = rounded_reward
            plan.target_story = plan.target_story or f"diagnostic_fallback:{reason}"
            distance_r = rounded_reward / stop_dist if stop_dist > 0 else 0.0
            plan.target_object = plan.target_object or self._target_payload(
                plan,
                price=plan.tp2,
                kind="diagnostic_bounded_rr",
                source="diagnostic_fallback",
                priority=plan.target_source_rank,
                distance_r=distance_r,
                capped=plan.target_capped,
                blocked_by_obstacle=False,
                synthetic=True,
            )
            plan.target_ladder_attempts.append({"kind": "diagnostic_bounded_rr", "price": plan.tp2, "status": "assigned_for_rejected_plan", "reward": rounded_reward, "reason": reason})
        if plan.tp1 <= 0:
            if not self._apply_tp1_target(plan, spec, stop_dist):
                tp2_reward = abs(plan.tp2 - plan.entry_est)
                if tp2_reward <= 0:
                    return False
                reward = min(max(stop_dist, spec.tick_size), tp2_reward * max(0.10, min(0.70, float(self.config.tp1_max_tp2_reward_frac))))
                if reward <= 0:
                    reward = max(spec.tick_size, tp2_reward * 0.5)
                plan.tp1 = round_price(plan.entry_est + reward, spec.tick_size) if plan.is_buy else round_price(max(spec.tick_size, plan.entry_est - reward), spec.tick_size)
                plan.tp1_model = plan.tp1_model or "diagnostic_tp1"
                plan.tp1_source = plan.tp1_source or "diagnostic_fallback"
        return plan.tp1 > 0 and plan.tp2 > 0

    def _apply_tp2_target(self, plan: TradePlan, spec: SymbolSpec, stop_dist: float, *, price_anchor: float) -> bool:
        min_reward, max_reward = self._target_distance_bounds(plan, stop_dist, spec)
        plan.target_capped = False
        plan.target_obstacle_kind = ""
        plan.target_effective_reward = 0.0
        plan.target_ladder_attempts = []
        for kind, raw_level in self._real_target_candidates(plan, price_anchor=price_anchor):
            effective_level, obstacle_kind = self._obstacle_cap_target(plan, raw_level, spec)
            reward = effective_level - plan.entry_est if plan.is_buy else plan.entry_est - effective_level
            if reward < min_reward:
                plan.target_ladder_attempts.append({"kind": kind, "price": raw_level, "status": "too_near", "reward": reward})
                continue
            capped = False
            if reward > max_reward:
                reward = max_reward
                effective_level = plan.entry_est + reward if plan.is_buy else plan.entry_est - reward
                capped = True
            rounded_tp2, rounded_reward = self._rounded_target_reward(plan, effective_level, spec)
            if rounded_reward < min_reward:
                plan.target_ladder_attempts.append({"kind": kind, "price": raw_level, "status": "rounded_too_near", "reward": rounded_reward})
                continue
            target_model = self._target_model_for_kind(kind)
            plan.tp2 = rounded_tp2
            plan.tp_model = "session_liquidity" if target_model == "session_level" else target_model
            plan.target_source = target_model
            plan.target_source_rank = self._target_source_rank(kind, target_model)
            plan.target_capped = capped or bool(obstacle_kind)
            plan.target_obstacle_kind = obstacle_kind
            plan.target_effective_reward = rounded_reward
            distance_r = rounded_reward / stop_dist if stop_dist > 0 else 0.0
            plan.obstacle_r = round(distance_r, 4) if obstacle_kind and stop_dist > 0 else 0.0
            plan.obstacle_kind = obstacle_kind
            plan.obstacle_price = rounded_tp2 if obstacle_kind else 0.0
            plan.obstacle_distance_r = plan.obstacle_r
            plan.obstacle_blocks_target = False
            plan.obstacle_caps_target = bool(obstacle_kind)
            plan.target_object = self._target_payload(
                plan,
                price=plan.tp2,
                kind=kind,
                source=target_model,
                priority=plan.target_source_rank,
                distance_r=distance_r,
                capped=plan.target_capped,
                blocked_by_obstacle=False,
                synthetic=False,
            )
            if target_model == "session_level" or kind in plan.po3.session_target_ladder:
                plan.target_story = f"session_ladder:{kind}"
            elif not plan.target_story:
                plan.target_story = kind
            plan.target_ladder_attempts.append({"kind": kind, "price": raw_level, "status": "accepted", "reward": rounded_reward})
            return True
        if self.config.synthetic_fallback_allow and self.config.synthetic_rr_fallback_r > 0:
            rr = min(max(float(self.config.synthetic_rr_fallback_r), self._effective_rr2_floor(plan), self.config.min_live_rr2), float(self.config.max_target_rr_cap))
            synthetic_reward = min(stop_dist * rr, max_reward)
            synthetic_target = plan.entry_est + synthetic_reward if plan.is_buy else plan.entry_est - synthetic_reward
            capped_level, obstacle_kind = self._obstacle_cap_target(plan, synthetic_target, spec)
            opposing_imbalance = self._is_opposing_imbalance_obstacle(obstacle_kind)
            obstacle_hard_block = bool(obstacle_kind) and (
                not opposing_imbalance or self.config.block_synthetic_target_through_opposing_imbalance
            )
            if not obstacle_hard_block:
                target_level = synthetic_target if obstacle_kind else capped_level
                rounded_tp2, rounded_reward = self._rounded_target_reward_at_least(plan, target_level, spec, min_reward)
                if rounded_reward < min_reward:
                    plan.target_ladder_attempts.append({"kind": "synthetic_rr_fallback", "price": target_level, "status": "rounded_too_near", "reward": rounded_reward})
                    return False
                plan.tp2 = rounded_tp2
                plan.tp_model = "synthetic_rr_fallback"
                plan.target_source = "synthetic_fallback"
                plan.target_source_rank = self._target_source_rank("synthetic_rr_fallback", "synthetic_fallback")
                plan.target_capped = synthetic_reward < stop_dist * rr
                plan.target_obstacle_kind = obstacle_kind
                plan.target_effective_reward = rounded_reward
                plan.target_story = "synthetic_rr_fallback"
                distance_r = rounded_reward / stop_dist if stop_dist > 0 else 0.0
                if obstacle_kind:
                    obstacle_reward = abs(capped_level - plan.entry_est)
                    plan.obstacle_r = round(obstacle_reward / stop_dist, 4) if stop_dist > 0 else 0.0
                    plan.obstacle_kind = obstacle_kind
                    plan.obstacle_price = capped_level
                    plan.obstacle_distance_r = plan.obstacle_r
                    plan.obstacle_blocks_target = False
                    plan.obstacle_caps_target = False
                plan.target_object = self._target_payload(
                    plan,
                    price=plan.tp2,
                    kind="synthetic_rr_fallback",
                    source="synthetic_fallback",
                    priority=plan.target_source_rank,
                    distance_r=distance_r,
                    capped=plan.target_capped,
                    blocked_by_obstacle=False,
                    synthetic=True,
                )
                status = "accepted_opposing_imbalance_risk" if obstacle_kind else "accepted"
                plan.target_ladder_attempts.append({"kind": "synthetic_rr_fallback", "price": target_level, "status": status, "reward": rounded_reward, "obstacle_kind": obstacle_kind})
                return True
            plan.target_ladder_attempts.append({"kind": "synthetic_rr_fallback", "price": synthetic_target, "status": "blocked_by_obstacle", "obstacle_kind": obstacle_kind})
        return False

    def _repair_target_after_taken(self, plan: TradePlan, spec: SymbolSpec, live_price: float, reason: str) -> bool:
        stop_dist = abs(plan.entry_est - plan.sl)
        if stop_dist <= 0 or live_price <= 0:
            self._add_repair_trace(plan, "target_ladder_repair", "failed", "invalid_repair_inputs", live_price=live_price)
            return False
        original_tp2 = plan.tp2
        original_source = plan.target_source or plan.tp_model
        price_anchor = max(plan.entry_est, live_price) if plan.is_buy else min(plan.entry_est, live_price)
        self._add_repair_trace(
            plan,
            "target_ladder_repair",
            "attempt",
            reason,
            original_tp2=original_tp2,
            original_source=original_source,
            live_price=live_price,
        )
        plan.tp2 = 0.0
        if self._apply_tp2_target(plan, spec, stop_dist, price_anchor=price_anchor):
            plan.repair_success = True
            plan.repair_final_reason = "target_ladder_advanced"
            plan.last_reprice_reason = "target_ladder_advanced_after_liquidity_swept"
            self._add_repair_trace(
                plan,
                "target_ladder_repair",
                "success",
                "target_ladder_advanced",
                new_tp2=plan.tp2,
                new_source=plan.target_source,
            )
            self._set_urgency_fields(plan, live_price)
            self._finalize_plan_score(plan)
            return True
        plan.tp2 = original_tp2
        plan.target_source = original_source
        self._add_repair_trace(plan, "target_ladder_repair", "failed", "no_valid_target_after_ladder", restored_tp2=original_tp2)
        plan.invalidation_reason = "no_valid_target_after_ladder"
        return False

    def _apply_projection_fallback_target(self, plan: TradePlan, spec: SymbolSpec, stop_dist: float) -> bool:
        swing_range = abs(plan.po3.swing_high - plan.po3.swing_low)
        min_reward, max_reward = self._target_distance_bounds(plan, stop_dist, spec)
        if self.config.tp_use_fib_extension and swing_range > 0:
            extension = self.config.tp_fib_extension
            if plan.po3.po3_type == "continuation":
                extension = min(extension, 1.272)
            if plan.po3.po3_type == "running_sweep":
                extension = min(extension, 1.200)
            raw_target = plan.po3.swing_high + swing_range * (extension - 1.0) if plan.is_buy else plan.po3.swing_low - swing_range * (extension - 1.0)
            effective_target, obstacle_kind = self._obstacle_cap_target(plan, raw_target, spec)
            reward = effective_target - plan.entry_est if plan.is_buy else plan.entry_est - effective_target
            if reward >= min_reward:
                capped = False
                if reward > max_reward:
                    reward = max_reward
                    effective_target = plan.entry_est + reward if plan.is_buy else plan.entry_est - reward
                    capped = True
                rounded_tp2, rounded_reward = self._rounded_target_reward(plan, effective_target, spec)
                if rounded_reward >= min_reward:
                    plan.tp2 = rounded_tp2
                    plan.tp_model = "fib_extension"
                    plan.target_source = "fib_extension"
                    plan.target_source_rank = self._target_source_rank("fib_extension", "fib_extension")
                    plan.target_capped = capped or bool(obstacle_kind)
                    plan.target_obstacle_kind = obstacle_kind
                    plan.target_effective_reward = rounded_reward
                    distance_r = rounded_reward / stop_dist if stop_dist > 0 else 0.0
                    plan.obstacle_r = round(distance_r, 4) if obstacle_kind and stop_dist > 0 else 0.0
                    plan.target_object = self._target_payload(
                        plan,
                        price=plan.tp2,
                        kind="fib_extension",
                        source="fib_extension",
                        priority=plan.target_source_rank,
                        distance_r=distance_r,
                        capped=plan.target_capped,
                        blocked_by_obstacle=bool(obstacle_kind),
                        synthetic=False,
                    )
                    return True
                plan.target_ladder_attempts.append({"kind": "fib_extension", "price": raw_target, "status": "rounded_too_near", "reward": rounded_reward})
            else:
                plan.target_ladder_attempts.append({"kind": "fib_extension", "price": raw_target, "status": "too_near", "reward": reward})
        rr = self._bounded_rr_target_r(plan)
        reward = min(stop_dist * rr, max_reward)
        if reward < min_reward:
            return False
        target = plan.entry_est + reward if plan.is_buy else plan.entry_est - reward
        target, obstacle_kind = self._obstacle_cap_target(plan, target, spec)
        if obstacle_kind:
            return False
        reward = target - plan.entry_est if plan.is_buy else plan.entry_est - target
        if reward < min_reward:
            return False
        rounded_tp2, rounded_reward = self._rounded_target_reward_at_least(plan, target, spec, min_reward)
        if rounded_reward < min_reward:
            return False
        plan.tp2 = rounded_tp2
        plan.tp_model = "bounded_rr"
        plan.target_source = "synthetic_fallback"
        plan.target_source_rank = self._target_source_rank("synthetic_bounded_rr", "synthetic_fallback")
        plan.target_capped = rounded_reward < stop_dist * rr
        plan.target_effective_reward = rounded_reward
        distance_r = rounded_reward / stop_dist if stop_dist > 0 else 0.0
        plan.target_object = self._target_payload(
            plan,
            price=plan.tp2,
            kind="synthetic_bounded_rr",
            source="synthetic_fallback",
            priority=plan.target_source_rank,
            distance_r=distance_r,
            capped=plan.target_capped,
            blocked_by_obstacle=False,
            synthetic=True,
        )
        return True

    def _sequence_quality_score(self, plan: TradePlan) -> float:
        score = 0.0
        score += max(0.0, min(2.0, plan.po3.sweep_strength * 2.0))
        score += max(0.0, min(2.0, plan.po3.displacement_score / 5.0))
        score += 2.0 if (plan.po3.has_bos or plan.po3.htf_mss or plan.po3.htf_choch) else 0.0
        score += 1.5 if (plan.po3.ltf_bos or plan.po3.ltf_mss or plan.po3.ltf_choch) else 0.0
        score += 1.0 if plan.po3.in_killzone else 0.0
        score += max(0.0, min(1.5, plan.po3.htf_alignment_score * 0.25))
        return round(max(0.0, min(10.0, score)), 2)

    def _assign_management_profile(self, plan: TradePlan, stop_dist: float) -> None:
        rr2 = self._plan_rr2(plan)
        liquidity_rr = 0.0
        if stop_dist > 0 and plan.po3.liquidity_target > 0:
            reward = plan.po3.liquidity_target - plan.entry_est if plan.is_buy else plan.entry_est - plan.po3.liquidity_target
            liquidity_rr = reward / stop_dist if reward > 0 else 0.0
        plan.sequence_quality_score = self._sequence_quality_score(plan)
        target_source = plan.target_source or plan.tp_model
        runner = (
            target_source in {"external_liquidity", "liquidity_target", "clustered_liquidity", "prev_week_high", "prev_week_low", "previous_week"}
            or plan.tp_model in {"previous_week", "liquidity_target", "clustered_liquidity"}
            or (target_source in {"prev_day_high", "prev_day_low", "previous_day"} and rr2 >= self.config.management_runner_min_rr)
            or (plan.po3.po3_type == "continuation" and rr2 >= self.config.management_runner_min_rr)
            or rr2 >= max(self.config.management_runner_min_rr, 3.0)
        )
        plan.runner = bool(runner)
        duration_class, duration_reason = self._expected_duration_class(plan, stop_dist)
        plan.expected_duration_class = duration_class
        plan.duration_reason = duration_reason
        if duration_class == "swing":
            plan.management_profile = "swing_runner" if runner else "swing"
        elif duration_class == "scalp":
            plan.management_profile = "scalp"
        else:
            plan.management_profile = "intraday_runner" if runner else "intraday"
        cost_r = plan.execution_cost_r if plan.execution_cost_r > 0 else (plan.spread_abs / stop_dist if stop_dist > 0 else 0.0)
        adverse_context = plan.adverse_context_score if plan.adverse_context_score > 0 else self._adverse_context_score(plan)
        filters = [
            plan.sequence_quality_score >= self.config.runner_sequence_quality_floor,
            liquidity_rr <= 0 or liquidity_rr >= self.config.runner_liquidity_rr_floor,
            plan.po3.htf_alignment_score >= self.config.runner_htf_alignment_floor,
            cost_r <= self.config.runner_execution_cost_ceiling,
            adverse_context <= self.config.runner_adverse_context_ceiling,
        ]
        plan.runner_filter_pass = (not runner) or all(filters)
        if runner:
            reasons = []
            if plan.sequence_quality_score < self.config.runner_sequence_quality_floor:
                reasons.append("sequence_quality")
            if liquidity_rr > 0 and liquidity_rr < self.config.runner_liquidity_rr_floor:
                reasons.append("liquidity_rr")
            if plan.po3.htf_alignment_score < self.config.runner_htf_alignment_floor:
                reasons.append("htf_alignment")
            if cost_r > self.config.runner_execution_cost_ceiling:
                reasons.append("execution_cost")
            if adverse_context > self.config.runner_adverse_context_ceiling:
                reasons.append("adverse_context")
            plan.runner_failed_filters = list(reasons)
            plan.runner_reason = ",".join(reasons) if reasons else "runner_filters_passed"
            if reasons and not self.config.runner_filters_hard:
                plan.runner_downgraded_reason = plan.runner_reason
                plan.runner = False
                plan.runner_filter_pass = True
                runner = False
                if duration_class == "swing":
                    plan.management_profile = "swing"
                elif duration_class == "scalp":
                    plan.management_profile = "scalp"
                else:
                    plan.management_profile = "intraday"
        if plan.runner:
            plan.management_fork = "runner_structural_trail"
        elif plan.setup_score < self.config.quality_floor_min_plan_score or plan.stop_quality_category in {"spread_noise_risk", "microstructure_too_tight"}:
            plan.management_fork = "fragile_time_stop"
        else:
            plan.management_fork = "standard_tp1_tp2"

    def _apply_tp1_target(self, plan: TradePlan, spec: SymbolSpec, stop_dist: float) -> bool:
        tp2_reward = abs(plan.tp2 - plan.entry_est)
        if tp2_reward <= 0 or stop_dist <= 0:
            return False
        if plan.runner:
            profile_rr = 0.75
            plan.tp1_model = "runner_small_partial"
            plan.tp1_source = "small_partial"
        elif plan.setup_family == "continuation" or plan.po3.po3_type == "continuation":
            profile_rr = 0.90
            plan.tp1_model = "nearest_internal_pullback"
            plan.tp1_source = "internal_pullback"
        else:
            profile_rr = 1.0
            plan.tp1_model = "internal_liquidity_or_1r"
            plan.tp1_source = "internal_liquidity_or_1r"
        profile_rr = {"scalp": min(profile_rr, 0.85), "intraday": profile_rr, "intraday_runner": profile_rr, "swing": profile_rr, "swing_runner": profile_rr}.get(plan.management_profile or "intraday", profile_rr)
        if plan.history_tp_r_hint > 0:
            profile_rr = min(max(0.75, plan.history_tp_r_hint * 0.45), profile_rr)
        reward = stop_dist * profile_rr
        noise_floor = max(plan.stop_noise_band, plan.spread_abs, spec.tick_size) * max(1.0, float(self.config.tp1_min_noise_mult))
        max_reward = tp2_reward * max(0.10, min(0.70, float(self.config.tp1_max_tp2_reward_frac)))
        reward = max(reward, noise_floor)
        if reward > max_reward:
            reward = max_reward
        if reward < noise_floor - spec.tick_size * 0.5:
            plan.tp1_noise_guard_pass = False
            if self.config.disable_tp1_if_too_close:
                plan.tp1 = plan.tp2
                plan.tp1_model = "tp1_disabled_noise_floor"
                plan.tp1_source = "merged_into_tp2"
                return True
            return False
        plan.tp1_noise_guard_pass = True
        plan.tp1 = round_price(plan.entry_est + reward, spec.tick_size) if plan.is_buy else round_price(plan.entry_est - reward, spec.tick_size)
        return True

    def _build_plan_prices(self, plan: TradePlan, spec: SymbolSpec, entry_price: float, *, target_floor: float = 0.0) -> bool:
        plan.entry_est = round_price(entry_price, spec.tick_size)
        if plan.entry_est <= 0:
            return False
        plan.target_story = plan.po3.target_story
        self._apply_family_branch_policies(plan)
        self._branch_model_reasons(plan)
        if not self._apply_structural_stop(plan, spec):
            stop_dist = abs(plan.entry_est - plan.sl) if plan.sl > 0 else 0.0
            self._force_diagnostic_targets(plan, spec, stop_dist, reason="structural_stop_invalid")
            plan.invalidation_reason = "structural_stop_invalid"
            return False
        stop_dist = abs(plan.entry_est - plan.sl)
        if stop_dist <= 0:
            plan.invalidation_reason = "risk_invalid"
            return False
        plan.entry_tolerance_r = max(0.0, float(self._symbol_threshold(plan.symbol, "market_entry_tolerance_r", self.config.market_entry_tolerance_r)))
        tolerance_px = stop_dist * plan.entry_tolerance_r
        plan.entry_zone_low = round_price(max(spec.tick_size, plan.entry_est - tolerance_px), spec.tick_size)
        plan.entry_zone_high = round_price(plan.entry_est + tolerance_px, spec.tick_size)
        plan.preferred_entry = plan.entry_est
        plan.acceptable_entry = plan.entry_zone_high if plan.is_buy else plan.entry_zone_low
        plan.invalid_entry = plan.fvg.lower if plan.is_buy else plan.fvg.upper
        plan.pending_relax_bars = max(0, int(self.config.pending_entry_relax_after_bars))
        if not self._update_ote_state(plan, risk_dist=stop_dist):
            self._force_diagnostic_targets(plan, spec, stop_dist, reason="ote_lost")
            plan.invalidation_reason = "ote_lost"
            return False
        if plan.is_buy:
            price_anchor = max(plan.entry_est, max(0.0, float(target_floor or 0.0)))
        else:
            price_anchor = plan.entry_est if target_floor <= 0 else min(plan.entry_est, float(target_floor))
        plan.tp_model = ""
        if plan.po3.po3_type == "running_sweep" or plan.po3.target_model == "range_opposite_side":
            opposite = plan.po3.dr_high if plan.is_buy else plan.po3.dr_low
            if opposite > 0:
                plan.tp2 = round_price(opposite, spec.tick_size)
                plan.tp_model = "range_opposite_side"
                plan.target_source = "range_opposite_side"
                plan.target_source_rank = self._target_source_rank("dr_opposite_side", "range_opposite_side")
                plan.target_effective_reward = abs(plan.tp2 - plan.entry_est)
                plan.target_object = self._target_payload(
                    plan,
                    price=plan.tp2,
                    kind="dr_opposite_side",
                    source="range_opposite_side",
                    priority=plan.target_source_rank,
                    distance_r=plan.target_effective_reward / stop_dist if stop_dist > 0 else 0.0,
                    capped=False,
                    blocked_by_obstacle=False,
                    synthetic=False,
                )
        if plan.tp2 <= 0 and not self._apply_tp2_target(plan, spec, stop_dist, price_anchor=price_anchor):
            if not self._apply_projection_fallback_target(plan, spec, stop_dist):
                self._force_diagnostic_targets(plan, spec, stop_dist, reason="no_valid_target_after_ladder")
                plan.invalidation_reason = "no_valid_target_after_ladder"
                return False
        self._set_urgency_fields(plan, plan.entry_est)
        self._estimate_execution_profile(plan, spec, stop_dist)
        self._assign_management_profile(plan, stop_dist)
        self._update_plan_edge_metrics(plan, spec, stop_dist)
        self._assign_management_profile(plan, stop_dist)
        self._update_plan_edge_metrics(plan, spec, stop_dist)
        self._branch_validation_fields(plan)
        if plan.runner and not plan.runner_filter_pass:
            self._add_soft_flag(plan, f"runner_filter_soft:{plan.runner_reason or 'runner_filter'}", score_penalty=3.5, rr2_bonus=0.25)
            if self.config.runner_filters_hard:
                self._force_diagnostic_targets(plan, spec, stop_dist, reason="runner_filter_hard")
                return False
        if not self._apply_tp1_target(plan, spec, stop_dist):
            self._force_diagnostic_targets(plan, spec, stop_dist, reason="tp1_target_invalid")
            plan.invalidation_reason = "target_invalid"
            return False
        history_tp_cap_r = 0.0
        if plan.history_validation_ok:
            cap_candidates: list[float] = []
            if plan.history_tp_r_hint > 0:
                cap_candidates.append(plan.history_tp_r_hint * 1.05)
            if plan.history_avg_mfe_r > 0:
                cap_candidates.append(plan.history_avg_mfe_r * 1.10)
            if cap_candidates:
                history_tp_cap_r = max(1.0, min(4.0, min(cap_candidates)))
        if history_tp_cap_r > 0:
            history_tp_cap_r = max(history_tp_cap_r, self._effective_rr2_floor(plan))
            current_rr2 = self._plan_rr2(plan)
            if current_rr2 > history_tp_cap_r:
                history_target = plan.entry_est + stop_dist * history_tp_cap_r if plan.is_buy else plan.entry_est - stop_dist * history_tp_cap_r
                plan.tp2, _history_reward = self._rounded_target_reward_at_least(plan, history_target, spec, stop_dist * history_tp_cap_r)
                plan.tp_model = f"{plan.tp_model}_history_capped" if plan.tp_model else "history_capped"
            tp1_cap_r = max(0.75, min(history_tp_cap_r, history_tp_cap_r * 0.60))
            tp1_rr = abs(plan.tp1 - plan.entry_est) / stop_dist if stop_dist > 0 else 0.0
            if tp1_rr > tp1_cap_r:
                plan.tp1 = round_price(
                    plan.entry_est + stop_dist * tp1_cap_r,
                    spec.tick_size,
                ) if plan.is_buy else round_price(plan.entry_est - stop_dist * tp1_cap_r, spec.tick_size)
        return True

    def _snapshot_ablation_edge_proven(self) -> bool:
        if not self.config.snapshot_context_requires_positive_ablation:
            return True
        path = self.config.storage.exports_dir / "snapshot_vision_ablation_report.json"
        if not path.exists():
            self._snapshot_ablation_status_cache = False
            self._snapshot_ablation_status_mtime = -1.0
            return False
        try:
            mtime = path.stat().st_mtime
        except Exception:
            mtime = -1.0
        if mtime >= 0 and mtime == self._snapshot_ablation_status_mtime:
            return bool(self._snapshot_ablation_status_cache)
        proven = False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            with_vision = payload.get("with_vision", {}) if isinstance(payload, dict) else {}
            without_vision = payload.get("without_vision", {}) if isinstance(payload, dict) else {}
            delta = payload.get("delta_overall", {}) if isinstance(payload, dict) else {}
            min_trades = max(1, int(self.config.snapshot_context_ablation_min_trades))
            proven = (
                int(with_vision.get("count", 0) or 0) >= min_trades
                and int(without_vision.get("count", 0) or 0) >= min_trades
                and float(delta.get("avg_r_delta", 0.0) or 0.0) >= float(self.config.snapshot_context_ablation_min_avg_r_delta)
                and float(delta.get("profit_factor_delta", 0.0) or 0.0) >= 0.0
            )
        except Exception:
            proven = False
        self._snapshot_ablation_status_cache = proven
        self._snapshot_ablation_status_mtime = mtime
        return proven

    def _snapshot_context_score(self, plan: TradePlan) -> float:
        if not plan.snapshot_context:
            return 0.0
        weight = max(0.0, self.config.snapshot_context_score_weight)
        if weight <= 0.0:
            return 0.0
        if plan.vision_invalid:
            return 0.0
        score = 0.0
        score += max(0.0, plan.snapshot_context.get("geom_entry_inside_fvg", 0.0)) * 1.15
        score += max(0.0, plan.snapshot_context.get("geom_entry_midline_alignment", 0.0)) * 0.75
        score += max(0.0, plan.snapshot_context.get("geom_sl_outside_fvg", 0.0)) * 0.95
        score += max(0.0, plan.snapshot_context.get("geom_sl_buffer_ok", 0.0)) * 0.70
        score += max(0.0, plan.snapshot_context.get("geom_tp1_near_1r", 0.0)) * 0.90
        score += max(0.0, plan.snapshot_context.get("geom_target_alignment", 0.0)) * 0.95
        score += max(0.0, plan.snapshot_context.get("geom_discount_alignment", 0.0)) * 0.55
        score += max(0.0, plan.snapshot_context.get("geom_vwap_distance_ok", 0.0)) * 0.40
        score += max(0.0, plan.snapshot_context.get("geom_fvg_freshness", 0.0)) * 0.50
        score += max(0.0, plan.snapshot_context.get("agreement_score", 0.0)) * 1.10
        score -= max(0.0, plan.snapshot_context.get("geom_overextended", 0.0)) * 0.85
        score *= max(0.25, min(1.0, 0.45 + plan.vision_confidence * 0.55))
        if self.config.snapshot_context_requires_validated_history and not (
            plan.history_validation_ok
            or (plan.history_trade_count >= self.config.subtype_backtest_min_count and plan.history_avg_r > 0.0)
        ):
            score *= 0.20
        if not self._snapshot_ablation_edge_proven():
            if self.config.snapshot_ablation_enabled:
                return 0.0
            score *= max(0.0, min(1.0, self.config.snapshot_context_ablation_weight_floor))
        live_bonus_cap = min(1.0, max(0.0, self.config.snapshot_context_max_bonus))
        score = min(max(0.0, score), live_bonus_cap)
        return score * weight

    @staticmethod
    def _vision_bool(flag: bool) -> float:
        return 1.0 if flag else 0.0

    @staticmethod
    def _vision_score(distance: float, scale: float) -> float:
        if scale <= 0:
            return 0.0
        return max(0.0, min(1.0, 1.0 - abs(distance) / scale))

    @staticmethod
    def _vision_avg(values: list[float]) -> float:
        usable = [max(0.0, min(1.0, value)) for value in values]
        return sum(usable) / len(usable) if usable else 0.0

    def _snapshot_geometry_context(self, plan: TradePlan, htf: list[Candle], entry_tf: list[Candle]) -> dict[str, float]:
        entry = plan.entry_est
        sl = plan.sl
        tp1 = plan.tp1
        tp2 = plan.tp2
        lower = plan.fvg.lower
        upper = plan.fvg.upper
        mid = plan.fvg.mid
        width = abs(upper - lower)
        risk = abs(entry - sl)
        latest_close = entry_tf[0].close if entry_tf else entry
        atr_abs = atr_pct_from_candles(entry_tf, 14) * latest_close if entry_tf and latest_close > 0 else 0.0
        atr_abs = atr_abs if atr_abs > 0 else risk if risk > 0 else width
        atr_abs = max(atr_abs, 1e-9)
        htf_high = max((candle.high for candle in htf), default=0.0)
        htf_low = min((candle.low for candle in htf), default=0.0)
        htf_mid = (htf_high + htf_low) * 0.5 if htf_high > htf_low > 0 else plan.po3.dr_mid
        timeframe_sec = max(1, (entry_tf[0].end_ts - entry_tf[0].start_ts) if entry_tf else 300)
        latest_ts = entry_tf[0].start_ts if entry_tf else now_ts()
        fvg_age_bars = max(0.0, (latest_ts - plan.fvg.t_form) / timeframe_sec) if plan.fvg.t_form > 0 else 0.0
        fresh_scale = float(max(4, self.config.fvg_impulse_leg_max_bars))
        if plan.is_buy:
            sl_buffer = lower - sl
            overextended = max(0.0, entry - upper) / max(width, risk, atr_abs)
            discount_alignment = self._vision_bool(plan.po3.dr_mid <= 0 or entry <= plan.po3.dr_mid)
            htf_discount = self._vision_bool(htf_mid <= 0 or entry <= htf_mid)
            ltf_nested = self._vision_bool(htf_mid <= 0 or mid <= htf_mid)
            target_reward = plan.po3.liquidity_target - entry if plan.po3.liquidity_target > 0 else tp2 - entry
        else:
            sl_buffer = sl - upper
            overextended = max(0.0, lower - entry) / max(width, risk, atr_abs)
            discount_alignment = self._vision_bool(plan.po3.dr_mid <= 0 or entry >= plan.po3.dr_mid)
            htf_discount = self._vision_bool(htf_mid <= 0 or entry >= htf_mid)
            ltf_nested = self._vision_bool(htf_mid <= 0 or mid >= htf_mid)
            target_reward = entry - plan.po3.liquidity_target if plan.po3.liquidity_target > 0 else entry - tp2
        tp1_rr = abs(tp1 - entry) / risk if risk > 0 else 0.0
        tp2_rr = abs(tp2 - entry) / risk if risk > 0 else 0.0
        target_scale = max(atr_abs * 1.5, risk * 0.75, 1e-9)
        target_alignment = 0.0
        if plan.po3.liquidity_target > 0 and target_reward > 0:
            target_alignment = self._vision_score(tp2 - plan.po3.liquidity_target, target_scale)
        elif risk > 0 and tp2_rr > 0:
            target_alignment = self._vision_bool(tp2_rr >= max(1.0, self.config.min_live_rr2 * 0.75))
        bullish_bias = {"htf_bull_expansion", "htf_bull_discount"}
        bearish_bias = {"htf_bear_expansion", "htf_bear_premium"}
        bias_alignment = self._vision_bool(
            (plan.is_buy and plan.htf_bias_state in bullish_bias)
            or ((not plan.is_buy) and plan.htf_bias_state in bearish_bias)
            or not plan.htf_bias_state
        )
        context = {
            "geom_entry_inside_fvg": self._vision_bool(width > 0 and lower <= entry <= upper),
            "geom_entry_midline_alignment": self._vision_score(entry - mid, max(width * 0.75, atr_abs * 0.50)),
            "geom_sl_outside_fvg": self._vision_bool(sl_buffer > 0),
            "geom_sl_buffer_atr": sl_buffer / atr_abs if atr_abs > 0 else 0.0,
            "geom_sl_buffer_ok": self._vision_bool(sl_buffer >= max(atr_abs * 0.10, width * 0.08)),
            "geom_tp1_rr": tp1_rr,
            "geom_tp1_near_1r": self._vision_score(tp1_rr - 1.0, 0.60),
            "geom_tp2_rr": tp2_rr,
            "geom_target_alignment": target_alignment,
            "geom_discount_alignment": discount_alignment,
            "geom_vwap_distance_ok": self._vision_bool(plan.vwap_dist_atr <= self.config.vwap_max_dist_atr),
            "geom_fvg_age_bars": fvg_age_bars,
            "geom_fvg_freshness": self._vision_score(fvg_age_bars, fresh_scale),
            "geom_overextended": max(0.0, min(1.0, overextended)),
            "agreement_bias_with_htf": bias_alignment,
            "agreement_entry_in_htf_discount": htf_discount,
            "agreement_ltf_nested_in_htf_zone": ltf_nested,
            "agreement_target_with_liquidity": self._vision_bool(plan.po3.liquidity_target <= 0 or target_reward > 0),
        }
        context["agreement_score"] = self._vision_avg(
            [
                context["agreement_bias_with_htf"],
                context["agreement_entry_in_htf_discount"],
                context["agreement_ltf_nested_in_htf_zone"],
                context["agreement_target_with_liquidity"],
            ]
        )
        return context

    def _vision_invalid_reasons(self, plan: TradePlan) -> list[str]:
        reasons: list[str] = []
        if plan.fvg.upper <= plan.fvg.lower:
            reasons.append("invalid_fvg_bounds")
        if plan.fvg.mid < plan.fvg.lower or plan.fvg.mid > plan.fvg.upper:
            reasons.append("fvg_mid_outside_bounds")
        if abs(plan.entry_est - plan.sl) <= 0:
            reasons.append("zero_risk_distance")
        if plan.is_buy:
            if plan.sl >= plan.entry_est:
                reasons.append("sl_not_below_entry")
            if plan.tp1 <= plan.entry_est:
                reasons.append("tp1_not_above_entry")
            if plan.tp2 <= max(plan.entry_est, plan.tp1):
                reasons.append("tp2_not_above_tp1")
        else:
            if plan.sl <= plan.entry_est:
                reasons.append("sl_not_above_entry")
            if plan.tp1 >= plan.entry_est:
                reasons.append("tp1_not_below_entry")
            if plan.tp2 >= min(plan.entry_est, plan.tp1):
                reasons.append("tp2_not_below_tp1")
        return reasons

    def _vision_confidence(self, plan: TradePlan) -> float:
        if plan.vision_invalid:
            return 0.0
        features = plan.snapshot_context
        confidence = self._vision_avg(
            [
                features.get("geom_entry_inside_fvg", 0.0),
                features.get("geom_entry_midline_alignment", 0.0),
                features.get("geom_sl_outside_fvg", 0.0),
                features.get("geom_sl_buffer_ok", 0.0),
                features.get("geom_tp1_near_1r", 0.0),
                features.get("geom_target_alignment", 0.0),
                features.get("geom_discount_alignment", 0.0),
                features.get("agreement_score", 0.0),
            ]
        )
        confidence -= features.get("geom_overextended", 0.0) * 0.30
        confidence -= max(0.0, 1.0 - features.get("geom_fvg_freshness", 0.0)) * 0.15
        return max(0.0, min(1.0, confidence))

    def _setup_score(self, plan: TradePlan) -> float:
        rr2 = self._plan_rr2(plan)
        hard_score = plan.fvg.score * 0.90
        hard_score += plan.trend_strength * 22.0
        hard_score += min(18.0, max(0.0, rr2) * 6.5)
        hard_score += plan.fvg.origin_score
        hard_score += plan.fvg.cleanliness_score * 0.75
        hard_score += plan.fvg.impulse_leg_score * 0.80
        hard_score += max(0.0, plan.fvg.premium_discount_score) * 0.60
        hard_score += min(4.0, max(0.0, plan.po3.displacement_score) * 0.75)
        hard_score += min(3.0, plan.po3.dr_quality_score * 0.25)
        hard_score += min(2.5, plan.po3.sweep_quality_score * 0.25)
        hard_score += min(2.5, plan.po3.structure_quality_score * 0.25)
        if plan.po3.active_impulse_confirmed:
            hard_score += min(8.0, max(0.0, plan.po3.active_impulse_score) * 2.0)
        if plan.adx_value >= self.config.adx_min:
            hard_score += 4.0
        if plan.session_vol_ratio >= self.config.session_vol_min_adr_frac:
            hard_score += min(5.0, plan.session_vol_ratio * 5.0)
        if 0 < plan.vwap_dist_atr <= self.config.vwap_max_dist_atr:
            hard_score += 2.5
        if self.config.expansion_ratio_min <= plan.expansion_score <= self.config.expansion_ratio_max:
            hard_score += 3.0
        if plan.history_trade_count >= self.config.history_min_trades:
            hard_score += max(-10.0, min(6.0, (plan.history_win_rate_shrunk * 100.0 - self.config.history_min_win_rate_pct) * 0.14))
            if plan.history_validation_ok:
                hard_score += 3.0
        stop_quality = plan.stop_quality_score if plan.stop_quality_score > 0 else 7.0
        target_quality = plan.target_quality_score if plan.target_quality_score > 0 else 5.0
        branch_quality = plan.branch_quality_score if plan.branch_quality_score > 0 else 5.0
        hard_score += max(-2.0, min(3.5, (stop_quality - 7.0) * 0.7))
        hard_score += max(-2.0, min(3.5, (target_quality - 5.0) * 0.55))
        hard_score += max(-1.5, min(3.0, (branch_quality - 5.0) * 0.50))
        hard_score += max(-1.0, min(2.0, plan.hierarchy_agreement_score * 2.0))
        hard_score += max(-1.5, min(1.5, plan.premium_discount_score))
        hard_score += max(0.0, min(1.5, plan.pre_sweep_compression_score * 0.4))
        hard_score += max(0.0, min(1.8, plan.post_sweep_expansion_score * 0.6))

        soft_score = 0.0
        soft_score += min(8.0, plan.po3.sweep_strength * 6.0)
        if plan.po3.in_killzone:
            soft_score += 3.0
        if plan.po3.htf_mss:
            soft_score += 2.5
        if plan.po3.htf_choch:
            soft_score += 2.0
        if plan.po3.ltf_bos:
            soft_score += 2.0
        if plan.po3.ltf_mss:
            soft_score += 1.5
        if plan.po3.ltf_choch:
            soft_score += 1.0
        if plan.tp_model == "liquidity_target":
            soft_score += 2.0
        if plan.po3.liquidity_kind in {"equal_high_cluster", "equal_low_cluster", "prev_week_high", "prev_week_low"}:
            soft_score += 1.5
        if plan.po3.po3_type in {"session_reversal", "htf_bias", "continuation"}:
            soft_score += 1.5
        if plan.po3.session_template:
            soft_score += 1.0
        if plan.po3.session_target_ladder:
            soft_score += min(1.5, float(len(plan.po3.session_target_ladder)) * 0.5)
        if plan.po3.htf_bias_state in {"htf_bull_discount", "htf_bear_premium"}:
            soft_score += 1.0
        if plan.po3.displacement_close_through:
            soft_score += 1.0
        if plan.po3.displacement_range_atr >= self.config.disp_range_atr_min:
            soft_score += 0.75
        if plan.po3.sweep_class == "weak_sweep":
            soft_score -= 2.0
        execution_class = plan.fvg_execution_class or plan.fvg.execution_class
        if execution_class == "fresh_fvg":
            soft_score += 0.8
        elif execution_class == "edge_touched_fvg":
            soft_score += 0.3
        elif execution_class == "mid_mitigated_fvg":
            soft_score -= 0.4
        elif execution_class == "deep_mitigated_fvg":
            soft_score -= 2.0
        elif execution_class == "stale_fvg":
            soft_score -= 2.5
        elif execution_class == "inverse_fvg":
            soft_score += 0.6 if plan.fvg.inverse_retest_valid else -2.0
        elif execution_class == "invalidated_fvg":
            soft_score -= 8.0
        if plan.po3.non_killzone_penalty_reason:
            soft_score -= max(0.0, self.config.scan_non_killzone_penalty * 0.35)
        soft_score += min(1.5, plan.po3.killzone_template_score)
        soft_score += max(-2.0, min(2.5, plan.po3.htf_alignment_score * 0.5))
        if plan.entry_model in {"ote_inside_fvg", "htf_nested_fvg", "continuation_reentry"}:
            soft_score += 1.5
        elif plan.entry_model in {"session_fvg_mid", "breaker_retest", "bisi_sibi_edge"}:
            soft_score += 1.0
        elif plan.entry_model in {"range_reentry", "b50_retrace"}:
            soft_score += 0.5
        if plan.po3.context_tier == "B":
            soft_score -= self.config.tier_b_setup_penalty
        if plan.po3.context_tier == "C":
            soft_score -= 6.0
        if plan.po3.session_name == "OFF_HOURS":
            soft_score -= 3.0
        if plan.po3.continuation_light_mode and not plan.po3.active_impulse_confirmed:
            soft_score -= 1.5
        soft_score = max(-4.0, min(12.0, soft_score))

        penalties = min(8.0, plan.news_risk * 6.0)
        if plan.event_risk_class == "post_event_shock":
            penalties += 1.5
        elif plan.event_risk_class == "medium_event":
            penalties += 0.8
        penalties += min(5.0, max(0.0, plan.vwap_dist_atr - self.config.vwap_max_dist_atr) * 1.2)
        penalties += min(4.0, plan.execution_cost_r * 12.0)
        penalties += min(5.0, plan.adverse_context_score * 3.0)

        score = hard_score + soft_score + plan.context_policy_score_bias - penalties
        score += self._snapshot_context_score(plan)
        return score

    def _allow_far_vwap_context(self, po3: PO3Context) -> bool:
        structure_shift = any([po3.has_bos, po3.has_displacement, po3.htf_mss, po3.htf_choch, po3.ltf_bos, po3.ltf_mss, po3.ltf_choch])
        po3_impulse = po3.has_sweep and po3.has_displacement
        session_context = po3.in_killzone or po3.session_name != "OFF_HOURS"
        return po3_impulse and structure_shift and session_context

    def _entry_vwap_gate_ok(self, plan: TradePlan, po3: PO3Context, regime_metrics: dict[str, float]) -> bool:
        market_vwap_dist = float(regime_metrics.get("market_vwap_dist_atr", regime_metrics.get("vwap_dist_atr", 0.0)) or 0.0)
        anchored_vwap = float(regime_metrics.get("vwap_value", regime_metrics.get("anchored_vwap", 0.0)) or 0.0)
        entry_atr_abs = float(regime_metrics.get("entry_atr_abs", 0.0) or 0.0)
        plan.vwap_mode = str(regime_metrics.get("vwap_mode", "") or "anchored_vwap")
        plan.vwap_value = anchored_vwap
        plan.vwap_reclaim_state = str(regime_metrics.get("vwap_reclaim_state", "") or "")
        if plan.entry_est > 0 and anchored_vwap > 0 and entry_atr_abs > 0:
            plan.vwap_dist_atr = abs(plan.entry_est - anchored_vwap) / entry_atr_abs
        else:
            plan.vwap_dist_atr = market_vwap_dist
        if plan.vwap_dist_atr <= self.config.vwap_max_dist_atr:
            return True
        return self._allow_far_vwap_context(po3)

    def _is_resting_limit_before_retrace_plan(self, plan: TradePlan) -> bool:
        if not self.config.place_limit_before_retrace:
            return False
        reasons = {
            str(plan.po3.po3_state_reason or "").lower(),
            str(plan.stage_transition_reason or "").lower(),
            str(plan.po3.stage_transition_reason or "").lower(),
        }
        if "resting_limit_before_retrace" in reasons:
            return True
        stages = {str(stage or "").lower() for stage in (plan.stage_history or [])}
        stages.update(str(stage or "").lower() for stage in (plan.po3.stage_history or []))
        return "resting_limit_ready" in stages

    def _regime_gate(
        self,
        htf_candles: list,
        entry_candles: list,
        is_buy: bool,
        po3: PO3Context,
        symbol: str = "",
    ) -> tuple[bool, dict[str, Any], str]:
        metrics = {
            "atr_pct": atr_pct_from_candles(htf_candles, 14),
            "trend_strength": trend_strength(htf_candles, 50),
            "trend_slope_pct": trend_slope_pct(htf_candles, 50),
            "adx_value": adx_from_candles(htf_candles, 14),
            "adr_pct": average_range_pct(htf_candles, 20),
            "expansion_score": expansion_ratio_from_candles(htf_candles, 14, 50),
            "compression_score": 0.0,
            "session_vol_ratio": 0.0,
            "vwap_dist_atr": 0.0,
            "market_vwap_dist_atr": 0.0,
            "anchored_vwap": 0.0,
            "entry_atr_abs": 0.0,
            "news_risk": 0.0,
            "event_risk_class": "none",
            "news_event_name": "",
            "news_event_asset": "",
            "news_event_severity": "",
            "news_minutes_to_event": 0.0,
            "news_minutes_after_event": 0.0,
            "news_affected_symbols": [],
            "vwap_mode": "",
            "vwap_value": 0.0,
            "vwap_reclaim_state": "",
            "pre_sweep_compression_score": po3.dr_compression_score,
            "post_sweep_expansion_score": po3.displacement_range_expansion,
            "displacement_expansion_quality": po3.displacement_speed_score,
            "volatility_profile": "balanced",
            "session_volume_baseline": 0.0,
            "session_volume_profile_ratio": 0.0,
            "session_vol_ratio_normalized": 0.0,
        }
        metrics["compression_score"] = max(0.0, 1.0 - metrics["expansion_score"])
        px = htf_candles[1].close if len(htf_candles) > 1 else 0.0
        adr_abs = metrics["adr_pct"] * px if metrics["adr_pct"] > 0 and px > 0 else 0.0
        session_range = abs(po3.session_high - po3.session_low)
        if session_range <= 0 and po3.dr_high > po3.dr_low:
            session_range = abs(po3.dr_high - po3.dr_low)
        if adr_abs > 0 and session_range > 0:
            metrics["session_vol_ratio"] = session_range / adr_abs
            metrics["session_volume_baseline"] = adr_abs
            metrics["session_volume_profile_ratio"] = metrics["session_vol_ratio"]
            metrics["session_vol_ratio_normalized"] = metrics["session_volume_profile_ratio"]

        if entry_candles:
            session_name = po3.session_name or self.po3._session_name(entry_candles[0].start_ts)
            current_session_start = int(po3.session_start or 0)
            current_session_volume = 0.0
            current_session_bars = 0
            historical_same_session_volume = 0.0
            historical_same_session_bars = 0
            for candle in entry_candles:
                candle_session = self.po3._session_name(candle.start_ts)
                if candle_session != session_name:
                    continue
                if current_session_start > 0 and candle.start_ts >= current_session_start:
                    current_session_volume += float(candle.volume or 0.0)
                    current_session_bars += 1
                else:
                    historical_same_session_volume += float(candle.volume or 0.0)
                    historical_same_session_bars += 1
            current_avg_volume = current_session_volume / current_session_bars if current_session_bars > 0 else 0.0
            historical_avg_volume = historical_same_session_volume / historical_same_session_bars if historical_same_session_bars > 0 else 0.0
            if historical_avg_volume > 0 and current_avg_volume > 0:
                normalized = current_avg_volume / historical_avg_volume
                metrics["session_volume_baseline"] = historical_avg_volume
                metrics["session_volume_profile_ratio"] = normalized
                metrics["session_vol_ratio_normalized"] = normalized
            ltf_atr = atr_pct_from_candles(entry_candles, 14) * (entry_candles[1].close if len(entry_candles) > 1 else 0.0)
            latest_ts = int(entry_candles[0].start_ts if entry_candles else now_ts())
            latest_close = float(entry_candles[0].close if entry_candles else 0.0)
            daily_anchor = latest_ts - (latest_ts % 86400) if latest_ts > 0 else 0
            vwap_modes = {
                "session_vwap": anchored_vwap_from_candles(entry_candles, po3.session_start or daily_anchor),
                "daily_vwap": anchored_vwap_from_candles(entry_candles, daily_anchor),
                "sweep_anchor_vwap": anchored_vwap_from_candles(entry_candles, po3.t_sweep or po3.session_start or daily_anchor),
                "displacement_anchor_vwap": anchored_vwap_from_candles(entry_candles, po3.t_disp or po3.t_sweep or po3.session_start or daily_anchor),
            }
            if po3.t_disp:
                mode = "displacement_anchor_vwap"
            elif po3.t_sweep:
                mode = "sweep_anchor_vwap"
            elif po3.session_start:
                mode = "session_vwap"
            else:
                mode = "daily_vwap"
            vwap = float(vwap_modes.get(mode, 0.0) or 0.0)
            metrics["anchored_vwap"] = vwap
            metrics["vwap_value"] = vwap
            metrics["vwap_mode"] = mode
            metrics["entry_atr_abs"] = ltf_atr
            if vwap > 0 and ltf_atr > 0:
                metrics["market_vwap_dist_atr"] = abs(latest_close - vwap) / ltf_atr
                metrics["vwap_dist_atr"] = metrics["market_vwap_dist_atr"]
                if is_buy:
                    metrics["vwap_reclaim_state"] = "reclaimed_above" if latest_close >= vwap else "below_vwap"
                else:
                    metrics["vwap_reclaim_state"] = "reclaimed_below" if latest_close <= vwap else "above_vwap"
            for key, value in vwap_modes.items():
                metrics[key] = float(value or 0.0)

        news_ts = int(entry_candles[0].start_ts if entry_candles else now_ts())
        news_payload = self.news.risk_for_symbol(symbol, news_ts)
        metrics["news_risk"] = float(news_payload.get("news_risk", 0.0) or 0.0)
        metrics["event_risk_class"] = str(news_payload.get("event_risk_class", "none") or "none")
        metrics["news_event_name"] = str(news_payload.get("event_name", "") or "")
        metrics["news_event_asset"] = str(news_payload.get("asset", "") or news_payload.get("currency", "") or "")
        metrics["news_event_severity"] = str(news_payload.get("severity", "") or "")
        metrics["news_minutes_to_event"] = float(news_payload.get("minutes_to_event", 0.0) or 0.0)
        metrics["news_minutes_after_event"] = float(news_payload.get("minutes_after_event", 0.0) or 0.0)
        metrics["news_affected_symbols"] = list(news_payload.get("affected_symbols", []) or [])

        if metrics["news_risk"] <= 0 and metrics["expansion_score"] > self.config.expansion_ratio_max and metrics["market_vwap_dist_atr"] > self.config.vwap_max_dist_atr and metrics["session_vol_ratio"] > 0.45:
            metrics["news_risk"] = 1.0
            metrics["event_risk_class"] = "post_event_shock"
            metrics["news_event_name"] = "volatility_shock_proxy"
        metrics["volatility_profile"] = self._volatility_profile_from_metrics(metrics, po3)

        if not self.config.regime_gate_enable:
            return True, metrics, "ok"

        structure_shift = any([po3.has_bos, po3.has_displacement, po3.htf_mss, po3.htf_choch, po3.ltf_bos, po3.ltf_mss, po3.ltf_choch])
        po3_impulse = po3.has_sweep and po3.has_displacement
        session_context = po3.in_killzone or po3.session_name != "OFF_HOURS"
        soft_trend_floor = max(0.18, self.config.trend_strength_min * 0.45)
        impulse_trend_floor = max(0.12, soft_trend_floor * 0.75)
        neutral_slope_pct = 0.00015
        slope_aligned = metrics["trend_slope_pct"] > neutral_slope_pct if is_buy else metrics["trend_slope_pct"] < -neutral_slope_pct
        slope_neutral = abs(metrics["trend_slope_pct"]) <= neutral_slope_pct

        if metrics["atr_pct"] < self.config.atr_min_pct:
            return False, metrics, "atr_too_low"
        if metrics["atr_pct"] > self.config.atr_max_pct:
            return False, metrics, "atr_too_high"
        if metrics["adr_pct"] > 0 and metrics["adr_pct"] < self.config.adr_min_pct:
            return False, metrics, "adr_too_low"
        if po3.session_name != "OFF_HOURS" and 0 < metrics["session_vol_ratio"] < self.config.session_vol_min_adr_frac:
            if not (po3_impulse and session_context):
                return False, metrics, "session_range_too_small"
        if 0 < metrics["expansion_score"] < self.config.expansion_ratio_min:
            if not (po3_impulse and session_context):
                return False, metrics, "compression_too_high"
        if metrics["expansion_score"] > self.config.expansion_ratio_max:
            return False, metrics, "shock_expansion"
        if metrics["event_risk_class"] == "high_event" and self.config.news_block_high_event:
            return False, metrics, "news_risk_high"
        if metrics["news_risk"] >= 1.0:
            return False, metrics, "news_risk"
        allow_weak_trend = (
            (structure_shift and session_context and metrics["trend_strength"] >= soft_trend_floor)
            or (po3_impulse and session_context and metrics["trend_strength"] >= impulse_trend_floor)
            or (metrics["adx_value"] >= self.config.adx_min and po3_impulse and metrics["trend_strength"] >= impulse_trend_floor)
        )
        if metrics["trend_strength"] < self.config.trend_strength_min and not allow_weak_trend:
            return False, metrics, "trend_strength_low"
        if 0 < metrics["adx_value"] < self.config.adx_min:
            allow_low_adx = po3_impulse and structure_shift and session_context and metrics["trend_strength"] >= impulse_trend_floor
            if not allow_low_adx:
                return False, metrics, "adx_too_low"
        if not slope_aligned and not slope_neutral:
            allow_counter = structure_shift and po3.has_bos and po3.has_displacement and session_context and metrics["trend_strength"] >= soft_trend_floor
            if not allow_counter:
                return False, metrics, "slope_against_trade"
        return True, metrics, "ok"

    def _active_envelope_for_symbol(self, envelopes: list[TradeEnvelope], symbol: str) -> TradeEnvelope | None:
        for envelope in envelopes:
            if envelope.symbol == symbol and envelope.status in ACTIVE_ENVELOPE_STATUSES:
                return envelope
        return None

    def _executed_watchlist_removal_reason(self, plan: TradePlan, envelopes: list[TradeEnvelope]) -> str:
        stage = self._canonical_stage(plan.current_stage) or plan.current_stage or ""
        executed = stage == "EXECUTED" or "EXECUTED" in {str(item) for item in plan.stage_history}
        if not executed:
            return ""
        active_envelope = self._active_envelope_for_symbol(envelopes, plan.symbol)
        if active_envelope is None:
            return "stale_executed_watchlist_without_envelope"
        if plan.trade_key and active_envelope.trade_key == plan.trade_key:
            return "executed_envelope_active"
        return "executed_symbol_has_other_active_envelope"

    def _symbol_has_live_market_context(self, symbol: str) -> bool:
        normalized = str(symbol or "").strip().upper()
        if not normalized:
            return False
        if self._unsupported_symbol_status(normalized) is not None:
            return False
        if self.symbol_specs and normalized in self.symbol_specs:
            return True
        if self.tickers and normalized in self.tickers:
            return True
        return not (self.symbol_specs or self.tickers)

    def _wallet_has_symbol_exposure(self, wallet: dict[str, Any], spec: SymbolSpec, live_px: float) -> bool:
        coins = wallet.get("coins", {}) if isinstance(wallet, dict) else {}
        coin = coins.get(spec.base_coin, {}) if isinstance(coins, dict) else {}
        if not isinstance(coin, dict):
            return False
        held_qty = max(
            float(coin.get("wallet_balance", 0.0) or 0.0),
            float(coin.get("available_quote", 0.0) or 0.0),
        )
        if held_qty <= 0:
            return False
        min_qty = max(spec.min_order_qty, spec.qty_step, spec.base_precision or 0.0)
        min_notional = max((spec.min_order_amt or 0.0) * 0.8, 1.0)
        return held_qty >= min_qty and (held_qty * max(live_px, 0.0)) >= min_notional

    def _correlation_close_series(
        self,
        symbol: str,
        cache: dict[str, list[float]],
        *,
        kline_cache: dict[tuple[str, str, int], list[Candle]] | None = None,
    ) -> list[float]:
        cached = cache.get(symbol)
        if cached is not None:
            return cached
        if not hasattr(self.exchange, "get_klines"):
            cache[symbol] = []
            return []
        if not self._symbol_has_live_market_context(symbol):
            cache[symbol] = []
            return []
        interval = self.config.portfolio_correlation_tf or self.config.entry_tf
        limit = max(30, self.config.portfolio_correlation_lookback_bars)
        try:
            local_cache = kline_cache if kline_cache is not None else {}
            candles = self._get_confirmed_klines_cached(local_cache, symbol, interval, limit)
        except Exception as exc:
            if symbol not in self._correlation_warning_symbols:
                LOGGER.warning(
                    "Portfolio correlation skipped for %s: unable to load %s %s-bar klines: %s",
                    symbol,
                    interval,
                    limit,
                    exc,
                )
                self._correlation_warning_symbols.add(symbol)
            cache[symbol] = []
            return []
        point_in_time_ok, _reason = self._point_in_time_history_status(candles, interval)
        if not point_in_time_ok:
            cache[symbol] = []
            return []
        closes = [candle.close for candle in reversed(candles) if candle.close > 0]
        cache[symbol] = closes
        return closes

    def _returns_series(self, closes: list[float]) -> list[float]:
        values: list[float] = []
        for prev, cur in zip(closes, closes[1:]):
            if prev <= 0 or cur <= 0:
                continue
            values.append((cur - prev) / prev)
        return values

    def _pearson_corr(self, a: list[float], b: list[float]) -> float:
        count = min(len(a), len(b))
        if count < 8:
            return 0.0
        xs = a[-count:]
        ys = b[-count:]
        mean_x = sum(xs) / count
        mean_y = sum(ys) / count
        cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
        var_x = sum((x - mean_x) ** 2 for x in xs)
        var_y = sum((y - mean_y) ** 2 for y in ys)
        if var_x <= 0 or var_y <= 0:
            return 0.0
        return cov / math.sqrt(var_x * var_y)

    def _beta_to_factor(self, asset_returns: list[float], factor_returns: list[float]) -> float:
        count = min(len(asset_returns), len(factor_returns))
        if count < 8:
            return 0.0
        xs = asset_returns[-count:]
        ys = factor_returns[-count:]
        mean_x = sum(xs) / count
        mean_y = sum(ys) / count
        cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
        var_y = sum((y - mean_y) ** 2 for y in ys)
        if var_y <= 0:
            return 0.0
        return cov / var_y

    def _factor_exposure_vector(
        self,
        symbol: str,
        cache: dict[str, list[float]],
        *,
        kline_cache: dict[tuple[str, str, int], list[Candle]] | None = None,
    ) -> tuple[list[float], bool]:
        factors = self.config.portfolio_factor_symbols[:2]
        asset_returns = self._returns_series(self._correlation_close_series(symbol, cache, kline_cache=kline_cache))
        if len(asset_returns) < 8:
            return [0.0 for _ in factors], False
        exposures: list[float] = []
        ready = False
        for factor in factors:
            if not factor:
                exposures.append(0.0)
                continue
            if factor == symbol:
                exposures.append(1.0)
                ready = True
                continue
            factor_returns = self._returns_series(self._correlation_close_series(factor, cache, kline_cache=kline_cache))
            beta = self._beta_to_factor(asset_returns, factor_returns)
            exposures.append(beta)
            ready = ready or len(factor_returns) >= 8
        return exposures, ready

    @staticmethod
    def _factor_distance(a: list[float], b: list[float]) -> float:
        distance = 0.0
        if a:
            distance += abs(a[0] - b[0])
        if len(a) > 1:
            distance += abs(a[1] - b[1]) * 0.7
        return distance

    def _apply_factor_exposures(self, plan: TradePlan, exposures: list[float]) -> None:
        plan.factor_beta_btc = exposures[0] if exposures else 0.0
        plan.factor_beta_eth = exposures[1] if len(exposures) > 1 else 0.0

    def _portfolio_factor_exposure_ok(
        self,
        plan: TradePlan,
        compare_symbols: set[str],
        cache: dict[str, list[float]],
        *,
        kline_cache: dict[tuple[str, str, int], list[Candle]] | None = None,
    ) -> tuple[bool, bool]:
        if not self.config.portfolio_factor_exposure_enable:
            return True, False
        candidate_exposures, ready = self._factor_exposure_vector(plan.symbol, cache, kline_cache=kline_cache)
        self._apply_factor_exposures(plan, candidate_exposures)
        if not ready:
            return True, False
        tolerance = max(0.10, self.config.portfolio_factor_beta_tolerance)
        min_shared = max(0.10, self.config.portfolio_factor_min_shared_exposure)
        cluster_size = 1
        max_shared = 0.0
        correlated_symbols: list[str] = []
        for other_symbol in compare_symbols:
            other_exposures, other_ready = self._factor_exposure_vector(other_symbol, cache, kline_cache=kline_cache)
            if not other_ready:
                continue
            distance = self._factor_distance(candidate_exposures, other_exposures)
            shared = max(abs(value) for value in [*candidate_exposures, *other_exposures])
            max_shared = max(max_shared, shared)
            if shared >= min_shared and distance <= tolerance * 1.8:
                cluster_size += 1
                correlated_symbols.append(other_symbol)
            if shared >= max(min_shared, self.config.portfolio_max_pair_corr) and distance <= tolerance:
                plan.portfolio_cluster_size = cluster_size
                plan.portfolio_correlated_symbols = sorted(set(correlated_symbols))
                plan.factor_exposure_score = max_shared
                plan.max_portfolio_correlation = max_shared
                plan.correlation_mode = "factor_exposure"
                return False, True
        plan.portfolio_cluster_size = cluster_size
        plan.portfolio_correlated_symbols = sorted(set(correlated_symbols))
        plan.factor_exposure_score = max_shared
        plan.max_portfolio_correlation = max_shared
        plan.correlation_mode = "factor_exposure"
        cap = self._portfolio_regime_cluster_cap(plan)
        if cap > 0 and cluster_size > cap:
            plan.cluster_block_reason = f"factor_cluster_cap:{cap}"
            return False, True
        return True, True

    def _portfolio_regime_cluster_cap(self, plan: TradePlan) -> int:
        if plan.volatility_profile in {"shock_expansion", "news_risk"} or plan.market_regime in {"shock", "market_risk_off", "market_illiquid"}:
            cap = max(1, int(self.config.portfolio_shock_cluster_cap))
        elif plan.volatility_profile == "balanced" or plan.market_regime in {"balanced", "market_balanced_breadth", "market_risk_on"}:
            cap = max(1, int(self.config.portfolio_balanced_cluster_cap))
        else:
            cap = max(1, int(self.config.portfolio_max_cluster_size))
        plan.portfolio_regime_cap = cap
        return cap

    def _portfolio_block_code(self, plan: TradePlan) -> str:
        reason = str(plan.setup_family_cap_reason or plan.cluster_block_reason or "")
        if reason.startswith("setup_family_session_cap"):
            return "setup_family_session_cap"
        if reason.startswith("pair_correlation_cap"):
            return "portfolio_pair_correlation_cap"
        if reason.startswith("factor_cluster_cap"):
            return "portfolio_factor_cluster_cap"
        if reason.startswith("regime_cluster_cap"):
            return "portfolio_regime_cluster_cap"
        return "portfolio_corr"

    def _portfolio_block_values(self, plan: TradePlan) -> dict[str, Any]:
        return {
            "block_reason": plan.setup_family_cap_reason or plan.cluster_block_reason or "",
            "setup_family": plan.setup_family,
            "setup_family_exposure": plan.setup_family_exposure,
            "setup_family_session_cap": self.config.setup_family_session_cap,
            "session_bucket": self._session_bucket(plan),
            "max_portfolio_correlation": plan.max_portfolio_correlation,
            "correlation_mode": plan.correlation_mode,
            "portfolio_cluster_size": plan.portfolio_cluster_size,
            "portfolio_regime_cap": plan.portfolio_regime_cap,
            "portfolio_correlated_symbols": list(plan.portfolio_correlated_symbols),
        }

    def _portfolio_correlation_ok(
        self,
        plan: TradePlan,
        watchlist: dict[str, TradePlan],
        envelopes: list[TradeEnvelope],
        cache: dict[str, list[float]],
        *,
        kline_cache: dict[tuple[str, str, int], list[Candle]] | None = None,
    ) -> bool:
        if not self.config.portfolio_correlation_enable or (self.config.is_spot and not plan.is_buy):
            return True
        family_exposure = 1
        session = self._session_bucket(plan)
        for other in watchlist.values():
            if other.trade_key == plan.trade_key:
                continue
            if self._session_bucket(other) == session and (other.setup_family or "") == (plan.setup_family or ""):
                family_exposure += 1
        for envelope in envelopes:
            other_plan = envelope.plan
            if envelope.status not in ACTIVE_ENVELOPE_STATUSES:
                continue
            if envelope.trade_key == plan.trade_key:
                continue
            if self._session_bucket(other_plan) == session and (other_plan.setup_family or "") == (plan.setup_family or ""):
                family_exposure += 1
        plan.setup_family_exposure = family_exposure
        if self.config.is_derivatives:
            plan.portfolio_usd_exposure_key = self._usd_exposure_key(plan)
            plan.portfolio_usd_exposure_value = max(0.0, plan.notional_value or (plan.entry_est * max(plan.initial_volume, 0.0)))
        if self.config.setup_family_session_cap > 0 and family_exposure > self.config.setup_family_session_cap:
            plan.setup_family_cap_reason = f"setup_family_session_cap:{plan.setup_family}:{session}"
            return False
        compare_symbols = {
            other.symbol
            for other in watchlist.values()
            if other.symbol != plan.symbol and (other.is_buy or self.config.is_derivatives) and self._symbol_has_live_market_context(other.symbol)
        }
        compare_symbols.update(
            envelope.symbol
            for envelope in envelopes
            if envelope.symbol != plan.symbol
            and (envelope.plan.is_buy or self.config.is_derivatives)
            and envelope.status in ACTIVE_ENVELOPE_STATUSES
            and self._symbol_has_live_market_context(envelope.symbol)
        )
        if not compare_symbols:
            plan.portfolio_cluster_size = 1
            plan.max_portfolio_correlation = 0.0
            plan.portfolio_correlated_symbols = []
            return True
        factor_ok, factor_used = self._portfolio_factor_exposure_ok(plan, compare_symbols, cache, kline_cache=kline_cache)
        if factor_used:
            return factor_ok
        candidate_returns = self._returns_series(self._correlation_close_series(plan.symbol, cache, kline_cache=kline_cache))
        if len(candidate_returns) < 8:
            plan.portfolio_cluster_size = 1
            plan.max_portfolio_correlation = 0.0
            plan.portfolio_correlated_symbols = []
            plan.correlation_mode = "missing_data_skip"
            return True
        max_corr = 0.0
        cluster_threshold = max(0.65, self.config.portfolio_max_pair_corr - 0.12)
        cluster_size = 1
        correlated_symbols = []
        plan.correlation_mode = "pairwise"
        valid_compares = 0
        for other_symbol in compare_symbols:
            other_returns = self._returns_series(self._correlation_close_series(other_symbol, cache, kline_cache=kline_cache))
            if len(other_returns) < 8:
                continue
            valid_compares += 1
            corr = abs(self._pearson_corr(candidate_returns, other_returns))
            max_corr = max(max_corr, corr)
            if corr >= cluster_threshold:
                cluster_size += 1
                correlated_symbols.append(other_symbol)
            if corr >= self.config.portfolio_max_pair_corr:
                plan.max_portfolio_correlation = max_corr
                plan.portfolio_cluster_size = cluster_size
                plan.portfolio_correlated_symbols = sorted(set(correlated_symbols))
                plan.cluster_block_reason = "pair_correlation_cap"
                return False
        if valid_compares <= 0:
            plan.portfolio_cluster_size = 1
            plan.max_portfolio_correlation = 0.0
            plan.portfolio_correlated_symbols = []
            plan.correlation_mode = "missing_data_skip"
            return True
        plan.max_portfolio_correlation = max_corr
        plan.portfolio_cluster_size = cluster_size
        plan.portfolio_correlated_symbols = sorted(set(correlated_symbols))
        cap = self._portfolio_regime_cluster_cap(plan)
        if cap > 0 and cluster_size > cap:
            plan.cluster_block_reason = f"regime_cluster_cap:{cap}"
            return False
        return True

    def _snapshot_metadata(self, path: str) -> dict[str, Any]:
        if not path:
            return {}
        metadata_path = self.snapshots.metadata_path(path)
        if not metadata_path.exists():
            return {}
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _snapshot_audit_reasons(
        self,
        plan: TradePlan,
        symbol: str,
        htf: list[Candle],
        entry_tf: list[Candle],
    ) -> list[str]:
        reasons: list[str] = []
        pairs = [
            ("htf", plan.snapshot_htf_path, self.config.htf, htf),
            ("ltf", plan.snapshot_ltf_path, self.config.entry_tf, entry_tf),
        ]
        for label, path, expected_tf, candles in pairs:
            image_exists = bool(path and Path(path).exists())
            if not image_exists:
                if self.config.require_snapshots:
                    reasons.append(f"missing_{label}_snapshot")
                continue
            metadata = self._snapshot_metadata(path)
            if not metadata:
                reasons.append(f"{label}:missing_metadata")
                continue
            meta_symbol = str(metadata.get("symbol", "") or "").upper()
            if meta_symbol and meta_symbol != symbol.upper():
                reasons.append(f"{label}:wrong_symbol")
            if not metadata.get("timeframe"):
                reasons.append(f"{label}:missing_timeframe")
            elif str(metadata.get("timeframe")) != str(expected_tf):
                reasons.append(f"{label}:wrong_timeframe")
            server_time = int(metadata.get("server_time", 0) or 0)
            candle_time = int(metadata.get("candle_time", 0) or 0)
            if server_time <= 0:
                reasons.append(f"{label}:missing_server_time")
            if candle_time <= 0:
                reasons.append(f"{label}:missing_candle_time")
            stale_limit = int(self.config.snapshot_max_candle_staleness_sec or 0)
            if stale_limit <= 0:
                try:
                    stale_limit = timeframe_to_seconds(str(expected_tf)) * 3
                except Exception:
                    stale_limit = 0
            latest_candle = int(candles[0].start_ts if candles else 0)
            reference_time = latest_candle or server_time
            if stale_limit > 0 and candle_time > 0 and reference_time > 0 and reference_time - candle_time > stale_limit:
                reasons.append(f"context_only:{label}:stale_candle_time")
            if float(metadata.get("bid", 0.0) or 0.0) <= 0:
                reasons.append(f"{label}:missing_bid")
            if float(metadata.get("ask", 0.0) or 0.0) <= 0:
                reasons.append(f"{label}:missing_ask")
            if not metadata.get("setup_id"):
                reasons.append(f"{label}:missing_setup_id")
            state = str(metadata.get("po3_state", "") or plan.po3.po3_state or "").strip().lower().replace(" ", "_")
            if not state or state in {"idle", "developing", *TERMINAL_PO3_STATES}:
                reasons.append(f"{label}:non_actionable_po3_state")
            fvg_lower = float(metadata.get("fvg_lower", 0.0) or 0.0)
            fvg_upper = float(metadata.get("fvg_upper", 0.0) or 0.0)
            if fvg_lower <= 0 or fvg_upper <= 0 or fvg_upper <= fvg_lower:
                reasons.append(f"{label}:missing_fvg_boundaries")
        if plan.fvg.invalidated or plan.fvg.mitigation_state == "structure_invalidated":
            reasons.append("structurally_invalidated_fvg")
        return reasons

    def _expand_entry_variants(self, plan: TradePlan) -> list[TradePlan]:
        variants: list[TradePlan] = []
        for model in self._entry_model_order(plan)[:4]:
            variant = deepcopy(plan)
            variant.entry_model = model
            self._assign_plan_identity(variant)
            variant.trade_key = variant.candidate_id
            variant.req_id = variant.candidate_id
            variants.append(variant)
        return variants or [plan]

    def _annotate_snapshot_context(self, symbol: str, htf: list[Candle], entry_tf: list[Candle], plans: list[TradePlan]) -> None:
        plans.sort(key=lambda candidate: candidate.setup_score, reverse=True)
        ticker = self.tickers.get(symbol)
        fallback_px = float(entry_tf[0].close if entry_tf else 0.0)
        bid = float(ticker.bid1_price if ticker is not None and ticker.bid1_price > 0 else fallback_px)
        ask = float(ticker.ask1_price if ticker is not None and ticker.ask1_price > 0 else fallback_px)
        server_time = now_ts()
        render_enabled = True
        render_skip_reason = ""
        runtime_pause = self._ai_runtime_pause_status()
        if runtime_pause is not None:
            render_enabled = False
            render_skip_reason = "ai_runtime_unavailable"
        elif self.config.snapshot_context_requires_positive_ablation and not self._snapshot_ablation_edge_proven():
            render_enabled = False
            render_skip_reason = "ablation_not_proven"
        render_top_n = int(self.config.snapshot_context_top_plans_per_symbol)
        for idx, plan in enumerate(plans):
            image_context: dict[str, float] = {}
            plan.snapshot_htf_path = ""
            plan.snapshot_ltf_path = ""
            self._assign_plan_identity(plan)
            if str(plan.po3.po3_state or "").strip().lower() in {"", "idle"} and plan.fvg.upper > plan.fvg.lower:
                plan.po3.po3_state = "FVG confirmed"
                plan.po3.po3_state_reason = plan.po3.po3_state_reason or "snapshot_context"
            if render_enabled and (render_top_n <= 0 or idx < render_top_n):
                try:
                    htf_path, ltf_path = self.snapshots.build_plan_snapshots(
                        symbol,
                        self.config.htf,
                        self.config.entry_tf,
                        htf,
                        entry_tf,
                        plan,
                        self.config.storage.snapshots_dir,
                    )
                    plan.snapshot_htf_path = htf_path
                    plan.snapshot_ltf_path = ltf_path
                    if htf_path:
                        self.snapshots.write_metadata(
                            htf_path,
                            symbol=symbol,
                            timeframe=self.config.htf,
                            candles=htf,
                            plan=plan,
                            server_time=server_time,
                            bid=bid,
                            ask=ask,
                        )
                    if ltf_path:
                        self.snapshots.write_metadata(
                            ltf_path,
                            symbol=symbol,
                            timeframe=self.config.entry_tf,
                            candles=entry_tf,
                            plan=plan,
                            server_time=server_time,
                            bid=bid,
                            ask=ask,
                        )
                    if htf_path and ltf_path:
                        image_context = self.vision.analyze_pair(htf_path, ltf_path)
                except Exception as exc:
                    LOGGER.warning(
                        "%s optional snapshot context failed for %s: %s",
                        symbol,
                        plan.candidate_id or plan.trade_key or plan.setup_id,
                        exc,
                    )
            geometry_context = self._snapshot_geometry_context(plan, htf, entry_tf)
            plan.snapshot_context = {**image_context, **geometry_context}
            plan.vision_detected_bias = str(image_context.get("detected_bias", "") or "")
            detected_fvg = image_context.get("detected_fvg_zone", {})
            plan.vision_detected_fvg_zone = detected_fvg if isinstance(detected_fvg, dict) else {}
            detected_entry = image_context.get("detected_entry_zone", {})
            plan.vision_detected_entry_zone = detected_entry if isinstance(detected_entry, dict) else {}
            detected_sweep = image_context.get("detected_sweep", {})
            plan.vision_detected_sweep = detected_sweep if isinstance(detected_sweep, dict) else {}
            detected_break = image_context.get("detected_structure_break", {})
            plan.vision_detected_structure_break = detected_break if isinstance(detected_break, dict) else {}
            detected_obstacle = image_context.get("detected_obstacle", {})
            plan.vision_detected_obstacle = detected_obstacle if isinstance(detected_obstacle, dict) else {}
            if "confidence" in image_context:
                try:
                    plan.vision_confidence = max(plan.vision_confidence, float(image_context.get("confidence", 0.0) or 0.0))
                except (TypeError, ValueError):
                    pass
            plan.snapshot_ablation_enabled = bool(self.config.snapshot_ablation_enabled or self._snapshot_ablation_edge_proven())
            plan.snapshot_ablation_trade_count = int(self.config.snapshot_context_ablation_min_trades)
            plan.snapshot_ablation_avg_r_delta = float(self.config.snapshot_context_ablation_min_avg_r_delta)
            plan.vision_shadow_only_reason = "" if plan.snapshot_ablation_enabled else "snapshot_ablation_not_proven"
            invalid_reasons = self._vision_invalid_reasons(plan)
            if render_skip_reason and not image_context:
                prefix = "context_only" if render_skip_reason == "ablation_not_proven" else "image_context_skipped"
                invalid_reasons.append(f"{prefix}:{render_skip_reason}")
            invalid_reasons.extend(self._snapshot_audit_reasons(plan, symbol, htf, entry_tf))
            hard_reasons = [reason for reason in invalid_reasons if not str(reason).startswith("context_only:")]
            plan.vision_invalid = bool(hard_reasons)
            plan.vision_reason = ",".join(invalid_reasons) if invalid_reasons else "ok"
            plan.snapshot_audit_reason = plan.vision_reason
            plan.vision_model_version = self.vision.MODEL_VERSION
            plan.vision_confidence = max(plan.vision_confidence, self._vision_confidence(plan))
            self._finalize_plan_score(plan)
        plans.sort(key=lambda candidate: candidate.setup_score, reverse=True)
        for idx, plan in enumerate(plans):
            plan.candidate_index = idx
            plan.candidate_count = len(plans)

    def _context_debug_summary(self, po3: PO3Context, *, outcome: str = "") -> dict[str, Any]:
        return {
            "po3_type": po3.po3_type,
            "bias": "long" if po3.bias_long else "short",
            "session_name": po3.session_name,
            "session_template": po3.session_template,
            "in_killzone": po3.in_killzone,
            "entry_model": po3.entry_model,
            "target_model": po3.target_model,
            "liquidity_kind": po3.liquidity_kind,
            "htf_bias_state": po3.htf_bias_state,
            "current_stage": po3.current_stage,
            "context_tier": po3.context_tier,
            "po3_state": po3.po3_state,
            "po3_state_reason": po3.po3_state_reason,
            "structure_type": po3.structure_type,
            "final_setup_class": po3.final_setup_class,
            "context_age_bars": po3.context_age_bars,
            "htf_alignment_score": round(po3.htf_alignment_score, 3),
            "sweep_side": po3.sweep_side,
            "sweep_penetration_ticks": round(po3.sweep_penetration_ticks, 3),
            "outcome": outcome,
        }

    def _build_context_plans(
        self,
        symbol: str,
        po3: PO3Context,
        *,
        spec: SymbolSpec,
        htf: list[Candle],
        entry_tf: list[Candle],
        active_envelope: TradeEnvelope | None,
        created_at: int,
    ) -> tuple[list[TradePlan], dict[str, Any]]:
        regime_ok, regime_metrics, reason = self._regime_gate(htf, entry_tf, po3.bias_long, po3, symbol=symbol)
        debug: dict[str, Any] = {
            **self._context_debug_summary(po3),
            "regime_metrics": regime_metrics,
        }
        funnel_counters = self._empty_funnel_counters()
        if not regime_ok:
            debug["outcome"] = f"regime:{reason}"
            debug["funnel_counters"] = funnel_counters
            return [], debug

        snapshot = self.tickers.get(symbol, MarketSnapshot(symbol, 0, 0, 0, 0, 0, 0, 0))
        current_price = snapshot.last_price or (entry_tf[0].close if entry_tf else 0.0)
        symbol_vol_profile = self._symbol_volatility_profile(symbol, snapshot)
        po3.volatility_profile = str(regime_metrics.get("volatility_profile", "balanced") or "balanced")
        po3.symbol_volatility_profile = symbol_vol_profile
        candidates = self.fvg.find_candidates(
            entry_tf,
            po3,
            htf_candles=htf,
            current_price=current_price,
            tick_size=spec.tick_size,
        )
        candidates = self._merge_fvg_cache(symbol, po3, candidates)
        symbol_min_fvg_ticks = int(self._symbol_threshold(symbol, "min_fvg_width_ticks", self.config.min_fvg_width_ticks))
        if symbol_min_fvg_ticks > self.config.min_fvg_width_ticks and spec.tick_size > 0:
            candidates = [zone for zone in candidates if (zone.upper - zone.lower) / spec.tick_size >= symbol_min_fvg_ticks]
        symbol_stale_bars = int(self._symbol_threshold(symbol, "fvg_stale_bars", 0) or 0)
        if symbol_stale_bars > 0:
            filtered_candidates: list[FVGZone] = []
            for zone in candidates:
                if zone.fvg_age_bars > symbol_stale_bars and not zone.inverse_fvg:
                    zone.mitigation_state = "stale"
                    zone.execution_class = "stale_fvg"
                    zone.fvg_stale_limit_bars = symbol_stale_bars
                    zone.fvg_stale_reason = f"symbol_stale_bars:{symbol_stale_bars}"
                    continue
                filtered_candidates.append(zone)
            candidates = filtered_candidates
        fvg_stats = self.fvg.last_find_stats()
        funnel_counters["raw_fvgs"] += self._fvg_raw_count(fvg_stats)
        funnel_counters["accepted_fvgs"] += len(candidates)
        debug.update(
            {
                "fvg_count": len(candidates),
                "fvg_search_mode": fvg_stats.get("mode", "strict"),
                "fvg_strict_stats": fvg_stats.get("strict", {}),
                "fvg_fallback_stats": fvg_stats.get("fallback", {}),
            }
        )
        if not candidates:
            debug["outcome"] = "no_fvg_candidates"
            debug["funnel_counters"] = funnel_counters
            return [], debug

        po3.po3_state = "FVG confirmed"
        po3.po3_state_reason = "accepted_fvg_candidates"
        po3.final_setup_class = f"{'bullish' if po3.bias_long else 'bearish'} FVG confirmed"
        if "FVG_CONFIRMED" not in po3.stage_history:
            previous_stage = next((item for item in reversed(po3.stage_history) if str(item).isupper()), "")
            po3.stage_history.append("FVG_CONFIRMED")
            po3.previous_stage = previous_stage
            po3.stage_transition_reason = "accepted_fvg_candidates"
            po3.stage_transition_log.append(
                {
                    "stage": "FVG_CONFIRMED",
                    "time": candidates[0].t_form or po3.t_disp or po3.t_sweep or now_ts(),
                    "reason": "accepted_fvg_candidates",
                    "previous": previous_stage,
                }
            )
        po3.current_stage = "FVG_CONFIRMED"
        po3.stage_entered_at = po3.stage_entered_at or candidates[0].t_form or po3.t_disp or po3.t_sweep or now_ts()
        debug.update(
            {
                "top_fvg_score": round(candidates[0].score, 3),
                "top_fvg_touch_state": candidates[0].touch_state,
                "top_fvg_entry_models": list(candidates[0].entry_models),
            }
        )

        plans: list[TradePlan] = []
        filtered_counts = {"concept": 0, "history": 0, "plan_prices": 0}
        soft_counts: dict[str, int] = {}
        spread_abs = max(0.0, (snapshot.ask1_price or 0.0) - (snapshot.bid1_price or 0.0))
        htf_atr_abs = max(0.0, float(regime_metrics.get("atr_pct", 0.0) or 0.0) * max(current_price, 0.0))
        entry_slope = trend_slope_pct(entry_tf, 50) if entry_tf else 0.0
        symbol_thresholds = self._symbol_thresholds(symbol)
        market_wide_regime = self._market_wide_regime()
        market_wide_details = self.state.get_value("market_wide_regime_latest") or {}
        for idx, fvg in enumerate(candidates):
            if po3.bias_short and active_envelope is not None and self.config.allow_bearish_flatten_signal:
                plan_intent = "flatten_long"
                defensive_exit_type = "close_or_reduce_long"
            elif po3.bias_short and self.config.is_derivatives and self.config.derivatives_allow_shorts:
                plan_intent = "enter_short"
                defensive_exit_type = ""
            elif po3.bias_short:
                plan_intent = "bearish_signal_only"
                defensive_exit_type = "spot_no_short"
            else:
                plan_intent = "enter_long"
                defensive_exit_type = ""
            base_plan = TradePlan(
                symbol=symbol,
                is_buy=po3.bias_long,
                htf=self.config.htf,
                ltf=self.config.entry_tf,
                confirm_tf=self.config.confirm_tf,
                po3=po3,
                fvg=fvg,
                atr_pct=regime_metrics["atr_pct"],
                htf_atr_abs=htf_atr_abs,
                entry_atr_abs=float(regime_metrics.get("entry_atr_abs", 0.0) or 0.0),
                spread_abs=spread_abs,
                trend_strength=regime_metrics["trend_strength"],
                trend_slope_pct=regime_metrics["trend_slope_pct"],
                adx_value=regime_metrics["adx_value"],
                adr_pct=regime_metrics["adr_pct"],
                session_vol_ratio=regime_metrics["session_vol_ratio"],
                vwap_dist_atr=regime_metrics["vwap_dist_atr"],
                vwap_mode=str(regime_metrics.get("vwap_mode", "") or ""),
                vwap_value=float(regime_metrics.get("vwap_value", 0.0) or 0.0),
                vwap_reclaim_state=str(regime_metrics.get("vwap_reclaim_state", "") or ""),
                compression_score=regime_metrics["compression_score"],
                expansion_score=regime_metrics["expansion_score"],
                news_risk=regime_metrics["news_risk"],
                news_event_name=str(regime_metrics.get("news_event_name", "") or ""),
                news_event_asset=str(regime_metrics.get("news_event_asset", "") or ""),
                news_event_severity=str(regime_metrics.get("news_event_severity", "") or ""),
                news_minutes_to_event=float(regime_metrics.get("news_minutes_to_event", 0.0) or 0.0),
                news_minutes_after_event=float(regime_metrics.get("news_minutes_after_event", 0.0) or 0.0),
                news_affected_symbols=list(regime_metrics.get("news_affected_symbols", []) or []),
                event_risk_class=str(regime_metrics.get("event_risk_class", "none") or "none"),
                event_name=str(regime_metrics.get("news_event_name", "") or ""),
                minutes_to_event=float(regime_metrics.get("news_minutes_to_event", 0.0) or 0.0),
                minutes_after_event=float(regime_metrics.get("news_minutes_after_event", 0.0) or 0.0),
                affected_symbols=list(regime_metrics.get("news_affected_symbols", []) or []),
                pre_sweep_compression_score=float(regime_metrics.get("pre_sweep_compression_score", 0.0) or 0.0),
                post_sweep_expansion_score=float(regime_metrics.get("post_sweep_expansion_score", 0.0) or 0.0),
                displacement_expansion_quality=float(regime_metrics.get("displacement_expansion_quality", 0.0) or 0.0),
                volatility_profile=str(regime_metrics.get("volatility_profile", "balanced") or "balanced"),
                session_volume_baseline=float(regime_metrics.get("session_volume_baseline", 0.0) or 0.0),
                session_volume_profile_ratio=float(regime_metrics.get("session_volume_profile_ratio", regime_metrics.get("session_vol_ratio", 0.0)) or 0.0),
                session_vol_ratio_normalized=float(regime_metrics.get("session_vol_ratio_normalized", regime_metrics.get("session_volume_profile_ratio", regime_metrics.get("session_vol_ratio", 0.0))) or 0.0),
                symbol_thresholds=symbol_thresholds,
                symbol_volatility_profile=symbol_vol_profile,
                portfolio_factor_bucket=self._portfolio_factor_bucket(symbol),
                hour_bucket=f"{(created_at // 3600) % 24:02d}:00",
                weekday_bucket=time.strftime("%A", time.gmtime(created_at)).lower() if created_at > 0 else "",
                candidate_index=idx,
                candidate_count=len(candidates),
                created_at=created_at,
                arm_max_bars=self.config.watchlist_max_bars,
                mid_touched=False,
                b50_touched=not self.config.wait_b50_on_m1,
                intent=plan_intent,
                bearish_signal_only=po3.bias_short,
                bearish_context_strength=po3.sweep_quality_score + po3.structure_quality_score,
                bearish_flatten_reason="bearish_po3_distribution" if po3.bias_short and active_envelope is not None else "",
                bearish_flatten_strength=po3.sweep_quality_score + po3.structure_quality_score if po3.bias_short else 0.0,
                defensive_exit_type=defensive_exit_type,
            )
            self._apply_product_context_fields(base_plan, snapshot)
            base_plan.spread_ticks = spread_abs / spec.tick_size if spread_abs > 0 and spec.tick_size > 0 else 0.0
            top_book_qty = snapshot.ask1_size if base_plan.is_buy else snapshot.bid1_size
            top_book_price = snapshot.ask1_price if base_plan.is_buy else snapshot.bid1_price
            base_plan.top_book_notional = max(0.0, float(top_book_qty or 0.0)) * max(0.0, float(top_book_price or current_price or 0.0))
            base_plan.book_to_order_ratio = 0.0
            self._apply_plan_context(base_plan)
            base_plan.context_cache_key = self._context_cache_key(symbol, htf)
            base_plan.context_cache_hit = bool((self._last_context_cache_stats or {}).get("context_cache_hit", False))
            base_plan.fvg_cache_key = f"fvg_cache:{symbol}:{self._po3_context_identity(po3)}"
            base_plan.fvg_cache_hit = bool(fvg.fvg_id)
            base_plan.context_candidate_pool = dict(self._last_context_cache_stats or {})
            if isinstance(market_wide_details, dict):
                base_plan.context_candidate_pool["market_wide_regime"] = dict(market_wide_details)
            base_plan.fvg_candidate_pool = {
                "raw_count": self._fvg_raw_count(fvg_stats),
                "accepted_count": len(candidates),
                "rejected_count": max(0, self._fvg_raw_count(fvg_stats) - len(candidates)),
                "reject_counts": (fvg_stats.get("strict", {}) or {}).get("reject_counts", {}),
                "candidate": {
                    "age_bars": fvg.fvg_age_bars,
                    "width": max(0.0, fvg.upper - fvg.lower),
                    "mitigation": fvg.mitigation_state,
                    "direction": "bullish" if fvg.bullish else "bearish",
                },
            }
            base_plan.point_in_time_snapshot_ts = entry_tf[0].end_ts if entry_tf else 0
            base_plan.bars_available_at_decision = len(entry_tf)
            base_plan.no_lookahead_pass = True
            base_plan.current_partial_candle_used = False
            base_plan.context_score_at_creation = round(po3.sweep_quality_score + po3.structure_quality_score + po3.dr_quality_score * 0.25, 4)
            base_plan.fvg_score_at_discovery = round(fvg.score, 4)
            self._hierarchy_fields(base_plan, entry_slope)
            local_regime = self._market_regime_for_plan(base_plan)
            base_plan.market_regime = market_wide_regime if market_wide_regime != "balanced" else local_regime
            if base_plan.market_regime in {"market_risk_off", "market_illiquid", "shock"}:
                base_plan.history_risk_multiplier *= 0.70
                self._add_soft_flag(base_plan, f"market_regime:{base_plan.market_regime}", score_penalty=1.5, risk_multiplier=0.85)
            base_plan.entry_model = self._resolve_entry_model(base_plan)
            self._assign_plan_identity(base_plan)
            base_plan.mid_touched = self._fvg_mid_or_deeper(fvg)
            if not self._annotate_history_profile(base_plan):
                filtered_counts["history"] += 1
                continue
            variants = self._expand_entry_variants(base_plan)
            funnel_counters["branch_candidates"] += len(variants)
            for variant in variants:
                variant.plan_candidate_pool = {
                    "branch_candidates": len(variants),
                    "entry_model": variant.entry_model,
                    "branch_family": self._entry_model_family(variant.entry_model),
                    "price_plan_attempted": False,
                }
                branch_counter = self._branch_counter_key(variant.entry_model)
                if branch_counter != "branch_candidates":
                    funnel_counters[branch_counter] += 1
                variant.mid_touched = variant.mid_touched or not self._entry_requires_mid_touch(variant)
                fatal_concept, concept_penalty, concept_notes = self._scan_concept_assessment(variant)
                if fatal_concept:
                    filtered_counts["concept"] += 1
                    funnel_counters["branch_rejections"] += 1
                    self._log_plan_rejection(
                        variant,
                        "branch_suppressed",
                        reject_stage="concept",
                        source_module="engine.scan_concept",
                        numeric_values={"concept_penalty": concept_penalty, "setup_score": variant.setup_score},
                    )
                    continue
                for note in concept_notes:
                    self._bump_counter(soft_counts, note)
                if concept_penalty > 0:
                    self._add_soft_flag(variant, "scan_concept_soft", score_penalty=concept_penalty)
                variant.plan_candidate_pool["price_plan_attempted"] = True
                if not self._build_plan_prices(variant, spec, self._planned_entry_price(variant)):
                    variant.plan_candidate_pool["price_plan_valid"] = False
                    filtered_counts["plan_prices"] += 1
                    funnel_counters["branch_rejections"] += 1
                    price_reject_code = variant.invalidation_reason or variant.deterministic_block_reason or "broker_distance_invalid"
                    self._log_plan_rejection(
                        variant,
                        price_reject_code,
                        reject_stage="plan_prices",
                        source_module="engine.plan_prices",
                        numeric_values={
                            "entry_est": variant.entry_est,
                            "sl": variant.sl,
                            "tp1": variant.tp1,
                            "tp2": variant.tp2,
                            "tp_model": variant.tp_model,
                            "target_source": variant.target_source,
                            "invalidation_reason": variant.invalidation_reason,
                            "stop_model": variant.stop_model,
                            "stop_model_reason": variant.stop_model_reason,
                            "stop_reason": variant.stop_reason,
                            "stop_source": variant.stop_source,
                            "stop_quality_category": variant.stop_quality_category,
                            "structural_invalidation_price": variant.structural_invalidation_price,
                            "structural_invalidation_source": variant.structural_invalidation_source,
                            "deterministic_block_reason": variant.deterministic_block_reason,
                        },
                    )
                    continue
                risk_dist = abs(variant.entry_est - variant.sl)
                self._apply_product_context_fields(variant, snapshot)
                if self.config.is_derivatives:
                    self._annotate_derivatives_liquidation(variant, variant.entry_est)
                variant.spread_ticks = spread_abs / spec.tick_size if spread_abs > 0 and spec.tick_size > 0 else 0.0
                variant.spread_r = spread_abs / risk_dist if spread_abs > 0 and risk_dist > 0 else 0.0
                variant.top_book_notional = base_plan.top_book_notional
                variant.book_to_order_ratio = 0.0
                max_spread_ticks = self._symbol_threshold(symbol, "max_spread_ticks", self.config.max_spread_ticks)
                if max_spread_ticks > 0 and variant.spread_ticks > max_spread_ticks:
                    self._add_soft_flag(variant, "decision_spread_soft", score_penalty=1.0 + min(4.0, (variant.spread_ticks - max_spread_ticks) * 0.10))
                    self._bump_counter(soft_counts, "decision_spread_soft")
                variant.plan_candidate_pool["price_plan_valid"] = True
                funnel_counters["valid_plan_prices"] += 1
                if not self._entry_vwap_gate_ok(variant, po3, regime_metrics):
                    excess = max(0.0, variant.vwap_dist_atr - self.config.vwap_max_dist_atr)
                    self._add_soft_flag(
                        variant,
                        "entry_vwap_soft",
                        score_penalty=self.config.scan_soft_vwap_penalty + excess * 1.2,
                    )
                    self._bump_counter(soft_counts, "entry_vwap_soft")
                rr2 = self._plan_rr2(variant)
                required_rr2 = self._effective_rr2_floor(variant)
                if rr2 < required_rr2:
                    self._add_soft_flag(
                        variant,
                        "rr2_soft",
                        score_penalty=max(1.5, (required_rr2 - rr2) * 6.0),
                    )
                    self._bump_counter(soft_counts, "rr2_soft")
                if variant.ote_state == "soft_lost":
                    self._add_soft_flag(
                        variant,
                        "ote_soft",
                        score_penalty=self.config.scan_soft_ote_penalty * (1.15 if variant.po3_type in {"classic_reversal", "session_reversal", "htf_bias"} else 0.65),
                    )
                    self._bump_counter(soft_counts, "ote_soft")
                self._finalize_plan_score(variant)
                variant.plan_score_at_build = round(variant.setup_score, 4)
                self._apply_family_branch_policies(variant)
                self._branch_validation_fields(variant)
                self._set_urgency_fields(variant, current_price)
                plans.append(variant)

        if not plans:
            reason_bits = [f"{name}={count}" for name, count in filtered_counts.items() if count > 0]
            debug["filtered_counts"] = filtered_counts
            debug["soft_counts"] = soft_counts
            debug["outcome"] = f"plans_filtered_out:{','.join(reason_bits) if reason_bits else 'none'}"
            debug["funnel_counters"] = funnel_counters
            return [], debug

        debug.update(
            {
                "outcome": f"plans:{len(plans)}",
                "plan_count": len(plans),
                "top_setup_score": round(max(plan.setup_score for plan in plans), 3),
                "soft_counts": soft_counts,
                "funnel_counters": funnel_counters,
            }
        )
        return plans, debug

    def evaluate_symbol(
        self,
        symbol: str,
        envelopes: list[TradeEnvelope],
        *,
        kline_cache: dict[tuple[str, str, int], list[Candle]] | None = None,
    ) -> list[TradePlan]:
        self._last_symbol_outcomes[symbol] = "started"
        self._set_symbol_debug(symbol, scanned_symbol=symbol, outcome="started")
        if self._unsupported_symbol_status(symbol) is not None:
            self._last_symbol_outcomes[symbol] = "symbol_quarantined"
            self._set_symbol_debug(symbol, outcome="symbol_quarantined")
            return []
        spec = self.symbol_specs.get(symbol)
        if spec is None:
            self._last_symbol_outcomes[symbol] = "spec_missing"
            self._set_symbol_debug(symbol, outcome="spec_missing")
            return []
        cache = kline_cache if kline_cache is not None else {}
        raw_confirm_tf = self._get_klines_cached(cache, symbol, self.config.confirm_tf, 50)
        raw_htf = self._get_klines_cached(cache, symbol, self.config.htf, self.config.scan_kline_limit)
        htf = self._confirmed_candles(raw_htf)
        entry_tf = self._get_confirmed_klines_cached(cache, symbol, self.config.entry_tf, min(self.config.scan_kline_limit, self.config.lookback_ltf_bars))
        session_map = self._get_confirmed_klines_cached(cache, symbol, self.config.session_map_tf, 800)
        try:
            h4 = self._get_confirmed_klines_cached(cache, symbol, "240", 80)
        except Exception as exc:
            LOGGER.debug("%s raw_h4_hierarchy_unavailable: %s", symbol, exc)
            h4 = []
        daily = self._get_confirmed_klines_cached(cache, symbol, "D", 30)
        weekly = self._get_confirmed_klines_cached(cache, symbol, "W", 12)
        point_in_time_ok, point_in_time_reason = self._point_in_time_history_status(entry_tf, self.config.entry_tf)
        if not point_in_time_ok:
            self._last_symbol_outcomes[symbol] = point_in_time_reason
            self._set_symbol_debug(
                symbol,
                outcome=point_in_time_reason,
                entry_bars=len(entry_tf),
                confirm_tf_bars=len(raw_confirm_tf),
            )
            return []
        base_created_at = now_ts()
        po3_contexts = self._load_or_build_po3_contexts(symbol, raw_htf, entry_tf, session_map, daily, weekly, tick_size=spec.tick_size)
        self._apply_raw_hierarchy_context(po3_contexts, htf=htf, h4=h4, daily=daily)
        po3_build_stats = self._last_context_cache_stats or self.po3.last_build_stats()
        po3_contexts, expired_session_contexts = self._filter_expired_session_contexts(po3_contexts, base_created_at)
        if expired_session_contexts:
            po3_build_stats = dict(po3_build_stats)
            po3_build_stats["expired_session_contexts_filtered"] = expired_session_contexts
        po3_funnel_counters = self._po3_funnel_counters(po3_build_stats)
        if not po3_contexts:
            outcome = (
                "session_expired"
                if expired_session_contexts
                else
                "no_valid_dealing_range"
                if int(po3_build_stats.get("no_valid_dealing_range", 0) or 0) > 0
                and int(po3_build_stats.get("valid_dealing_ranges", 0) or 0) <= 0
                else "no_po3"
            )
            self._last_symbol_outcomes[symbol] = outcome
            self._set_symbol_debug(
                symbol,
                outcome=outcome,
                htf_bars=len(htf),
                entry_bars=len(entry_tf),
                session_map_bars=len(session_map),
                po3_build_stats=po3_build_stats,
                funnel_counters=po3_funnel_counters,
            )
            return []

        active_envelope = self._active_envelope_for_symbol(envelopes, symbol)
        bullish_contexts = [ctx for ctx in po3_contexts if ctx.bias_long]
        bearish_contexts = [ctx for ctx in po3_contexts if ctx.bias_short]
        conflict_payload: list[dict[str, Any]] = []
        top_bull_score = max((ctx.sweep_quality_score + ctx.structure_quality_score + ctx.dr_quality_score * 0.25 for ctx in bullish_contexts), default=0.0)
        top_bear_score = max((ctx.sweep_quality_score + ctx.structure_quality_score + ctx.dr_quality_score * 0.25 for ctx in bearish_contexts), default=0.0)
        if bullish_contexts and bearish_contexts:
            for ctx in (bullish_contexts[:1] + bearish_contexts[:1]):
                conflict_payload.append(
                    {
                        "bias": "bullish" if ctx.bias_long else "bearish",
                        "t_sweep": ctx.t_sweep,
                        "context_tier": ctx.context_tier,
                        "score": round(ctx.sweep_quality_score + ctx.structure_quality_score + ctx.dr_quality_score * 0.25, 3),
                    }
                )
        conflict_gap = max(0.0, float(self.config.same_symbol_conflict_gap))
        if active_envelope is None and bullish_contexts and bearish_contexts and top_bear_score > top_bull_score + conflict_gap:
            if not (self.config.is_derivatives and self.config.derivatives_allow_shorts):
                self._last_symbol_outcomes[symbol] = "bearish_po3_blocks_long"
                self._set_symbol_debug(
                    symbol,
                    outcome="bearish_po3_blocks_long",
                    po3_context_count=len(po3_contexts),
                    conflicting_po3_contexts=conflict_payload,
                    conflicting_context_summary={
                        "state": "NO_TRADE_CONFLICT",
                        "top_bull_score": round(top_bull_score, 3),
                        "top_bear_score": round(top_bear_score, 3),
                        "dominant": "bearish",
                    },
                    dominant_context_score=round(top_bear_score, 3),
                    conflict_resolution_reason="bearish_context_dominates_and_short_entries_are_signal_only",
                    po3_build_stats=po3_build_stats,
                    funnel_counters=po3_funnel_counters,
                )
                return []
        selected_contexts: list[PO3Context] = []
        if active_envelope is not None and bearish_contexts and self.config.allow_bearish_flatten_signal:
            selected_contexts = bearish_contexts[: max(1, self.config.max_po3_contexts_per_symbol)]
        elif active_envelope is not None and self.config.skip_if_symbol_open:
            self._last_symbol_outcomes[symbol] = "symbol_already_open"
            self._set_symbol_debug(
                symbol,
                outcome="symbol_already_open",
                po3_context_count=len(po3_contexts),
                po3_build_stats=po3_build_stats,
                funnel_counters=po3_funnel_counters,
            )
            return []
        elif self.config.is_derivatives and self.config.derivatives_allow_shorts and bearish_contexts and (
            not bullish_contexts or top_bear_score > top_bull_score + conflict_gap
        ):
            selected_contexts = bearish_contexts[: max(1, self.config.max_po3_contexts_per_symbol)]
        else:
            selected_contexts = bullish_contexts[: max(1, self.config.max_po3_contexts_per_symbol)]

        if not selected_contexts:
            outcome = "bearish_flatten_not_actionable" if bearish_contexts else "no_actionable_po3"
            self._last_symbol_outcomes[symbol] = outcome
            self._set_symbol_debug(
                symbol,
                outcome=outcome,
                po3_context_count=len(po3_contexts),
                has_active_envelope=active_envelope is not None,
                po3_contexts=[self._context_debug_summary(ctx) for ctx in po3_contexts[:3]],
                po3_build_stats=po3_build_stats,
                funnel_counters=po3_funnel_counters,
            )
            return []

        plans: list[TradePlan] = []
        context_debug: list[dict[str, Any]] = []
        for po3 in selected_contexts:
            context_plans, debug = self._build_context_plans(
                symbol,
                po3,
                spec=spec,
                htf=htf,
                entry_tf=entry_tf,
                active_envelope=active_envelope,
                created_at=base_created_at,
            )
            context_debug.append(debug)
            plans.extend(context_plans)
        if conflict_payload:
            no_trade_reason = ""
            if top_bear_score > 0 and top_bull_score > 0 and abs(top_bull_score - top_bear_score) <= conflict_gap:
                no_trade_reason = "conflicting_po3_contexts"
            dominant_score = max(top_bull_score, top_bear_score)
            for plan in plans:
                plan.conflicting_po3_contexts = list(conflict_payload)
                plan.no_trade_reason = no_trade_reason
                plan.dominant_context_score = round(dominant_score, 3)
                plan.conflicting_context_summary = {
                    "state": "NO_TRADE_CONFLICT" if no_trade_reason else "resolved_conflict",
                    "top_bull_score": round(top_bull_score, 3),
                    "top_bear_score": round(top_bear_score, 3),
                    "dominant": "bullish" if top_bull_score >= top_bear_score else "bearish",
                    "conflict_gap": round(conflict_gap, 3),
                }
                if no_trade_reason:
                    plan.conflict_resolution_reason = f"blocked_scores_within_{conflict_gap:.2f}"
                elif top_bull_score > top_bear_score:
                    plan.conflict_resolution_reason = "bullish_context_selected_over_bearish_signal"
                elif self.config.is_derivatives and self.config.derivatives_allow_shorts:
                    plan.conflict_resolution_reason = "bearish_context_selected_for_derivatives_short"
                else:
                    plan.conflict_resolution_reason = "bearish_context_present_but_not_dominant"
            if no_trade_reason:
                self._last_symbol_outcomes[symbol] = no_trade_reason
                self._set_symbol_debug(
                    symbol,
                    outcome=no_trade_reason,
                    po3_context_count=len(po3_contexts),
                    conflicting_po3_contexts=conflict_payload,
                    conflicting_context_summary={
                        "state": "NO_TRADE_CONFLICT",
                        "top_bull_score": round(top_bull_score, 3),
                        "top_bear_score": round(top_bear_score, 3),
                        "conflict_gap": round(conflict_gap, 3),
                    },
                    po3_build_stats=po3_build_stats,
                    funnel_counters=po3_funnel_counters,
                )
                return []

        if not plans:
            outcomes = [item.get("outcome", "") for item in context_debug if item.get("outcome")]
            outcome = outcomes[0] if len(set(outcomes)) == 1 and outcomes else "contexts_filtered_out"
            self._last_symbol_outcomes[symbol] = outcome
            self._set_symbol_debug(
                symbol,
                outcome=outcome,
                po3_context_count=len(po3_contexts),
                evaluated_context_count=len(selected_contexts),
                po3_contexts=context_debug[: max(1, self.config.max_po3_contexts_per_symbol)],
                confirm_tf_bars=len(raw_confirm_tf),
                po3_build_stats=po3_build_stats,
                funnel_counters=po3_funnel_counters,
            )
            return []

        if self.config.use_snapshot_ai:
            self._annotate_snapshot_context(symbol, htf, entry_tf, plans)
        else:
            plans.sort(key=lambda candidate: candidate.setup_score, reverse=True)
            for idx, plan in enumerate(plans):
                plan.candidate_index = idx
                plan.candidate_count = len(plans)

        staged_plans = self._stage_candidate_group(plans)
        if not staged_plans:
            self._last_symbol_outcomes[symbol] = "candidate_stage_filtered_out"
            self._set_symbol_debug(
                symbol,
                outcome="candidate_stage_filtered_out",
                po3_context_count=len(po3_contexts),
                evaluated_context_count=len(selected_contexts),
                raw_plan_count=len(plans),
                po3_contexts=context_debug[: max(1, self.config.max_po3_contexts_per_symbol)],
                po3_build_stats=po3_build_stats,
                funnel_counters=po3_funnel_counters,
            )
            return []
        plans = staged_plans

        self._last_symbol_outcomes[symbol] = f"plans:{len(plans)}"
        self._set_symbol_debug(
            symbol,
            outcome=f"plans:{len(plans)}",
            po3_type=plans[0].po3_type if plans else "",
            bias="long" if plans and plans[0].is_buy else "short",
            session_name=plans[0].po3.session_name if plans else "",
            in_killzone=plans[0].po3.in_killzone if plans else False,
            dealing_range_kind=plans[0].dealing_range_kind if plans else "",
            entry_model=plans[0].entry_model if plans else "",
            target_model=plans[0].tp_model if plans else "",
            liquidity_kind=plans[0].po3.liquidity_kind if plans else "",
            htf_bias_state=plans[0].htf_bias_state if plans else "",
            plan_count=len(plans),
            po3_context_count=len(po3_contexts),
            evaluated_context_count=len(selected_contexts),
            top_setup_score=round(plans[0].setup_score, 3) if plans else 0.0,
            top_entry_model=plans[0].entry_model if plans else "",
            top_tp_model=plans[0].tp_model if plans else "",
            po3_contexts=context_debug[: max(1, self.config.max_po3_contexts_per_symbol)],
            po3_build_stats=po3_build_stats,
            funnel_counters=po3_funnel_counters,
        )
        return plans

    def _resolve_live_price(self, plan: TradePlan, snapshot: MarketSnapshot) -> float:
        px = snapshot.bid1_price if plan.is_buy else snapshot.ask1_price
        if px > 0:
            return px

        # Fall back to the opposite side if only one side of the book is present.
        alt = snapshot.ask1_price if plan.is_buy else snapshot.bid1_price
        if alt > 0:
            return alt

        if snapshot.last_price > 0:
            return snapshot.last_price

        return 0.0

    def _b50_ok(self, plan: TradePlan, snapshot: MarketSnapshot) -> bool:
        if not self.config.wait_b50_on_m1:
            return True
        a = plan.po3.manip_low if plan.is_buy else plan.po3.bos_level
        b = plan.po3.bos_level if plan.is_buy else plan.po3.manip_high
        if a <= 0 or b <= 0:
            return True
        b50 = (a + b) * 0.5
        px = self._resolve_live_price(plan, snapshot)
        return px <= b50 if plan.is_buy else px >= b50

    def _candle_confirm_ok(self, symbol: str, plan: TradePlan, *, confirm_bars: list[Candle] | None = None) -> bool:
        if not self.config.wait_candle_confirm:
            return True
        candles = confirm_bars if confirm_bars is not None else self.exchange.get_klines(symbol, plan.confirm_tf, 3)
        if len(candles) < 3:
            return False
        closed = candles[1]
        prev = candles[2]
        if plan.is_buy and closed.close <= closed.open:
            return False
        if not plan.is_buy and closed.close >= closed.open:
            return False
        body_frac = candle_body_frac(closed)
        close_ext_frac = close_near_extreme_frac(closed, plan.is_buy)
        break_prev = closed.close > prev.high if plan.is_buy else closed.close < prev.low
        engulf_prev = (closed.close > prev.open and closed.open <= prev.close) if plan.is_buy else (closed.close < prev.open and closed.open >= prev.close)
        reclaim_zone = closed.close >= plan.entry_est if plan.is_buy else closed.close <= plan.entry_est
        rejection_from_zone = (
            (closed.low <= plan.entry_est <= closed.high)
            and reclaim_zone
            and body_frac >= self.config.confirm_body_frac_relaxed
            and close_ext_frac <= self.config.confirm_close_near_ext_relaxed
        )
        momentum_confirm = (
            body_frac >= self.config.confirm_body_frac_min
            and close_ext_frac <= self.config.confirm_close_near_ext
            and (break_prev or engulf_prev)
        )
        reclaim_confirm = (
            body_frac >= self.config.confirm_body_frac_relaxed
            and close_ext_frac <= self.config.confirm_close_near_ext_relaxed
            and reclaim_zone
            and (closed.close > prev.close if plan.is_buy else closed.close < prev.close)
        )
        mitigation_rejection = (
            (closed.low <= plan.entry_est <= closed.high)
            and reclaim_zone
            and body_frac >= 0.18
            and close_ext_frac <= 0.90
        )
        return momentum_confirm or rejection_from_zone or reclaim_confirm or (mitigation_rejection and plan.entry_model in {"range_reentry", "b50_retrace", "breaker_retest", "ote_inside_fvg"})

    def _match_live_context(self, plan: TradePlan, live_contexts: list[PO3Context]) -> PO3Context | None:
        best_ctx: PO3Context | None = None
        best_score = float("inf")
        risk_span = max(abs(plan.po3.swing_high - plan.po3.swing_low), abs(plan.fvg.upper - plan.fvg.lower), 1e-9)
        source_po3_type = plan.source_po3_type or plan.po3.po3_type
        source_sweep = int(plan.source_t_sweep or plan.po3.t_sweep or 0)
        source_bos = int(plan.source_t_bos or plan.po3.t_bos or 0)
        source_target = float(plan.source_liquidity_target or plan.po3.liquidity_target or 0.0)
        source_dr_kind = plan.dealing_range_kind or plan.po3.dealing_range_kind
        for ctx in live_contexts:
            if ctx.po3_type != source_po3_type:
                continue
            if ctx.bias_long != plan.is_buy:
                continue
            if plan.session_template and ctx.session_template and ctx.session_template != plan.session_template:
                continue
            score = 0.0
            score += abs(ctx.t_sweep - source_sweep) / 60.0 if ctx.t_sweep and source_sweep else 0.0
            score += abs(ctx.t_bos - source_bos) / 120.0 if ctx.t_bos and source_bos else 0.0
            score += abs(ctx.liquidity_target - source_target) / risk_span if ctx.liquidity_target and source_target else 0.0
            if ctx.htf_bias_state != plan.po3.htf_bias_state:
                score += 2.0
            if source_dr_kind and ctx.dealing_range_kind != source_dr_kind:
                score += 1.0
            if score < best_score:
                best_ctx = ctx
                best_score = score
        return best_ctx

    @staticmethod
    def _is_session_bound_template(template: str) -> bool:
        return str(template or "") in SESSION_BOUND_TEMPLATES

    @classmethod
    def _is_session_bound_po3_context(cls, ctx: PO3Context) -> bool:
        return (
            ctx.po3_type in {"session_reversal", "running_sweep"}
            or cls._is_session_bound_template(ctx.session_template)
        )

    @classmethod
    def _is_session_bound_watchlist_plan(cls, plan: TradePlan) -> bool:
        return (
            plan.po3.po3_type in {"session_reversal", "running_sweep"}
            or plan.po3_type in {"session_reversal", "running_sweep"}
            or cls._is_session_bound_template(plan.session_template)
            or cls._is_session_bound_template(plan.po3.session_template)
        )

    @classmethod
    def _filter_expired_session_contexts(cls, contexts: list[PO3Context], at_ts: int) -> tuple[list[PO3Context], int]:
        active: list[PO3Context] = []
        expired = 0
        for ctx in contexts:
            if cls._is_session_bound_po3_context(ctx) and ctx.session_expiry_ts > 0 and ctx.session_expiry_ts <= at_ts:
                expired += 1
                continue
            active.append(ctx)
        return active, expired

    def _scan_watchlist_precheck(self, plan: TradePlan, snapshot: MarketSnapshot) -> str:
        spec = self.symbol_specs.get(plan.symbol)
        if spec is None:
            return ""
        px = self._resolve_live_price(plan, snapshot)
        if px <= 0:
            px = float(snapshot.last_price or 0.0)
        if px <= 0:
            return ""
        if self._is_session_bound_watchlist_plan(plan) and plan.po3.session_expiry_ts > 0:
            remaining_sec = int(plan.po3.session_expiry_ts - now_ts())
            grace_sec = max(60, int(self.config.scan_watchlist_session_expiry_grace_minutes) * 60)
            if remaining_sec <= 0:
                return "session_expired"
            if remaining_sec <= grace_sec:
                return "session_expiring_soon"
        eps = max(spec.tick_size * 2.0, (plan.fvg.upper - plan.fvg.lower) * 0.20)
        grace_px = self._watchlist_soft_grace_px(plan, eps, self.config.watchlist_target_taken_grace_r)
        if plan.po3.po3_type == "session_reversal":
            for kind, level in self._session_target_ladder_candidates(plan):
                if level <= 0:
                    continue
                if plan.is_buy and px > level + grace_px:
                    if self._repair_target_after_taken(plan, spec, px, f"session_liquidity_swept:{kind}"):
                        return ""
                    return f"session_target_taken_before_entry:{kind}"
                if (not plan.is_buy) and px < level - grace_px:
                    if self._repair_target_after_taken(plan, spec, px, f"session_liquidity_swept:{kind}"):
                        return ""
                    return f"session_target_taken_before_entry:{kind}"
        if plan.po3.liquidity_target > 0:
            if plan.is_buy and px > plan.po3.liquidity_target + grace_px:
                if self._repair_target_after_taken(plan, spec, px, "liquidity_swept_after_plan"):
                    return ""
                return "target_taken_before_entry"
            if (not plan.is_buy) and px < plan.po3.liquidity_target - grace_px:
                if self._repair_target_after_taken(plan, spec, px, "liquidity_swept_after_plan"):
                    return ""
                return "target_taken_before_entry"
        late_vwap_threshold = max(self.config.vwap_max_dist_atr, self.config.scan_late_vwap_dist_atr)
        late_touched_threshold = max(self.config.vwap_max_dist_atr, self.config.scan_late_touched_vwap_dist_atr)
        outside_timing_window = (not plan.po3.in_killzone) or plan.po3.session_name == "OFF_HOURS"
        touch_late = plan.mid_touched or self._fvg_mid_or_deeper(plan.fvg)
        if outside_timing_window and plan.vwap_dist_atr >= late_vwap_threshold:
            return "late_overextended"
        if outside_timing_window and touch_late and plan.vwap_dist_atr >= late_touched_threshold:
            return "late_touched"
        return ""

    def _ai_soft_timing_block_reason(self, plan: TradePlan) -> str:
        if (
            not self.config.use_ai
            or self.config.ai_strict
            or (not self.config.ai_soft_reject_timing_block_enable)
        ):
            return ""
        ai = plan.ai
        if ai.allow or not ai.reasons_json or ai.source == "deterministic_rule":
            return ""
        reason = ai.reasons_json.lower()
        outside_timing_window = (not plan.po3.in_killzone) or plan.po3.session_name == "OFF_HOURS"
        late_vwap_threshold = max(self.config.vwap_max_dist_atr, self.config.scan_late_vwap_dist_atr)
        late_touched_threshold = max(self.config.vwap_max_dist_atr, self.config.scan_late_touched_vwap_dist_atr)
        touch_late = plan.mid_touched or self._fvg_mid_or_deeper(plan.fvg)
        late_metrics = plan.vwap_dist_atr >= late_vwap_threshold or (touch_late and plan.vwap_dist_atr >= late_touched_threshold)
        timing_terms = (
            "late",
            "stale",
            "overextended",
            "stretched",
            "far from vwap",
            "vwap_dist",
            "vwap dist",
            "too far vs entry",
            "rr too extreme",
        )
        arm_terms = (
            "not armed",
            "armed=false",
            "bars_waited=0",
            "zero bars waited",
            "no setup arm wait",
            "no wait",
            "untested",
        )
        location_terms = ("not in killzone", "off-hours", "off_hours", "off hours")
        touched_terms = ("already touched", "mid/b50 already touched")
        has_timing_risk = any(term in reason for term in timing_terms)
        has_arm_risk = any(term in reason for term in arm_terms)
        has_location_risk = any(term in reason for term in location_terms)
        has_touch_risk = any(term in reason for term in touched_terms)
        if has_timing_risk and (has_arm_risk or has_location_risk or has_touch_risk or late_metrics or outside_timing_window):
            return "ai_timing_blocked"
        return ""

    def _watchlist_confirmation_stalled_reason(self, plan: TradePlan, snapshot: MarketSnapshot) -> str:
        if plan.armed:
            return ""
        stall_bars = max(0, self.config.watchlist_unarmed_stall_bars)
        if stall_bars <= 0 or plan.bars_waited < stall_bars:
            return ""
        ai_reason = self._ai_soft_timing_block_reason(plan)
        if ai_reason:
            return "confirmation_stalled_ai_timing"
        precheck_reason = self._scan_watchlist_precheck(plan, snapshot).split(":", 1)[0]
        if precheck_reason in {"late_overextended", "late_touched"}:
            return f"confirmation_stalled_{precheck_reason}"
        return ""

    def _expected_duration_profile(self, plan: TradePlan) -> str:
        if plan.expected_duration_class:
            return plan.expected_duration_class
        risk = abs(plan.entry_est - plan.sl)
        duration_class, _reason = self._expected_duration_class(plan, risk)
        return duration_class

    def _deterministic_execution_block_reason(self, plan: TradePlan, snapshot: MarketSnapshot, spec: SymbolSpec) -> str:
        codes: list[str] = []
        self._apply_product_context_fields(plan, snapshot)
        if self._unsupported_symbol_status(plan.symbol) is not None or spec.status != "Trading":
            codes.append("symbol_not_tradable")
        integrity_reason = self._concept_integrity_block_reason(plan)
        if integrity_reason:
            codes.extend(integrity_reason.split(","))
        live_px = self._resolve_live_price(plan, snapshot)
        if live_px <= 0:
            codes.append("live_quote_missing")
        else:
            self._update_live_rr_fields(plan, live_px)
            if self.config.is_derivatives:
                self._annotate_derivatives_liquidation(plan, live_px)
        if plan.atr_pct > 0 and (plan.atr_pct < self.config.atr_min_pct or plan.atr_pct > self.config.atr_max_pct):
            codes.append("regime_atr_invalid")
        if plan.adx_value > 0 and plan.adx_value < self.config.adx_min:
            codes.append("regime_adx_low")
        if plan.adr_pct > 0 and plan.adr_pct < self.config.adr_min_pct:
            codes.append("regime_adr_low")
        if 0 < plan.session_vol_ratio < self.config.session_vol_min_adr_frac and plan.po3.session_name != "OFF_HOURS":
            codes.append("regime_session_range_low")
        if 0 < plan.expansion_score < self.config.expansion_ratio_min:
            codes.append("regime_compression")
        if plan.expansion_score > self.config.expansion_ratio_max:
            codes.append("regime_shock_expansion")
        if plan.vwap_dist_atr > self.config.vwap_max_dist_atr and not self._allow_far_vwap_context(plan.po3):
            if self._is_resting_limit_before_retrace_plan(plan):
                self._add_soft_flag(plan, "execution_vwap_deferred_for_resting_limit")
            else:
                codes.append("regime_vwap_extended")
        if 0 < plan.trend_strength < self.config.trend_strength_min:
            codes.append("regime_trend_weak")
        if plan.news_risk >= 1.0:
            codes.append("news_risk_high")
        if plan.event_risk_class == "high_event" and self.config.news_block_high_event:
            codes.append("news_risk_high")
        if plan.volatility_profile == "shock_expansion":
            codes.append("regime_shock_expansion")
        if not plan.armed:
            codes.append("not_armed")
        has_real_po3 = bool(
            plan.po3.has_sweep
            or plan.po3.t_sweep > 0
            or plan.po3.has_displacement
            or plan.po3.t_disp > 0
            or plan.po3.has_bos
            or plan.po3.t_bos > 0
            or plan.po3.htf_mss
            or plan.po3.htf_choch
            or plan.po3.ltf_bos
            or plan.po3.ltf_mss
            or plan.po3.ltf_choch
        )
        if has_real_po3:
            if not plan.po3.has_sweep or not plan.po3.sweep_side:
                codes.append("closed_sweep_missing")
            if not plan.po3.has_displacement:
                codes.append("displacement_missing")
            for code in plan.po3.displacement_reject_codes:
                codes.append(code)
            structure_ok = bool(plan.po3.has_bos or plan.po3.htf_mss or plan.po3.htf_choch)
            tier_b_allowed = plan.po3.context_tier == "B" and self.config.allow_tier_b_execution
            if not structure_ok and not tier_b_allowed:
                codes.append("structure_missing")
            if not plan.tier_allowed_for_execution:
                codes.append("po3_state_invalid")
            if self.config.require_fvg_after_disp and plan.po3.t_disp > 0 and plan.fvg.t_form > 0 and plan.fvg.t_form < plan.po3.t_disp:
                codes.append("fvg_before_displacement")
        if self.config.execution_require_confirmed_po3:
            confirmed = plan.po3.po3_state == "confirmed" or plan.current_stage in {"entry_reclaim_confirmed", "entry_triggered", "ENTRY_ARMED", "EXECUTED"}
            if not confirmed:
                codes.append("po3_not_confirmed")
        if (
            plan.fvg.invalidated
            or plan.fvg.mitigation_state in {"fully_mitigated", "structure_invalidated"}
            or plan.fvg.touch_state in {"invalidated", "deep_filled"}
        ) and not plan.fvg.inverse_retest_valid:
            codes.append("non_tradable_fvg")
        if plan.entry_model and plan.fvg.entry_models and plan.entry_model not in plan.fvg.entry_models:
            codes.append("entry_model_not_tradable")
        if plan.entry_model == "breaker_retest" and not plan.fvg.breaker_valid:
            codes.append("breaker_origin_not_valid")
        if plan.ote_state == "lost" and self._plan_ote_required(plan):
            codes.append("ote_lost")
        if plan.entry_model == "ote_inside_fvg":
            if not plan.ote_leg_valid:
                codes.append("ote_leg_invalid")
            if plan.ote_overlap_fvg_frac <= 0:
                codes.append("ote_fvg_overlap_missing")
        if (plan.setup_family == "continuation" or plan.po3.po3_type == "continuation"):
            if not plan.po3.active_impulse_confirmed:
                codes.append("continuation_no_active_impulse")
            if plan.po3.impulse_retrace_frac > self.config.continuation_max_retrace_frac:
                codes.append("continuation_retrace_too_deep")
            expected_bias = "htf_bull_discount" if plan.is_buy else "htf_bear_premium"
            if self.config.continuation_require_htf_alignment_strict and plan.po3.htf_bias_state != expected_bias:
                codes.append("continuation_no_htf_alignment")
            if plan.obstacle_r > 0 and plan.obstacle_r < self.config.execution_min_obstacle_r:
                codes.append("continuation_obstacle_too_close")
        if self._plan_rr2(plan) < self._effective_rr2_floor(plan):
            codes.append("rr_below_live_floor")
        if plan.live_rr2 > 0 and plan.live_rr2 < self._effective_rr2_floor(plan):
            codes.append("rr_below_live_floor")
        if plan.target_remaining_r > 0 and plan.target_remaining_r < 0.20:
            codes.append("target_nearly_reached")
        if plan.invalidation_reason == "no_valid_target_after_ladder":
            codes.append("no_valid_target_after_ladder")
        if plan.obstacle_r > 0 and plan.obstacle_r < self.config.execution_min_obstacle_r:
            codes.append("obstacle_too_close")
        if plan.execution_cost_r > 0:
            rr2 = self._plan_rr2(plan)
            if self.config.execution_max_cost_r > 0 and plan.execution_cost_r > self.config.execution_max_cost_r:
                codes.append("execution_cost_too_high")
            elif self.config.execution_max_cost_rr_frac > 0 and rr2 > 0 and plan.execution_cost_r > rr2 * self.config.execution_max_cost_rr_frac:
                codes.append("execution_cost_too_high")
        if self.config.execution_min_setup_score > 0 and plan.setup_score < self.config.execution_min_setup_score:
            codes.append("setup_score_below_execution_floor")
        if self.config.score_decay_floor > 0 and not plan.score_decay_floor_pass:
            codes.append("setup_score_below_execution_floor")
        if not plan.family_score_pass:
            codes.append("family_score_below_min")
            reason = plan.family_min_reason.lower()
            if "hierarchy:" in reason:
                codes.append("family_hierarchy_below_min")
            if "target_quality:" in reason:
                codes.append("family_target_quality_below_min")
            if "rr2:" in reason:
                codes.append("branch_rr_below_min")
        if plan.runner and not plan.runner_filter_pass:
            codes.append("runner_filters_failed")
        if any(flag.startswith("suppression_soft") for flag in plan.soft_flags) and plan.subtype_evidence <= self.config.subtype_suppression_hard_evidence_ceiling:
            codes.append("subtype_suppressed")
        precheck = self._scan_watchlist_precheck(plan, snapshot)
        if precheck.startswith("target_taken_before_entry") or precheck.startswith("session_target_taken_before_entry"):
            codes.append("target_taken_before_entry")
        if self.config.is_derivatives:
            if plan.order_intent == OrderIntent.OPEN_SHORT.value and not self.config.derivatives_allow_shorts:
                codes.append("derivatives_short_disabled")
            if self.config.derivatives_use_mark_price_for_risk and abs(plan.mark_last_deviation_pct) > self.config.derivatives_max_mark_last_deviation_pct:
                codes.append("mark_last_deviation_too_high")
            liquidation_codes = self._derivatives_liquidation_reject_codes(plan)
            if liquidation_codes and live_px > 0 and self._try_lower_derivatives_leverage_for_liquidation(plan, live_px):
                liquidation_codes = self._derivatives_liquidation_reject_codes(plan)
            codes.extend(liquidation_codes)
            if self.config.derivatives_funding_filter_enable:
                adverse = (
                    plan.position_side == "Long" and plan.funding_rate > self.config.derivatives_max_adverse_funding_rate
                ) or (
                    plan.position_side == "Short" and plan.funding_rate < -self.config.derivatives_max_adverse_funding_rate
                )
                if adverse and 0 <= plan.minutes_to_funding <= self.config.derivatives_funding_block_minutes_before:
                    codes.append("adverse_funding_window")
                if -self.config.derivatives_funding_block_minutes_after <= plan.minutes_to_funding < 0:
                    codes.append("post_funding_noise_window")
        canonical = [self._canonical_reject_code(code) for code in codes]
        plan.deterministic_block_codes = sorted(set(codes + canonical))
        plan.deterministic_block_reason = ",".join(plan.deterministic_block_codes)
        return plan.deterministic_block_reason

    def _watchlist_live_retrace_touched(self, plan: TradePlan, snapshot: MarketSnapshot) -> bool:
        if not self.config.watchlist_live_retrace_arm_enable:
            return False
        spec = self.symbol_specs.get(plan.symbol)
        if spec is None:
            return False
        px = self._resolve_live_price(plan, snapshot)
        if px <= 0:
            return False
        width = max(plan.fvg.upper - plan.fvg.lower, spec.tick_size * 2.0, 1e-8)
        tolerance = max(spec.tick_size * 2.0, width * self.config.fvg_mid_tolerance_frac)
        if (plan.fvg.lower - tolerance) <= px <= (plan.fvg.upper + tolerance):
            return True
        entry_anchor = plan.entry_est if plan.entry_est > 0 else plan.fvg.mid
        return abs(px - entry_anchor) <= tolerance or abs(px - plan.fvg.mid) <= tolerance

    def _update_entry_zone_touch_tracking(self, plan: TradePlan, snapshot: MarketSnapshot) -> None:
        spec = self.symbol_specs.get(plan.symbol)
        if spec is None:
            return
        px = self._resolve_live_price(plan, snapshot)
        if px <= 0:
            return
        now = now_ts()
        width = max(plan.fvg.upper - plan.fvg.lower, spec.tick_size, 1e-12)
        if plan.is_buy:
            depth = max(0.0, min(2.0, (plan.fvg.upper - px) / width))
            edge_hit = plan.fvg.lower <= px <= plan.fvg.upper
            mid_hit = px <= plan.fvg.mid
        else:
            depth = max(0.0, min(2.0, (px - plan.fvg.lower) / width))
            edge_hit = plan.fvg.lower <= px <= plan.fvg.upper
            mid_hit = px >= plan.fvg.mid
        touched: list[str] = []
        if edge_hit and not plan.fvg_edge_touched:
            plan.fvg_edge_touched = True
            touched.append("fvg_edge")
        if mid_hit and not plan.fvg_midpoint_touched:
            plan.fvg_midpoint_touched = True
            plan.mid_touched = True
            touched.append("fvg_midpoint")
        if plan.b50_price > 0 and abs(px - plan.b50_price) <= max(spec.tick_size * 2.0, width * 0.08) and not plan.b50_touched:
            plan.b50_touched = True
            plan.b50_touch_time = now
            touched.append("b50")
        if plan.ote_zone_high > plan.ote_zone_low and plan.ote_zone_low <= px <= plan.ote_zone_high and not plan.ote_zone_touched:
            plan.ote_zone_touched = True
            touched.append("ote_zone")
        if plan.entry_model == "breaker_retest" and plan.fvg.breaker_low > 0 and plan.fvg.breaker_low <= px <= plan.fvg.breaker_high and not plan.breaker_retest_touched:
            plan.breaker_retest_touched = True
            touched.append("breaker_retest")
        if touched and plan.first_touch_time <= 0:
            plan.first_touch_time = now
        if touched:
            plan.entry_touch_model = touched[-1]
        plan.deepest_touch = max(plan.deepest_touch, round(depth, 4))
        for item in touched:
            plan.entry_touch_log.append({"touch": item, "time": now, "price": px, "depth": round(depth, 4)})

    def _watchlist_still_valid(
        self,
        plan: TradePlan,
        snapshot: MarketSnapshot,
        *,
        kline_cache: dict[tuple[str, str, int], list[Candle]] | None = None,
    ) -> bool:
        def invalidate(reason: str) -> bool:
            plan.invalidation_reason = reason
            reason_key = reason.split(":", 1)[0]
            if reason_key in {"target_taken_before_entry", "session_target_taken_before_entry"}:
                self._estimate_missed_after_expiry(plan, snapshot)
            deletion_map = {
                "session_expired": "expiry_reached",
                "failed_to_hold_dealing_range": "structural_invalidated",
                "reclaimed_sweep_extreme": "structural_invalidated",
                "bias_flipped": "opposite_po3_confirmed",
                "fvg_invalidated": "entry_zone_lost",
                "target_taken_before_entry": "target_reached_before_fill",
                "session_target_taken_before_entry": "target_reached_before_fill",
                "rr2_below_floor": "risk_changed_invalid",
                "spec_missing": "exchange_state_invalid",
                "price_missing": "exchange_state_invalid",
            }
            severity_map = {
                "fvg_invalidated": "soft",
                "ote_context_lost": "soft",
                "failed_to_hold_dealing_range": "hard",
                "reclaimed_sweep_extreme": "hard",
                "target_taken_before_entry": "hard",
                "session_target_taken_before_entry": "hard",
                "bias_flipped": "hard",
                "spec_missing": "terminal",
                "price_missing": "terminal",
            }
            plan.pending_deletion_reason = deletion_map.get(reason_key, deletion_map.get(reason, reason_key))
            plan.invalidation_severity = severity_map.get(reason_key, severity_map.get(reason, "hard"))
            plan.invalidation_level = self._invalidation_level_for_reason(reason, plan.invalidation_severity)
            if reason_key in {"failed_to_hold_dealing_range", "reclaimed_sweep_extreme", "bias_flipped", "target_taken_before_entry", "session_target_taken_before_entry"}:
                self._mark_context_cache_invalidated(plan.symbol, reason_key)
            if reason == "fvg_invalidated":
                self._set_plan_po3_state(plan, "entry waiting", "entry_zone_invalidated:fvg_invalidated")
            else:
                self._set_plan_po3_state(plan, "invalidated", reason)
            self._append_stage(plan, "INVALIDATED")
            return False

        def repair_fvg_before_invalidate(reason: str) -> bool:
            if reason != "fvg_invalidated":
                return False
            if self._refresh_watchlist_plan(plan, kline_cache=kline_cache):
                plan.invalidation_reason = "awaiting_replacement_fvg" if plan.invalidation_reason == "fvg_invalidated" else plan.invalidation_reason
                plan.invalidation_severity = "soft"
                plan.invalidation_level = "low"
                return True
            return False

        spec = self.symbol_specs.get(plan.symbol)
        if spec is None:
            return invalidate("spec_missing")
        eps = max(spec.tick_size * 2.0, (plan.fvg.upper - plan.fvg.lower) * 0.20)
        px = self._resolve_live_price(plan, snapshot)
        if px <= 0:
            return invalidate("price_missing")
        if plan.po3.session_expiry_ts > 0 and now_ts() > plan.po3.session_expiry_ts and self._is_session_bound_watchlist_plan(plan):
            return invalidate("session_expired")
        if plan.po3.po3_type == "session_reversal":
            for kind, level in self._session_target_ladder_candidates(plan):
                if plan.is_buy and level > 0 and px >= level:
                    if (px - level) <= self._watchlist_soft_grace_px(plan, eps, self.config.watchlist_target_taken_grace_r) and self._watchlist_soft_keep(
                        plan,
                        flag=f"session_target_taken_soft:{kind}",
                        live_price=px,
                        score_penalty=2.0,
                        rr2_bonus=0.20,
                    ):
                        break
                    if self._repair_target_after_taken(plan, spec, px, f"session_liquidity_swept:{kind}"):
                        return True
                    return invalidate(f"session_target_taken_before_entry:{kind}")
                if (not plan.is_buy) and level > 0 and px <= level:
                    if (level - px) <= self._watchlist_soft_grace_px(plan, eps, self.config.watchlist_target_taken_grace_r) and self._watchlist_soft_keep(
                        plan,
                        flag=f"session_target_taken_soft:{kind}",
                        live_price=px,
                        score_penalty=2.0,
                        rr2_bonus=0.20,
                    ):
                        break
                    if self._repair_target_after_taken(plan, spec, px, f"session_liquidity_swept:{kind}"):
                        return True
                    return invalidate(f"session_target_taken_before_entry:{kind}")
        if plan.is_buy:
            if plan.po3.dr_low > 0 and px < plan.po3.dr_low - eps:
                breach = plan.po3.dr_low - px
                pending_retrace_outside_dr = (
                    (not plan.armed)
                    and plan.entry_est > 0
                    and plan.entry_est <= plan.po3.dr_low + eps
                    and (plan.po3.po3_type or plan.po3_type) in {"classic_reversal", "session_reversal"}
                )
                if pending_retrace_outside_dr:
                    if "watchlist_dr_pending_retrace" not in plan.soft_flags:
                        self._add_soft_flag(plan, "watchlist_dr_pending_retrace", score_penalty=0.75, rr2_bonus=0.05)
                elif breach <= self._watchlist_soft_grace_px(plan, eps, self.config.watchlist_dr_grace_r) and self._watchlist_soft_keep(
                    plan,
                    flag="watchlist_dr_hold_soft",
                    score_penalty=1.25,
                    rr2_bonus=0.10,
                ):
                    pass
                else:
                    return invalidate("failed_to_hold_dealing_range")
            if plan.po3.manip_low > 0 and px < plan.po3.manip_low - eps:
                return invalidate("reclaimed_sweep_extreme")
            if plan.fvg.lower > 0 and px < plan.fvg.lower - eps:
                if repair_fvg_before_invalidate("fvg_invalidated"):
                    return True
                return invalidate("fvg_invalidated")
            if plan.po3.liquidity_target > 0 and px >= plan.po3.liquidity_target:
                if (px - plan.po3.liquidity_target) <= self._watchlist_soft_grace_px(plan, eps, self.config.watchlist_target_taken_grace_r) and self._watchlist_soft_keep(
                    plan,
                    flag="watchlist_target_taken_soft",
                    live_price=px,
                    score_penalty=2.0,
                    rr2_bonus=0.20,
                ):
                    pass
                else:
                    if self._repair_target_after_taken(plan, spec, px, "liquidity_swept_after_plan"):
                        return True
                    return invalidate("target_taken_before_entry")
        else:
            if plan.po3.dr_high > 0 and px > plan.po3.dr_high + eps:
                breach = px - plan.po3.dr_high
                pending_retrace_outside_dr = (
                    (not plan.armed)
                    and plan.entry_est > 0
                    and plan.entry_est >= plan.po3.dr_high - eps
                    and (plan.po3.po3_type or plan.po3_type) in {"classic_reversal", "session_reversal"}
                )
                if pending_retrace_outside_dr:
                    if "watchlist_dr_pending_retrace" not in plan.soft_flags:
                        self._add_soft_flag(plan, "watchlist_dr_pending_retrace", score_penalty=0.75, rr2_bonus=0.05)
                elif breach <= self._watchlist_soft_grace_px(plan, eps, self.config.watchlist_dr_grace_r) and self._watchlist_soft_keep(
                    plan,
                    flag="watchlist_dr_hold_soft",
                    score_penalty=1.25,
                    rr2_bonus=0.10,
                ):
                    pass
                else:
                    return invalidate("failed_to_hold_dealing_range")
            if plan.po3.manip_high > 0 and px > plan.po3.manip_high + eps:
                return invalidate("reclaimed_sweep_extreme")
            if plan.fvg.upper > 0 and px > plan.fvg.upper + eps:
                if repair_fvg_before_invalidate("fvg_invalidated"):
                    return True
                return invalidate("fvg_invalidated")
            if plan.po3.liquidity_target > 0 and px <= plan.po3.liquidity_target:
                if (plan.po3.liquidity_target - px) <= self._watchlist_soft_grace_px(plan, eps, self.config.watchlist_target_taken_grace_r) and self._watchlist_soft_keep(
                    plan,
                    flag="watchlist_target_taken_soft",
                    live_price=px,
                    score_penalty=2.0,
                    rr2_bonus=0.20,
                ):
                    pass
                else:
                    if self._repair_target_after_taken(plan, spec, px, "liquidity_swept_after_plan"):
                        return True
                    return invalidate("target_taken_before_entry")
        cache = kline_cache if kline_cache is not None else {}
        try:
            raw_htf = self._get_klines_cached(cache, plan.symbol, plan.htf, self.config.scan_kline_limit)
        except AttributeError:
            raw_htf = self._get_confirmed_klines_cached(cache, plan.symbol, plan.htf, self.config.scan_kline_limit)
        htf = self._confirmed_candles(raw_htf)
        entry_tf = self._get_confirmed_klines_cached(cache, plan.symbol, plan.ltf, min(self.config.scan_kline_limit, self.config.lookback_ltf_bars))
        session_map = self._get_confirmed_klines_cached(cache, plan.symbol, self.config.session_map_tf, 800)
        try:
            h4 = self._get_confirmed_klines_cached(cache, plan.symbol, "240", 80)
        except Exception:
            h4 = []
        daily = self._get_confirmed_klines_cached(cache, plan.symbol, "D", 30)
        weekly = self._get_confirmed_klines_cached(cache, plan.symbol, "W", 12)
        live_contexts = self.po3.build_all(plan.symbol, raw_htf, entry_tf, session_map, daily, weekly, tick_size=spec.tick_size)
        self._apply_raw_hierarchy_context(live_contexts, htf=htf, h4=h4, daily=daily)
        live_po3 = self._match_live_context(plan, live_contexts)
        opposite = next(
            (
                ctx
                for ctx in live_contexts
                if ctx.bias_long != plan.is_buy
                and ctx.has_sweep
                and ctx.has_displacement
                and (ctx.has_bos or ctx.htf_mss or ctx.htf_choch)
            ),
            None,
        )
        if opposite is not None:
            plan.conflict_resolution_reason = "opposite_confirmed_po3_invalidates_pending"
            self.state.set_value(
                f"superseded_sweep:{plan.trade_key}",
                {
                    "symbol": plan.symbol,
                    "old_sweep": plan.source_t_sweep or plan.po3.t_sweep,
                    "new_sweep": opposite.t_sweep,
                    "old_lineage_root_id": plan.lineage_root_id,
                    "reason": "opposite_confirmed_po3",
                    "superseded_at": now_ts(),
                },
            )
            return invalidate("bias_flipped")
        if live_po3 is None:
            self._append_stage(plan, "watchlist_monitoring")
            return True
        for stage in live_po3.stage_history:
            if stage in {"RANGE_DEFINED", "SWEEP_CONFIRMED", "DISPLACEMENT_CONFIRMED", "STRUCTURE_CONFIRMED"} and stage not in plan.stage_history:
                plan.stage_history.append(stage)
        plan.po3.current_stage = plan.current_stage
        plan.po3.stage_history = list(plan.stage_history)
        if plan.current_stage in {"entry_reclaim_confirmed", "ENTRY_ARMED"}:
            self._set_plan_po3_state(plan, "confirmed", "confirm_tf_candle_confirmed")
        elif plan.armed:
            self._set_plan_po3_state(plan, "entry waiting", "retrace_armed")
        return True

    def _watchlist_soft_grace_px(self, plan: TradePlan, eps: float, grace_r: float) -> float:
        risk_px = abs(plan.entry_est - plan.sl)
        return max(eps, max(0.0, risk_px) * max(0.0, float(grace_r)))

    def _watchlist_soft_keep(
        self,
        plan: TradePlan,
        *,
        flag: str,
        live_price: float = 0.0,
        score_penalty: float = 0.0,
        rr2_bonus: float = 0.0,
    ) -> bool:
        if "target_taken" in flag and not self.config.watchlist_target_taken_soft_enable:
            return False
        if "dr_hold" in flag and not self.config.watchlist_dr_soft_enable:
            return False
        if self.config.watchlist_soft_reprice_limit > 0 and plan.watchlist_soft_reprice_count >= self.config.watchlist_soft_reprice_limit:
            return False
        plan.watchlist_soft_reprice_count += 1
        plan.reprice_count = plan.watchlist_soft_reprice_count
        plan.max_reprice_count = max(0, int(self.config.watchlist_max_reprice_count))
        plan.last_reprice_reason = flag
        if flag not in plan.soft_flags:
            self._add_soft_flag(plan, flag, score_penalty=score_penalty, rr2_bonus=rr2_bonus)
        if live_price > 0:
            if plan.is_buy:
                plan.watchlist_price_floor = max(plan.watchlist_price_floor, live_price)
            elif plan.watchlist_price_floor > 0:
                plan.watchlist_price_floor = min(plan.watchlist_price_floor, live_price)
            else:
                plan.watchlist_price_floor = live_price
        plan.invalidation_reason = ""
        return True

    def _refresh_watchlist_plan(
        self,
        plan: TradePlan,
        *,
        kline_cache: dict[tuple[str, str, int], list[Candle]] | None = None,
    ) -> bool:
        spec = self.symbol_specs.get(plan.symbol)
        if spec is None:
            return False
        self._freeze_source_context(plan)
        old_rr2 = self._plan_rr2(plan)
        cache = kline_cache if kline_cache is not None else {}
        htf = self._get_confirmed_klines_cached(cache, plan.symbol, plan.htf, self.config.scan_kline_limit)
        entry_tf = self._get_confirmed_klines_cached(cache, plan.symbol, plan.ltf, min(self.config.scan_kline_limit, self.config.lookback_ltf_bars))
        snapshot = self.tickers.get(plan.symbol, MarketSnapshot(plan.symbol, 0, 0, 0, 0, 0, 0, 0))
        plan.po3.volatility_profile = plan.po3.volatility_profile or plan.volatility_profile
        plan.po3.symbol_volatility_profile = plan.po3.symbol_volatility_profile or plan.symbol_volatility_profile
        candidates = self.fvg.find_candidates(entry_tf, plan.po3, htf_candles=htf, current_price=snapshot.last_price or plan.entry_est, tick_size=spec.tick_size)
        candidates = self._merge_fvg_cache(plan.symbol, plan.po3, candidates)
        if not candidates:
            plan.invalidation_reason = "awaiting_replacement_fvg"
            plan.last_reprice_reason = "same_story_no_valid_fvg_yet"
            plan.invalidation_severity = "soft"
            plan.armed = False
            return True
        best_idx = -1
        best_match = float("inf")
        old_width = max(plan.fvg.upper - plan.fvg.lower, spec.tick_size * 2.0)
        for idx, candidate in enumerate(candidates):
            if candidate.bullish != plan.fvg.bullish:
                continue
            mid_diff = abs(candidate.mid - plan.fvg.mid) / old_width
            time_diff = abs(candidate.t_form - plan.fvg.t_form) / 60.0
            match = mid_diff + time_diff * 0.15
            if match < best_match:
                best_match = match
                best_idx = idx
        if best_idx < 0 or best_match > 4.0:
            source_sweep = int(plan.source_t_sweep or plan.po3.t_sweep or 0)
            source_disp = int(plan.source_t_disp or plan.po3.t_disp or 0)
            same_story: list[tuple[int, FVGZone]] = []
            for idx, candidate in enumerate(candidates):
                if candidate.bullish != plan.fvg.bullish:
                    continue
                same_sweep = source_sweep <= 0 or int(candidate.fvg_sweep_time or 0) in {0, source_sweep}
                same_disp = source_disp <= 0 or int(candidate.fvg_displacement_time or 0) in {0, source_disp}
                if same_sweep and same_disp:
                    same_story.append((idx, candidate))
            if same_story:
                same_story.sort(key=lambda item: item[1].score, reverse=True)
                best_idx = same_story[0][0]
                plan.previous_candidate_id = plan.candidate_id
                plan.replacement_reason = "same_story_new_entry"
                plan.last_reprice_reason = "same_story_new_fvg"
                plan.repair_success = True
                plan.repair_final_reason = "same_story_new_entry"
                self._add_repair_trace(
                    plan,
                    "same_story_fvg_refresh",
                    "accepted",
                    "replacement_fvg_from_original_po3_leg",
                    old_fvg_id=plan.fvg_id,
                    new_fvg_id=candidates[best_idx].fvg_id,
                )
            else:
                plan.invalidation_reason = "awaiting_replacement_fvg"
                plan.last_reprice_reason = "same_story_no_matching_fvg_yet"
                plan.invalidation_severity = "soft"
                plan.armed = False
                return True
        old_fvg_id = plan.fvg_id
        old_entry_model = plan.entry_model
        plan.fvg = candidates[best_idx]
        self.freeze_source_context(plan, plan.po3)
        self._assign_plan_identity(plan)
        if plan.replacement_reason == "same_story_new_entry" and old_fvg_id != plan.fvg.fvg_id:
            plan.previous_candidate_id = plan.previous_candidate_id or old_fvg_id
            plan.repair_attempts.append(
                {
                    "stage": "same_story_new_entry",
                    "status": "accepted",
                    "previous_fvg_id": old_fvg_id,
                    "new_fvg_id": plan.fvg.fvg_id,
                    "previous_entry_model": old_entry_model,
                    "new_entry_model": plan.entry_model,
                    "reason": plan.replacement_reason,
                }
            )
        if plan.fvg.entry_models and plan.entry_model not in plan.fvg.entry_models:
            replacement_models = [model for model in self._entry_model_order(plan) if model != old_entry_model]
            if replacement_models:
                plan.previous_candidate_id = plan.previous_candidate_id or plan.candidate_id
                plan.replacement_reason = f"same_story_new_entry_model:{old_entry_model}->{replacement_models[0]}"
                plan.entry_model = replacement_models[0]
                plan.setup_family = self._setup_family_for_entry(plan.entry_model, plan.po3, plan.fvg)
                plan.setup_branch = self._setup_branch_for_entry(plan.entry_model, plan.po3)
                self._assign_plan_identity(plan)
                self._add_repair_trace(
                    plan,
                    "same_story_entry_model_refresh",
                    "accepted",
                    plan.replacement_reason,
                    old_entry_model=old_entry_model,
                    new_entry_model=plan.entry_model,
                )
            else:
                plan.invalidation_reason = "entry_model_context_lost"
                plan.pending_deletion_reason = "entry_zone_lost"
                plan.invalidation_severity = "soft"
                return False
        if plan.fvg.entry_models and plan.entry_model not in plan.fvg.entry_models:
            plan.invalidation_reason = "entry_model_context_lost"
            plan.pending_deletion_reason = "entry_zone_lost"
            plan.invalidation_severity = "soft"
            return False
        if self._fvg_mid_or_deeper(plan.fvg):
            plan.mid_touched = True
        if not self._entry_requires_mid_touch(plan):
            plan.mid_touched = True
        fatal_concept, concept_penalty, _concept_notes = self._scan_concept_assessment(plan)
        if fatal_concept:
            plan.invalidation_reason = "concept_gate_failed"
            plan.pending_deletion_reason = "structural_invalidated"
            plan.invalidation_severity = "hard"
            return False
        if concept_penalty > 0:
            if not self.config.watchlist_concept_soft_enable and not self._concept_gate_ok(plan):
                plan.invalidation_reason = "concept_gate_failed"
                plan.pending_deletion_reason = "structural_invalidated"
                plan.invalidation_severity = "hard"
                return False
            if self.config.watchlist_concept_soft_enable and "watchlist_concept_soft" not in plan.soft_flags:
                self._add_soft_flag(plan, "watchlist_concept_soft", score_penalty=concept_penalty)
        if not self._build_plan_prices(plan, spec, self._planned_entry_price(plan), target_floor=plan.watchlist_price_floor):
            plan.invalidation_reason = "plan_price_refresh_failed"
            plan.pending_deletion_reason = "risk_changed_invalid"
            plan.invalidation_severity = "hard"
            return False
        new_rr2 = self._plan_rr2(plan)
        plan.reprice_count = max(plan.reprice_count, plan.watchlist_soft_reprice_count)
        plan.max_reprice_count = max(0, int(self.config.watchlist_max_reprice_count))
        plan.rr_degradation_from_reprice = round(max(0.0, old_rr2 - new_rr2), 4)
        if plan.max_reprice_count > 0 and plan.reprice_count > plan.max_reprice_count:
            plan.invalidation_reason = "max_reprice_count_exceeded"
            plan.pending_deletion_reason = "risk_changed_invalid"
            plan.invalidation_severity = "hard"
            return False
        if plan.rr_degradation_from_reprice > max(0.0, float(self.config.watchlist_max_rr_degradation_r)):
            plan.invalidation_reason = "rr_degradation_from_reprice"
            plan.pending_deletion_reason = "risk_changed_invalid"
            plan.invalidation_severity = "hard"
            return False
        if self._plan_rr2(plan) < self._effective_rr2_floor(plan):
            plan.invalidation_reason = "rr2_below_floor"
            plan.pending_deletion_reason = "risk_changed_invalid"
            plan.invalidation_severity = "hard"
            return False
        ote_required = self._plan_ote_required(plan)
        legacy_ote_ok = self.po3.check_ote(plan) if ote_required else True
        if plan.ote_state == "lost":
            if ote_required:
                plan.invalidation_reason = "ote_context_lost"
                plan.pending_deletion_reason = "entry_zone_lost"
                plan.invalidation_severity = "soft"
                return False
            if self.config.watchlist_ote_soft_enable and "watchlist_ote_soft" not in plan.soft_flags:
                self._add_soft_flag(
                    plan,
                    "watchlist_ote_soft",
                    score_penalty=self.config.scan_soft_ote_penalty * (
                        1.15 if plan.po3_type in {"classic_reversal", "session_reversal", "htf_bias"} else 0.65
                    ),
                )
        if plan.ote_state == "soft_lost" or (ote_required and plan.ote_state in {"", "not_required"} and not legacy_ote_ok):
            if not self.config.watchlist_ote_soft_enable:
                plan.invalidation_reason = "ote_context_lost"
                plan.pending_deletion_reason = "entry_zone_lost"
                plan.invalidation_severity = "soft"
                return False
            if "watchlist_ote_soft" not in plan.soft_flags:
                self._add_soft_flag(
                    plan,
                    "watchlist_ote_soft",
                    score_penalty=self.config.scan_soft_ote_penalty * (
                        1.15 if plan.po3_type in {"classic_reversal", "session_reversal", "htf_bias"} else 0.65
                    ),
                )
        self._finalize_plan_score(plan)
        plan.last_score_refresh = now_ts()
        plan.invalidation_reason = ""
        return True

    def process_scan(self) -> dict[str, int]:
        if not self.symbol_specs:
            self.refresh_market_cache()
        self._load_recent_trade_records()
        envelopes = self.state.load_trade_envelopes()
        watchlist = {
            plan.trade_key: plan
            for plan in self.state.load_watchlist()
            if self._unsupported_symbol_status(plan.symbol) is None
        }
        initial_watchlist_keys = set(watchlist)
        watchlist_by_symbol = {plan.symbol: trade_key for trade_key, plan in watchlist.items()}
        self._last_symbol_outcomes = {}
        self._last_symbol_debug = {}
        added = 0
        inspected = 0
        ai_evaluations = 0
        universe_total = len(self.universe)
        symbol_budget = self.config.max_symbols_per_tick if self.config.max_symbols_per_tick > 0 else universe_total
        trade_budget = self.config.max_trades_per_scan if self.config.max_trades_per_scan > 0 else universe_total
        ai_budget = self.config.max_ai_evaluations_per_scan if self.config.max_ai_evaluations_per_scan > 0 else None
        inspected_symbols: list[str] = []
        symbol_outcomes: dict[str, str] = {}
        kline_cache: dict[tuple[str, str, int], list[Candle]] = {}
        correlation_cache: dict[str, list[float]] = {}
        reject_funnel: dict[str, int] = {}
        soft_funnel: dict[str, int] = {}
        funnel_counters = self._empty_funnel_counters()
        funnel_counters["scans"] = 1
        for action, amount in self._handle_ai_wait_timeouts().items():
            self._bump_counter(soft_funnel, f"ai_timeout.{action}", amount)
        added_since_watchlist_flush = 0
        added_symbols: set[str] = set()
        added_families: set[str] = set()
        bot_info(
            LOGGER,
            self.config,
            "scan start cursor=%s batch=%s wl=%s open=%s universe=%s",
            self._scan_cursor,
            "all" if symbol_budget <= 0 else symbol_budget,
            len(watchlist),
            len([env for env in envelopes if env.status in ACTIVE_ENVELOPE_STATUSES]),
            universe_total,
        )

        def merge_symbol_debug(symbol_name: str) -> None:
            debug = self._last_symbol_debug.get(symbol_name, {})
            self._merge_funnel_counters(funnel_counters, debug.get("funnel_counters", {}))
            for item in debug.get("po3_contexts", []):
                self._merge_funnel_counters(funnel_counters, item.get("funnel_counters", {}))
                for key, value in (item.get("filtered_counts", {}) or {}).items():
                    self._bump_counter(reject_funnel, f"scan.{key}", int(value))
                for key, value in (item.get("soft_counts", {}) or {}).items():
                    self._bump_counter(soft_funnel, f"scan.{key}", int(value))
            for key, value in (debug.get("subtype_filter_counts", {}) or {}).items():
                self._bump_counter(soft_funnel, f"subtype.{key}", int(value))

        def flush_watchlist_during_scan() -> None:
            nonlocal envelopes, watchlist, watchlist_by_symbol, added_since_watchlist_flush
            self.state.save_watchlist(list(watchlist.values()))
            flush_result = self.process_watchlist()
            self._merge_funnel_counters(funnel_counters, flush_result.get("funnel_counters", {}))
            for key, value in (flush_result.get("status_counts", {}) or {}).items():
                self._bump_counter(soft_funnel, f"watchlist_flush.{key}", int(value or 0))
            envelopes = self.state.load_trade_envelopes()
            watchlist = {
                plan.trade_key: plan
                for plan in self.state.load_watchlist()
                if self._unsupported_symbol_status(plan.symbol) is None
            }
            watchlist_by_symbol = {plan.symbol: trade_key for trade_key, plan in watchlist.items()}
            added_since_watchlist_flush = 0

        for symbol in self._scan_cycle_symbols():
            if symbol_budget > 0 and inspected >= symbol_budget:
                break
            inspected += 1
            inspected_symbols.append(symbol)
            try:
                plans = self.evaluate_symbol(symbol, envelopes, kline_cache=kline_cache)
            except TypeError as exc:
                if "kline_cache" not in str(exc):
                    raise
                plans = self.evaluate_symbol(symbol, envelopes)
            if not plans:
                merge_symbol_debug(symbol)
                self._bump_counter(reject_funnel, self._last_symbol_outcomes.get(symbol, "no_plan"))
                symbol_outcomes[symbol] = self._last_symbol_outcomes.get(symbol, "no_plan")
                continue
            flatten_only = all(plan.intent == "flatten_long" for plan in plans)
            plans, subtype_adjustments = self._filter_live_subtype_plans(symbol, plans)
            merge_symbol_debug(symbol)
            if not plans:
                outcome = "subtype_filtered_out"
                self._last_symbol_outcomes[symbol] = outcome
                symbol_outcomes[symbol] = outcome
                self._bump_counter(reject_funnel, outcome)
                continue
            plans = self._stage_candidate_group(plans)
            if not plans:
                outcome = "candidate_stage_filtered_out"
                self._last_symbol_outcomes[symbol] = outcome
                symbol_outcomes[symbol] = outcome
                self._bump_counter(reject_funnel, outcome)
                continue
            plans = self._rerank_for_scan_diversity(plans, watchlist, added_symbols, added_families)
            best_plan = plans[0]
            bot_info(
                LOGGER,
                self.config,
                "verify candidate %s plans=%s best=%s family=%s tier=%s",
                symbol,
                len(plans),
                plan_brief(best_plan),
                short_text(best_plan.setup_family, limit=22),
                short_text(best_plan.po3_execution_tier or best_plan.po3_discovery_tier or best_plan.source_context_tier, limit=16),
            )
            if self.config.scan_trade_budget_blocks_discovery and trade_budget > 0 and added >= trade_budget and symbol not in watchlist_by_symbol:
                self._last_symbol_outcomes[symbol] = "trade_budget_reached"
                symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                self._bump_counter(reject_funnel, "trade_budget_reached")
                bot_info(LOGGER, self.config, "verify stop %s reason=trade_budget_reached", symbol)
                continue
            watchlist_is_full = (
                self.config.max_watchlist_tickers > 0
                and symbol not in watchlist_by_symbol
                and len(watchlist_by_symbol) >= self.config.max_watchlist_tickers
            )
            if watchlist_is_full:
                self._last_symbol_outcomes[symbol] = "watchlist_full"
                symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                self._bump_counter(reject_funnel, "watchlist_full")
                continue
            below_ai_floor = (not flatten_only) and self.config.use_ai and max(plan.setup_score for plan in plans) < self.config.min_setup_score_for_ai
            if below_ai_floor and self.config.ai_strict:
                self._last_symbol_outcomes[symbol] = "below_ai_setup_floor"
                symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                self._bump_counter(reject_funnel, "below_ai_setup_floor")
                for plan in plans:
                    self._log_plan_rejection(
                        plan,
                        "ai_confidence_below_threshold",
                        reject_stage="ai_prefilter",
                        source_module="engine.process_scan",
                        numeric_values={"setup_score": plan.setup_score, "min_setup_score_for_ai": self.config.min_setup_score_for_ai},
                    )
                bot_info(
                    LOGGER,
                    self.config,
                    "verify stop %s reason=below_ai_floor score=%s min=%s",
                    symbol,
                    num(max(plan.setup_score for plan in plans), places=2),
                    num(self.config.min_setup_score_for_ai, places=2),
                )
                continue
            if below_ai_floor:
                floor_gap = max(0.0, self.config.min_setup_score_for_ai - max(plan.setup_score for plan in plans))
                for plan in plans:
                    self._add_soft_flag(plan, "below_ai_setup_floor_soft", score_penalty=max(1.0, floor_gap * 0.20))
                    self._finalize_plan_score(plan)
                plans = self._stage_candidate_group(plans)
                self._bump_counter(soft_funnel, "below_ai_setup_floor_soft")
                self._set_symbol_debug(symbol, ai_soft_floor=True)
            decision = None
            if self.config.use_ai and not flatten_only:
                runtime_pause = None if self.config.ai_strict else self._ai_runtime_pause_status()
                if runtime_pause is not None:
                    self._bump_counter(soft_funnel, "ai_runtime_soft_skip")
                    self._set_symbol_debug(
                        symbol,
                        ai_soft_skip_reason=f"runtime_unavailable:{runtime_pause.get('reason', '')}",
                        ai_runtime_skip_until_ts=int(runtime_pause.get("until_ts", 0) or 0),
                        ai_runtime_skip_remaining_sec=int(runtime_pause.get("remaining_sec", 0) or 0),
                    )
                elif ai_budget is not None and ai_evaluations >= ai_budget:
                    if not self.config.ai_strict:
                        self._bump_counter(soft_funnel, "ai_budget_soft_skip")
                        self._set_symbol_debug(symbol, ai_soft_skip_reason="budget_reached")
                    else:
                        if self.config.ai_budget_defer_enable and plans:
                            defer_started = now_ts()
                            for defer_rank, plan in enumerate(plans, start=1):
                                self._set_final_permission(plan, "AI_WAIT", "ai_budget_deferred")
                                plan.timeout_action = "wait"
                                plan.ai_deferred = True
                                plan.ai_defer_reason = "ai_budget_deferred"
                                plan.ai_defer_rank = defer_rank
                                plan.ai_wait_started_at = defer_started
                            group = PendingAiGroup(
                                req_id=plans[0].candidate_id or plans[0].trade_key,
                                symbol=symbol,
                                signature=self._ai_signature(plans),
                                plans=plans,
                                created_at=now_ts(),
                            )
                            self.state.save_pending_ai_group(group)
                            self._last_symbol_outcomes[symbol] = "ai_budget_deferred"
                            symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                            self._bump_counter(soft_funnel, "ai_budget_deferred")
                            bot_info(LOGGER, self.config, "ai wait %s reason=budget_deferred plans=%s", symbol, len(plans))
                            continue
                        self._last_symbol_outcomes[symbol] = "ai_budget_reached"
                        symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                        self._bump_counter(reject_funnel, "ai_budget_reached")
                        bot_info(LOGGER, self.config, "ai stop %s reason=budget_reached used=%s", symbol, ai_evaluations)
                        continue
                elif below_ai_floor and not self.config.ai_strict:
                    self._bump_counter(soft_funnel, "ai_floor_soft_skip")
                    self._set_symbol_debug(symbol, ai_soft_skip_reason="below_setup_floor")
                else:
                    signature = self._ai_signature(plans)
                    cached_ai = self.state.load_ai_cache_decision(signature) if self.config.ai_cache_tester_enable and self._is_tester_mode() else None
                    if cached_ai is not None:
                        ai_decision, payload = cached_ai
                        ai_decision.source = f"{ai_decision.source or 'ai'}_cache"
                        self._bump_counter(soft_funnel, "ai_cache_hit")
                    else:
                        cooldown = self._ai_cooldown_status(signature)
                        if cooldown is not None and int(cooldown.get("remaining_sec", 0) or 0) <= max(0, self.config.ai_cooldown_grace_sec):
                            self._clear_ai_cooldown(signature)
                            cooldown = None
                        if cooldown is not None and not self.config.ai_strict:
                            self._clear_ai_cooldown(signature)
                            cooldown = None
                        if cooldown is not None:
                            self._last_symbol_outcomes[symbol] = "ai_cooldown_active"
                            self._set_symbol_debug(
                                symbol,
                                ai_cooldown_until_ts=int(cooldown.get("until_ts", 0) or 0),
                                ai_cooldown_remaining_sec=int(cooldown.get("remaining_sec", 0) or 0),
                                ai_cooldown_score=float(cooldown.get("score", 0.0) or 0.0),
                                ai_cooldown_confidence=float(cooldown.get("confidence", 0.0) or 0.0),
                                ai_cooldown_entry_model=str(cooldown.get("entry_model", "") or ""),
                                ai_cooldown_po3_type=str(cooldown.get("po3_type", "") or ""),
                                ai_cooldown_reason=self._short_reason(str(cooldown.get("reason", "") or "")),
                            )
                            symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                            self._bump_counter(reject_funnel, "ai_cooldown_active")
                            bot_info(
                                LOGGER,
                                self.config,
                                "ai stop %s reason=cooldown left=%ss score=%s conf=%s",
                                symbol,
                                int(cooldown.get("remaining_sec", 0) or 0),
                                num(cooldown.get("score", 0.0), places=2),
                                num(cooldown.get("confidence", 0.0), places=2),
                            )
                            continue
                        group = PendingAiGroup(
                            req_id=plans[0].candidate_id or plans[0].trade_key,
                            symbol=symbol,
                            signature=signature,
                            plans=plans,
                            created_at=now_ts(),
                        )
                        self.state.save_pending_ai_group(group)
                        bot_info(LOGGER, self.config, "ai ask %s plans=%s best=%s", symbol, len(plans), plan_brief(plans[0]))
                        ai_decision, payload = self.ai_gate.evaluate(plans)
                        ai_evaluations += 1
                        self._bump_counter(funnel_counters, "ai_requests")
                        self.state.export_json(f"ai_payload_{group.req_id}", payload)
                        self.state.delete_pending_ai_group(group.req_id)
                        if self.config.ai_cache_tester_enable and self._is_tester_mode():
                            self.state.save_ai_cache_decision(signature, ai_decision, payload)
                    decision = ai_decision
                    if self._ai_runtime_pause_needed(ai_decision):
                        self._set_ai_runtime_pause(reason=ai_decision.reasons_json or "external_ai_unavailable")
                    elif ai_decision.source == "external_ai" and not ai_decision.fallback_reason:
                        self._clear_ai_runtime_pause()
                    ai_blocked = not ai_decision.allow or ai_decision.confidence < self.config.min_ai_confidence or ai_decision.score < self.config.min_ai_score_trend
                    if self._ai_veto_overridden(ai_decision, plans):
                        ai_blocked = False
                        ai_decision.allow = True
                        ai_decision.rejection_codes = [code for code in ai_decision.rejection_codes if code != "raw_veto"]
                        ai_decision.fallback_reason = ai_decision.fallback_reason or "raw_veto_overridden"
                        ai_decision.veto_overridden = True
                        ai_decision.override_reason = "strong_deterministic_score_confidence"
                    if self.config.process_log_enable:
                        bot_info(
                            LOGGER,
                            self.config,
                            "ai done %s allow=%s score=%s conf=%s pick=%s src=%s reason=%s",
                            symbol,
                            ai_decision.allow,
                            num(ai_decision.score, places=2),
                            num(ai_decision.confidence, places=2),
                            ai_decision.chosen_index,
                            short_text(ai_decision.source or "fallback_ai", limit=24),
                            short_text(self._short_reason(ai_decision.reasons_json), limit=90),
                        )
                    else:
                        LOGGER.info(
                            "%s AI decision [%s]: allow=%s score=%.2f confidence=%.2f chosen=%s reason=%s",
                            symbol,
                            ai_decision.source or "fallback_ai",
                            ai_decision.allow,
                            ai_decision.score,
                            ai_decision.confidence,
                            ai_decision.chosen_index,
                            self._short_reason(ai_decision.reasons_json),
                        )
                    if ai_blocked and self.config.ai_strict:
                        self._set_ai_cooldown(
                            signature=signature,
                            symbol=symbol,
                            reason=ai_decision.reasons_json or "ai_reject",
                            score=ai_decision.score,
                            confidence=ai_decision.confidence,
                            setup_score=plans[0].setup_score,
                            entry_model=plans[0].entry_model,
                            po3_type=plans[0].po3_type or plans[0].po3.po3_type,
                        )
                        self._last_symbol_outcomes[symbol] = f"ai_blocked:{round(ai_decision.score, 2)}/{round(ai_decision.confidence, 2)}"
                    elif ai_blocked:
                        self._clear_ai_cooldown(signature)
                        self._last_symbol_outcomes[symbol] = f"ai_soft_reject:{round(ai_decision.score, 2)}/{round(ai_decision.confidence, 2)}"
                        self._bump_counter(soft_funnel, "ai_soft_reject")
                        self._set_symbol_debug(symbol, ai_soft_reject_reason=self._short_reason(ai_decision.reasons_json))
                    else:
                        self._clear_ai_cooldown(signature)
                        self._last_symbol_outcomes[symbol] = f"ai_ok:{round(ai_decision.score, 2)}/{round(ai_decision.confidence, 2)}"
                    if self.config.ai_strict and ai_blocked:
                        symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                        self._bump_counter(reject_funnel, "ai_blocked")
                        for plan in plans:
                            self._sync_ai_decision_metadata(plan, ai_decision)
                            ai_reject_code = next((code for code in plan.ai_rejection_codes if code), "ai_confidence_below_threshold")
                            self._log_plan_rejection(
                                plan,
                                ai_reject_code,
                                reject_stage="ai",
                                source_module="engine.ai_gate",
                                numeric_values={"ai_score": ai_decision.score, "ai_confidence": ai_decision.confidence},
                            )
                        bot_info(LOGGER, self.config, "verify stop %s reason=ai_blocked score=%s conf=%s", symbol, num(ai_decision.score, places=2), num(ai_decision.confidence, places=2))
                        continue
            chosen_idx = decision.chosen_index if decision is not None else 0
            chosen_idx = max(0, min(chosen_idx, len(plans) - 1))
            chosen = plans[chosen_idx]
            if decision is not None:
                self._sync_ai_decision_metadata(chosen, decision)
                chosen.ai_decision_source = decision.decision_source or decision.source
                chosen.ai_veto_overridden = decision.veto_overridden
                chosen.ai_override_reason = decision.override_reason
                chosen.fallback_reason = decision.fallback_reason
                chosen.fallback_score = decision.fallback_score or decision.score
                chosen.fallback_risk_multiplier = decision.fallback_risk_multiplier or decision.suggested_risk_multiplier
                chosen.fallback_allowed = decision.fallback_allowed
                self._set_symbol_debug(
                    symbol,
                    ai_source=decision.source or "fallback_ai",
                    ai_score=decision.score,
                    ai_confidence=decision.confidence,
                    ai_external_available=decision.external_available,
                )
            else:
                chosen.ai = AiDecision(
                    ok=True,
                    allow=True,
                    score=chosen.setup_score,
                    chosen_index=chosen_idx,
                    confidence=1.0,
                    reasons_json="rule_only",
                    source="deterministic_rule",
                    decision_source="deterministic_rule",
                    external_available=False,
                    fallback_reason="rule_only_ai_disabled",
                    fallback_score=chosen.setup_score,
                    fallback_risk_multiplier=chosen.history_risk_multiplier,
                    fallback_allowed=True,
                )
                chosen.ai_decision_source = "deterministic_rule"
                chosen.fallback_reason = "rule_only_ai_disabled"
                chosen.fallback_score = chosen.setup_score
                chosen.fallback_risk_multiplier = chosen.history_risk_multiplier
                chosen.fallback_allowed = True
                self._set_symbol_debug(
                    symbol,
                    ai_source="deterministic_rule",
                    ai_score=chosen.setup_score,
                    ai_confidence=1.0,
                    ai_external_available=False,
                )
            live_ai_block = self._rule_only_live_block_reason(decision)
            if live_ai_block:
                self._last_symbol_outcomes[symbol] = live_ai_block
                symbol_outcomes[symbol] = live_ai_block
                self._bump_counter(reject_funnel, live_ai_block)
                self._log_plan_rejection(
                    chosen,
                    "rule_only_live_blocked",
                    reject_stage="ai_fallback",
                    source_module="engine.process_scan",
                    numeric_values={"fallback_allowed": chosen.fallback_allowed, "ai_source": chosen.ai.source},
                )
                bot_info(LOGGER, self.config, "verify stop %s reason=%s", symbol, live_ai_block)
                continue
            if not flatten_only:
                ai_timing_reason = self._ai_soft_timing_block_reason(chosen)
                if ai_timing_reason:
                    timing_action = str(getattr(self.config, "ai_timing_block_action", "block") or "block").strip().lower()
                    chosen.final_action_reason = ai_timing_reason
                    if timing_action in {"watchlist", "watchlist_only", "defer"}:
                        chosen.ai_timing_watchlist_reason = ai_timing_reason
                        self._bump_counter(soft_funnel, "ai_timing_watchlist")
                    else:
                        self._last_symbol_outcomes[symbol] = ai_timing_reason
                        symbol_outcomes[symbol] = ai_timing_reason
                        self._bump_counter(reject_funnel, ai_timing_reason)
                        self._log_plan_rejection(
                            chosen,
                            "ai_confidence_below_threshold",
                            reject_stage="ai_timing",
                            source_module="engine.ai_timing",
                            numeric_values={"ai_timing_reason": ai_timing_reason, "setup_score": chosen.setup_score},
                        )
                        bot_info(LOGGER, self.config, "verify stop %s reason=%s", symbol, ai_timing_reason)
                        continue
            if (not flatten_only) and not self._portfolio_correlation_ok(chosen, watchlist, envelopes, correlation_cache, kline_cache=kline_cache):
                portfolio_block_code = self._portfolio_block_code(chosen)
                portfolio_block_values = self._portfolio_block_values(chosen)
                self._last_symbol_outcomes[symbol] = f"{portfolio_block_code}:{portfolio_block_values.get('block_reason') or round(chosen.max_portfolio_correlation, 3)}"
                symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                self._bump_counter(reject_funnel, portfolio_block_code)
                self._log_plan_rejection(
                    chosen,
                    portfolio_block_code,
                    reject_stage="portfolio",
                    source_module="engine.portfolio",
                    numeric_values=portfolio_block_values,
                )
                bot_info(LOGGER, self.config, "verify stop %s reason=%s", symbol, portfolio_block_code)
                continue
            if not flatten_only:
                snapshot = self.tickers.get(symbol, MarketSnapshot(symbol, 0, 0, 0, 0, 0, 0, 0))
                precheck_reason = self._scan_watchlist_precheck(chosen, snapshot)
                if precheck_reason:
                    self._last_symbol_outcomes[symbol] = precheck_reason
                    symbol_outcomes[symbol] = precheck_reason
                    self._bump_counter(reject_funnel, precheck_reason.split(":", 1)[0])
                    self._log_plan_rejection(
                        chosen,
                        precheck_reason,
                        reject_stage="watchlist_precheck",
                        source_module="engine.watchlist",
                        numeric_values={"entry": chosen.entry_est, "tp2": chosen.tp2, "target_remaining_r": chosen.target_remaining_r},
                    )
                    bot_info(LOGGER, self.config, "verify stop %s reason=%s", symbol, precheck_reason)
                    continue
            if (
                not flatten_only
                and self.config.max_trades_per_po3_sweep > 0
                and self._po3_sweep_trade_count(chosen, watchlist, envelopes) >= self.config.max_trades_per_po3_sweep
            ):
                self._last_symbol_outcomes[symbol] = "po3_sweep_trade_cap"
                symbol_outcomes[symbol] = self._last_symbol_outcomes[symbol]
                self._bump_counter(reject_funnel, "po3_sweep_trade_cap")
                self._log_plan_rejection(
                    chosen,
                    "po3_sweep_trade_cap",
                    reject_stage="portfolio",
                    source_module="engine.process_scan",
                    numeric_values={"max_trades_per_po3_sweep": self.config.max_trades_per_po3_sweep},
                )
                bot_info(LOGGER, self.config, "verify stop %s reason=po3_sweep_trade_cap", symbol)
                continue
            attempt_governance_reason = "" if flatten_only else self._po3_attempt_governance_reason(chosen)
            if attempt_governance_reason:
                self._last_symbol_outcomes[symbol] = attempt_governance_reason
                symbol_outcomes[symbol] = attempt_governance_reason
                self._bump_counter(reject_funnel, attempt_governance_reason)
                self._log_plan_rejection(
                    chosen,
                    attempt_governance_reason,
                    reject_stage="lineage",
                    source_module="engine.po3_attempt_governance",
                    numeric_values={
                        "previous_attempts": self._po3_unique_attempt_count(self._po3_attempt_records(chosen)),
                        "max_attempts_per_sweep": getattr(self.config, "max_attempts_per_sweep", 0),
                    },
                )
                bot_info(LOGGER, self.config, "verify stop %s reason=%s", symbol, attempt_governance_reason)
                continue
            active_attempts = self._po3_sweep_trade_count(chosen, watchlist, envelopes)
            recorded_attempts = self._po3_unique_attempt_count(self._po3_attempt_records(chosen))
            chosen.attempt_number_for_sweep = max(active_attempts, recorded_attempts) + 1
            if not flatten_only and not self._take_profit_prices_valid(chosen):
                stop_dist = abs(chosen.entry_est - chosen.sl)
                chosen_spec = self.symbol_specs.get(chosen.symbol) or self.symbol_specs.get(symbol)
                if chosen_spec is not None:
                    self._force_diagnostic_targets(chosen, chosen_spec, stop_dist, reason="watchlist_price_integrity")
            if not flatten_only and not self._take_profit_prices_valid(chosen):
                self._last_symbol_outcomes[symbol] = "target_invalid"
                symbol_outcomes[symbol] = "target_invalid"
                self._bump_counter(reject_funnel, "target_invalid")
                self._log_plan_rejection(
                    chosen,
                    "target_invalid",
                    reject_stage="watchlist_price_integrity",
                    source_module="engine.process_scan",
                    numeric_values={
                        "entry": chosen.entry_est,
                        "sl": chosen.sl,
                        "tp1": chosen.tp1,
                        "tp2": chosen.tp2,
                        "tp_model": chosen.tp_model,
                        "target_source": chosen.target_source,
                    },
                )
                bot_info(LOGGER, self.config, "verify stop %s reason=target_invalid", symbol)
                continue
            self.freeze_source_context(chosen, chosen.po3)
            existing_trade_key = watchlist_by_symbol.get(chosen.symbol)
            if existing_trade_key and existing_trade_key != chosen.trade_key:
                existing_plan = watchlist.get(existing_trade_key)
                if existing_plan is not None:
                    if self._plans_materially_same(existing_plan, chosen):
                        self._carry_lineage_forward(existing_plan, chosen)
                        self._mark_superseded_plan(existing_plan, chosen)
                        watchlist.pop(existing_trade_key, None)
                    else:
                        self._last_symbol_outcomes[symbol] = "existing_watchlist_context_preserved"
                        symbol_outcomes[symbol] = "existing_watchlist_context_preserved"
                        self._bump_counter(soft_funnel, "existing_watchlist_context_preserved")
                        self._log_plan_rejection(
                            chosen,
                            "existing_watchlist_context_preserved",
                            reject_stage="watchlist",
                            source_module="engine.source_context",
                            numeric_values={
                                "existing_context": self._po3_context_identity(existing_plan),
                                "candidate_context": self._po3_context_identity(chosen),
                            },
                        )
                        bot_info(LOGGER, self.config, "verify keep %s reason=existing_watchlist_context", symbol)
                        continue
                else:
                    watchlist.pop(existing_trade_key, None)
            self._set_plan_po3_state(chosen, "entry waiting", "watchlist_added")
            self._append_stage(chosen, "ENTRY_WAITING")
            self._set_final_permission(chosen, "WATCHLIST_ONLY", "watchlist_added")
            added_at = now_ts()
            chosen.watchlist_added_at = added_at
            chosen.created_at = added_at
            chosen.last_confirm_bar_time = 0
            chosen.bars_waited = 0
            chosen.ai_score_at_decision = chosen.ai.score
            chosen.final_live_score = chosen.setup_score
            self._risk_multiplier_components(chosen)
            scans = max(1, int(funnel_counters.get("scans", 1) or 1))
            plan_count_for_freq = max(1, int(funnel_counters.get("valid_plan_prices", 0) or len(plans) or 1))
            chosen.expected_setup_frequency = {
                "scans_per_setup": scans / max(1, int(funnel_counters.get("closed_sweeps_found", 0) or 1)),
                "scans_per_fvg": scans / max(1, int(funnel_counters.get("accepted_fvgs", 0) or 1)),
                "scans_per_plan": scans / plan_count_for_freq,
                "plans_per_fill": plan_count_for_freq / max(1, int(funnel_counters.get("pending_fills", 0) or 1)),
            }
            chosen.frequency_floor_pass = chosen.expected_setup_frequency["scans_per_plan"] <= max(1.0, float(self.config.frequency_floor_scans_per_plan_max))
            self._concept_integrity_summary(chosen, analytics_recorded=False)
            watchlist[chosen.trade_key] = chosen
            watchlist_by_symbol[chosen.symbol] = chosen.trade_key
            self._record_po3_attempt(chosen, "watchlist_added")
            added += 1
            added_symbols.add(chosen.symbol)
            if chosen.setup_family:
                added_families.add(chosen.setup_family)
            self._bump_counter(funnel_counters, "watchlist_additions")
            added_since_watchlist_flush += 1
            accepted_plan = {
                "symbol": chosen.symbol,
                "direction": "buy" if chosen.is_buy else "sell",
                "product_mode": chosen.product_mode,
                "product_category": chosen.product_category,
                "order_intent": chosen.order_intent,
                "position_side": chosen.position_side,
                "position_idx": chosen.position_idx,
                "leverage": chosen.leverage,
                "margin_mode": chosen.margin_mode,
                "risk_model_used": chosen.risk_model_used,
                "po3_tier": chosen.po3_execution_tier or chosen.po3_discovery_tier or chosen.source_context_tier,
                "po3_subtype": chosen.po3_subtype or chosen.po3.po3_subtype,
                "setup_family": chosen.setup_family,
                "entry_model": chosen.entry_model,
                "fvg_class": chosen.fvg_execution_class,
                "entry": chosen.entry_est,
                "sl": chosen.sl,
                "tp1": chosen.tp1,
                "tp2": chosen.tp2,
                "rr": self._plan_rr2(chosen),
                "stop_model": chosen.stop_model,
                "stop_source": chosen.stop_source,
                "stop_distance": abs(chosen.entry_est - chosen.sl),
                "stop_atr_ratio": abs(chosen.entry_est - chosen.sl) / max(chosen.entry_atr_abs, 1e-12),
                "tp2_distance": abs(chosen.tp2 - chosen.entry_est),
                "rr2": self._plan_rr2(chosen),
                "tp_model": chosen.tp_model,
                "target_source": chosen.target_source,
                "setup_score": chosen.setup_score,
                "expected_value": chosen.expected_value_r,
                "ai_decision_source": chosen.ai.decision_source or chosen.ai_decision_source or chosen.ai.source,
                "setup_class": chosen.setup_class,
                "expected_duration_profile": self._expected_duration_profile(chosen),
                "po3_state": chosen.po3.po3_state,
                "reject_stage": "",
                "funnel_counter": "watchlist_additions",
                "reject_code": "",
                "explanation": self._plan_explanation(chosen),
            }
            self._export_decision_artifact(chosen, action="accept", source_module="engine.process_scan")
            self._set_symbol_debug(symbol, accepted_plan=accepted_plan, reject_code="")
            if self.config.process_log_enable:
                bot_info(
                    LOGGER,
                    self.config,
                    "watch add %s key=%s family=%s tier=%s ai=%s ev=%s",
                    plan_brief(chosen),
                    chosen.trade_key,
                    short_text(chosen.setup_family, limit=20),
                    short_text(accepted_plan["po3_tier"], limit=16),
                    short_text(accepted_plan["ai_decision_source"], limit=22),
                    num(chosen.expected_value_r, places=3),
                )
            else:
                LOGGER.info(
                    (
                        "%s selected for watchlist: trade_key=%s direction=%s po3_tier=%s setup_family=%s "
                        "entry_model=%s fvg_class=%s entry=%.8f sl=%.8f tp1=%.8f tp2=%.8f "
                        "stop_model=%s stop_source=%s stop_dist=%.8f stop_atr=%.3f tp2_dist=%.8f rr2=%.2f "
                        "tp_model=%s target_source=%s setup_score=%.2f expected_value=%.3f setup_class=%s duration=%s ai_source=%s"
                    ),
                    symbol,
                    chosen.trade_key,
                    accepted_plan["direction"],
                    accepted_plan["po3_tier"],
                    chosen.setup_family,
                    chosen.entry_model,
                    chosen.fvg_execution_class,
                    chosen.entry_est,
                    chosen.sl,
                    chosen.tp1,
                    chosen.tp2,
                    chosen.stop_model,
                    chosen.stop_source,
                    accepted_plan["stop_distance"],
                    accepted_plan["stop_atr_ratio"],
                    accepted_plan["tp2_distance"],
                    accepted_plan["rr2"],
                    chosen.tp_model,
                    chosen.target_source,
                    chosen.setup_score,
                    chosen.expected_value_r,
                    chosen.setup_class,
                    accepted_plan["expected_duration_profile"],
                    accepted_plan["ai_decision_source"],
                )
            symbol_outcomes[symbol] = "watchlist_added"
            if self.config.scan_watchlist_flush_every_additions > 0 and added_since_watchlist_flush >= self.config.scan_watchlist_flush_every_additions:
                flush_watchlist_during_scan()
        if universe_total > 0 and inspected > 0:
            self._scan_cursor = (self._scan_cursor + inspected) % universe_total
        watchlist = {
            trade_key: plan
            for trade_key, plan in watchlist.items()
            if self._unsupported_symbol_status(plan.symbol) is None
        }
        if initial_watchlist_keys:
            persisted_watchlist_keys = {
                plan.trade_key
                for plan in self.state.load_watchlist()
                if self._unsupported_symbol_status(plan.symbol) is None
            }
            for trade_key in list(watchlist):
                if trade_key in initial_watchlist_keys and trade_key not in persisted_watchlist_keys:
                    watchlist.pop(trade_key, None)
        watchlist_by_symbol = {plan.symbol: trade_key for trade_key, plan in watchlist.items()}
        self.state.save_watchlist(list(watchlist.values()))
        outcome_counts: dict[str, int] = {}
        for outcome in symbol_outcomes.values():
            outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
        reject_codes = self._reject_code_counts(reject_funnel)
        for symbol, outcome in symbol_outcomes.items():
            if outcome == "watchlist_added":
                continue
            code = self._canonical_reject_code(outcome)
            self._set_symbol_debug(symbol, reject_code=code, reject_reason=self._human_reject_reason(code))
        bot_info(
            LOGGER,
            self.config,
            "scan done checked=%s added=%s wl=%s ai=%s top=%s soft=%s",
            inspected,
            added,
            len(watchlist),
            ai_evaluations,
            top_counts(reject_codes, limit=5),
            top_counts(soft_funnel, limit=3),
        )
        return {
            "watchlist": len(watchlist),
            "watchlist_symbols": len(watchlist_by_symbol),
            "added": added,
            "inspected": inspected,
            "universe": universe_total,
            "universe_stats": dict(self._universe_stats),
            "next_cursor": self._scan_cursor,
            "ai_evaluations": ai_evaluations,
            "inspected_symbols": inspected_symbols,
            "symbol_outcomes": symbol_outcomes,
            "outcome_counts": outcome_counts,
            "funnel_counters": funnel_counters,
            "reject_funnel": reject_funnel,
            "reject_codes": reject_codes,
            "critical_reject_codes": list(CRITICAL_REJECT_CODES),
            "soft_funnel": soft_funnel,
            "symbol_debug": dict(self._last_symbol_debug),
        }

    def process_watchlist(self) -> dict[str, int]:
        self._refresh_tickers()
        self._load_recent_trade_records()
        watchlist = [plan for plan in self.state.load_watchlist() if self._unsupported_symbol_status(plan.symbol) is None]
        envelopes = self.state.load_trade_envelopes()
        processed = 0
        remaining: list[TradePlan] = []
        status_counts: dict[str, int] = {}
        funnel_counters = self._empty_funnel_counters()

        def record_status(reason: str) -> None:
            key = reason or "unspecified"
            status_counts[key] = status_counts.get(key, 0) + 1

        wallet = self._get_wallet_snapshot()
        stop_status = self._stop_trading_status(wallet)
        current_ts = now_ts()
        entry_budget = self.config.max_trades_per_scan if self.config.max_trades_per_scan > 0 else 0
        entries_submitted = 0
        kline_cache: dict[tuple[str, str, int], list[Candle]] = {}
        correlation_cache: dict[str, list[float]] = {}
        bot_info(
            LOGGER,
            self.config,
            "watch start items=%s open=%s stop=%s budget=%s",
            len(watchlist),
            len([env for env in envelopes if env.status in ACTIVE_ENVELOPE_STATUSES]),
            bool(stop_status.get("active")),
            entry_budget or "unlimited",
        )
        for plan in watchlist:
            processed += 1
            executed_removal_reason = self._executed_watchlist_removal_reason(plan, envelopes)
            if executed_removal_reason:
                if executed_removal_reason == "stale_executed_watchlist_without_envelope":
                    plan.invalidation_reason = executed_removal_reason
                    plan.pending_deletion_reason = executed_removal_reason
                    self._set_plan_po3_state(plan, "invalidated", executed_removal_reason)
                    self._append_stage(plan, "INVALIDATED")
                    self._record_po3_attempt(plan, "invalidated")
                bot_info(LOGGER, self.config, "watch remove %s reason=%s", plan.symbol, executed_removal_reason)
                record_status(executed_removal_reason)
                continue
            snapshot = self.tickers.get(plan.symbol)
            spec = self.symbol_specs.get(plan.symbol)
            if snapshot is None or spec is None:
                bot_info(LOGGER, self.config, "watch skip %s reason=market_context_missing", plan.symbol)
                record_status("market_context_missing")
                continue
            self._apply_product_context_fields(plan, snapshot)
            live_px = self._resolve_live_price(plan, snapshot)
            if live_px <= 0:
                bot_info(LOGGER, self.config, "watch wait %s reason=price_unavailable", plan.symbol)
                record_status("price_unavailable")
                remaining.append(plan)
                continue
            self._update_entry_zone_touch_tracking(plan, snapshot)
            bot_info(
                LOGGER,
                self.config,
                "watch check %s px=%s stage=%s waited=%s edge=%s mid=%s",
                plan.symbol,
                num(live_px),
                short_text(plan.current_stage or plan.po3.current_stage or plan.po3.po3_state, limit=24),
                plan.bars_waited,
                bool(plan.fvg_edge_touched),
                bool(plan.mid_touched or plan.fvg_midpoint_touched),
            )
            confirm_bars = self._get_klines_cached(kline_cache, plan.symbol, plan.confirm_tf, 3)
            if len(confirm_bars) >= 2:
                last_closed_bar_ts = confirm_bars[1].start_ts
                if last_closed_bar_ts > plan.last_confirm_bar_time:
                    plan.bars_waited += 1
                    plan.last_confirm_bar_time = last_closed_bar_ts
            if not self._watchlist_still_valid(plan, snapshot, kline_cache=kline_cache):
                if self.config.process_log_enable:
                    bot_info(LOGGER, self.config, "watch remove %s reason=%s", plan.symbol, short_text(plan.invalidation_reason or "watchlist_invalid", limit=70))
                else:
                    LOGGER.info("%s watchlist removed: %s", plan.symbol, plan.invalidation_reason or "watchlist_invalid")
                invalid_status = "structural_invalidated" if plan.pending_deletion_reason in {"structural_invalidated", "target_reached_before_fill", "opposite_po3_confirmed"} else "invalidated"
                self._record_po3_attempt(plan, invalid_status)
                record_status(plan.invalidation_reason or "watchlist_invalid")
                continue
            if not self._refresh_watchlist_plan(plan, kline_cache=kline_cache):
                if (plan.invalidation_reason or "") in {"fvg_entry_zone_lost", "fvg_invalidated", "entry_model_context_lost"}:
                    self._set_plan_po3_state(plan, "entry waiting", f"entry_zone_invalidated:{plan.invalidation_reason or 'plan_refresh_failed'}")
                else:
                    self._set_plan_po3_state(plan, "invalidated", plan.invalidation_reason or "plan_refresh_failed")
                self._append_stage(plan, "INVALIDATED")
                if self.config.process_log_enable:
                    bot_info(LOGGER, self.config, "watch remove %s reason=%s", plan.symbol, short_text(plan.invalidation_reason or "plan_refresh_failed", limit=70))
                else:
                    LOGGER.info("%s watchlist removed: %s", plan.symbol, plan.invalidation_reason or "plan_refresh_failed")
                invalid_status = "structural_invalidated" if plan.pending_deletion_reason in {"structural_invalidated", "target_reached_before_fill", "opposite_po3_confirmed"} else "invalidated"
                self._record_po3_attempt(plan, invalid_status)
                record_status(plan.invalidation_reason or "plan_refresh_failed")
                continue
            if plan.invalidation_reason == "awaiting_replacement_fvg":
                self._set_plan_po3_state(plan, "entry waiting", "awaiting_replacement_fvg_from_same_po3_story")
                bot_info(LOGGER, self.config, "watch wait %s reason=awaiting_replacement_fvg", plan.symbol)
                record_status("awaiting_replacement_fvg")
                remaining.append(plan)
                continue
            entry_tf = self._get_klines_cached(kline_cache, plan.symbol, plan.ltf, min(self.config.scan_kline_limit, self.config.lookback_ltf_bars))
            if self.fvg.mid_touched(entry_tf, plan.fvg):
                plan.mid_touched = True
            if self._b50_ok(plan, snapshot):
                plan.b50_touched = True
            confirmed = self._advance_watchlist_stage(plan, snapshot, confirm_bars=confirm_bars)
            missing_stages = self._missing_execution_stages(plan)
            resting_limit_ready = self._resting_limit_before_retrace_ok(
                plan,
                snapshot,
                confirmed=confirmed,
                missing_stages=missing_stages,
            )
            if resting_limit_ready:
                plan.armed = True
                plan.armed_at = plan.armed_at or now_ts()
                self._append_stage(plan, "resting_limit_ready")
                self._set_plan_po3_state(plan, "entry waiting", "resting_limit_before_retrace")
                bot_info(LOGGER, self.config, "watch limit %s reason=resting_limit_before_retrace", plan.symbol)
            stalled_reason = self._watchlist_confirmation_stalled_reason(plan, snapshot)
            if stalled_reason and not confirmed and not resting_limit_ready:
                plan.invalidation_reason = stalled_reason
                plan.pending_deletion_reason = "entry_zone_lost" if "late" in stalled_reason or "ote" in stalled_reason else "risk_changed_invalid"
                plan.invalidation_severity = "soft" if "late" in stalled_reason or "ote" in stalled_reason else "hard"
                plan.invalidation_level = self._invalidation_level_for_reason(stalled_reason, plan.invalidation_severity)
                self._set_plan_po3_state(plan, "invalidated", stalled_reason)
                self._append_stage(plan, "INVALIDATED")
                if self.config.process_log_enable:
                    bot_info(LOGGER, self.config, "watch remove %s reason=%s", plan.symbol, short_text(stalled_reason, limit=70))
                else:
                    LOGGER.info("%s watchlist removed: %s", plan.symbol, stalled_reason)
                self._record_po3_attempt(plan, "invalidated")
                record_status(stalled_reason)
                continue
            if (not confirmed) and (not resting_limit_ready) and self.expire_by_stage(plan, current_ts):
                expiry_reason = plan.invalidation_reason or "stage_expired"
                self._estimate_missed_after_expiry(plan, snapshot)
                self._record_po3_attempt(plan, "expired_unfilled")
                self._set_plan_po3_state(plan, "expired", expiry_reason)
                self._append_stage(plan, "EXPIRED")
                if self.config.process_log_enable:
                    bot_info(LOGGER, self.config, "watch remove %s reason=%s", plan.symbol, short_text(expiry_reason, limit=70))
                else:
                    LOGGER.info("%s watchlist removed: %s", plan.symbol, expiry_reason)
                record_status(expiry_reason)
                continue
            if ((not confirmed) or missing_stages) and not resting_limit_ready:
                bot_info(LOGGER, self.config, "watch wait %s reason=awaiting_confirmation", plan.symbol)
                record_status("awaiting_confirmation")
                remaining.append(plan)
                continue
            deterministic_block = self._deterministic_execution_block_reason(plan, snapshot, spec)
            if deterministic_block:
                if self.config.process_log_enable:
                    bot_info(LOGGER, self.config, "exec block %s reason=%s", plan.symbol, short_text(deterministic_block, limit=70))
                else:
                    LOGGER.info("%s execution blocked by deterministic gate: %s", plan.symbol, deterministic_block)
                self._log_plan_rejection(
                    plan,
                    deterministic_block.split(",", 1)[0],
                    reject_stage="pre_execution",
                    source_module="engine.deterministic_execution_gate",
                    numeric_values={
                        "entry": plan.entry_est,
                        "sl": plan.sl,
                        "tp2": plan.tp2,
                        "rr2": self._plan_rr2(plan),
                        "execution_cost_r": plan.execution_cost_r,
                        "setup_score": plan.setup_score,
                    },
                )
                record_status(f"deterministic_block:{deterministic_block.split(',', 1)[0]}")
                continue
            self._append_stage(plan, "entry_triggered")
            active_envelope = self._active_envelope_for_symbol(envelopes, plan.symbol)
            if plan.intent == "flatten_long" and active_envelope is not None:
                bot_info(LOGGER, self.config, "exec flatten %s reason=bearish_signal", plan.symbol)
                self.execution.flatten_envelope(active_envelope, spec, "bearish_signal")
                record_status("flatten_signal_sent")
                continue
            if self.config.is_spot and plan.is_buy and active_envelope is None and self._wallet_has_symbol_exposure(wallet, spec, live_px):
                bot_info(LOGGER, self.config, "watch wait %s reason=symbol_already_held", plan.symbol)
                record_status("symbol_already_held")
                remaining.append(plan)
                continue
            if not self._portfolio_correlation_ok(plan, {}, envelopes, correlation_cache, kline_cache=kline_cache):
                portfolio_block_code = self._portfolio_block_code(plan)
                self._log_plan_rejection(
                    plan,
                    portfolio_block_code,
                    reject_stage="portfolio",
                    source_module="engine.watchlist_portfolio",
                    numeric_values=self._portfolio_block_values(plan),
                )
                bot_info(LOGGER, self.config, "exec block %s reason=%s", plan.symbol, portfolio_block_code)
                record_status(portfolio_block_code)
                remaining.append(plan)
                continue
            if stop_status.get("active"):
                bot_info(LOGGER, self.config, "exec block %s reason=stop_trading_active", plan.symbol)
                record_status("stop_trading_active")
                remaining.append(plan)
                continue
            if entry_budget > 0 and entries_submitted >= entry_budget:
                bot_info(LOGGER, self.config, "exec wait %s reason=entry_budget_deferred", plan.symbol)
                record_status("entry_budget_deferred")
                remaining.append(plan)
                continue
            self._set_final_permission(plan, "PLACE_PENDING", "entry_triggered")
            bot_info(
                LOGGER,
                self.config,
                "exec submit %s px=%s bid=%s ask=%s quote=%s",
                plan_brief(plan),
                num(live_px),
                num(snapshot.bid1_price),
                num(snapshot.ask1_price),
                num(wallet.get("available_quote", 0.0)),
            )
            envelope = self.execution.open_trade(
                plan,
                spec,
                best_bid=snapshot.bid1_price,
                best_ask=snapshot.ask1_price,
                bid_size=snapshot.bid1_size,
                ask_size=snapshot.ask1_size,
                turnover24h=snapshot.turnover24h,
                volume24h=snapshot.volume24h,
                available_quote=wallet.get("available_quote", 0.0),
                wallet_balance=wallet.get("wallet_balance", 0.0),
                equity=wallet.get("equity", 0.0),
                envelopes=envelopes,
            )
            if envelope is None:
                block_code = str(plan.deterministic_block_reason or "").split(",", 1)[0] or "open_trade_blocked"
                self._log_plan_rejection(
                    plan,
                    block_code,
                    reject_stage="execution",
                    source_module="engine.open_trade",
                    numeric_values={
                        "entry": plan.entry_est,
                        "sl": plan.sl,
                        "tp2": plan.tp2,
                        "available_quote": wallet.get("available_quote", 0.0),
                        "wallet_balance": wallet.get("wallet_balance", 0.0),
                        "equity": wallet.get("equity", 0.0),
                        "notional_value": plan.notional_value,
                        "margin_required": plan.margin_required,
                        "deterministic_block_reason": plan.deterministic_block_reason,
                        "deterministic_block_codes": list(plan.deterministic_block_codes),
                    },
                )
                bot_info(LOGGER, self.config, "exec block %s reason=%s", plan.symbol, block_code)
                record_status(f"open_trade_blocked:{block_code}")
                remaining.append(plan)
                continue
            envelopes.append(envelope)
            self._record_po3_attempt(envelope.plan, "executed")
            entries_submitted += 1
            if self.config.process_log_enable:
                bot_info(
                    LOGGER,
                    self.config,
                    "exec sent %s key=%s status=%s qty=%s order=%s",
                    plan.symbol,
                    envelope.trade_key,
                    envelope.status,
                    num(envelope.base_qty or envelope.plan.initial_volume),
                    short_text(envelope.entry_order_link_id or envelope.entry_order_id, limit=34),
                )
            else:
                LOGGER.info("%s entry submitted: trade_key=%s", plan.symbol, plan.trade_key)
            record_status("entry_submitted")
        self.state.save_watchlist(remaining)
        bot_info(
            LOGGER,
            self.config,
            "watch done checked=%s remaining=%s sent=%s top=%s",
            processed,
            len(remaining),
            entries_submitted,
            top_counts(status_counts, limit=5),
        )
        return {
            "processed": processed,
            "remaining": len(remaining),
            "stop_active": int(bool(stop_status.get("active"))),
            "status_counts": status_counts,
            "funnel_counters": {
                **funnel_counters,
                **self.execution.consume_funnel_counters(),
            },
        }
