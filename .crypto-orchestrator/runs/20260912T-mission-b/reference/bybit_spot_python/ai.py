from __future__ import annotations

import importlib.util
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from .config import RuntimeConfig
from .models import AiDecision, TradePlan, model_from_dict, model_to_dict
from .utils import now_ts

LOGGER = logging.getLogger(__name__)


def _stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def normalize_backtest_ai_mode(value: Any) -> str:
    token = str(value or "cached").strip().lower()
    if not token:
        return "cached"
    aliases = {
        "on": "live_limited",
        "live": "live_limited",
        "live_ai": "live_limited",
        "true": "live_limited",
        "yes": "live_limited",
        "enabled": "live_limited",
        "cache": "cached",
        "false": "off",
        "no": "off",
        "disabled": "off",
        "none": "off",
    }
    return aliases.get(token, token)


class BacktestAIDecisionCache:
    def __init__(self, path: Path):
        self.path = path
        self._loaded = False
        self._items: dict[str, dict[str, Any]] = {}

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.exists():
            return
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    signature = str(item.get("signature", "") or "")
                    if signature:
                        self._items[signature] = item
        except OSError:
            LOGGER.exception("Backtest AI cache could not be read from %s", self.path)

    def get(self, signature: str) -> tuple[AiDecision, dict[str, Any]] | None:
        self._load()
        item = self._items.get(signature)
        if not item:
            return None
        decision_payload = item.get("decision", {})
        if not isinstance(decision_payload, dict):
            return None
        payload = item.get("payload", {})
        decision = model_from_dict(AiDecision, decision_payload)
        decision.source = "cached_ai"
        decision.decision_source = "cached_ai"
        return decision, payload if isinstance(payload, dict) else {}

    def put(self, signature: str, decision: AiDecision, payload: dict[str, Any], metadata: dict[str, Any]) -> None:
        self._load()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        item = {
            "signature": signature,
            "decision": model_to_dict(decision),
            "payload": payload,
            "metadata": metadata,
            "cached_at": now_ts(),
        }
        self._items[signature] = item
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(item, sort_keys=True, default=str) + "\n")
        except OSError:
            LOGGER.exception("Backtest AI cache could not be written to %s", self.path)


class BacktestAIGate:
    """Replay-aware AI adapter that preserves LocalAIGate scoring but controls cost and reproducibility."""

    def __init__(self, inner: LocalAIGate, config: RuntimeConfig):
        self.inner = inner
        self.config = config
        self.mode = normalize_backtest_ai_mode(config.backtest_ai_mode)
        self.allow_live_calls = bool(config.backtest_ai_allow_live_calls)
        self.cache = BacktestAIDecisionCache(config.backtest_ai_cache_path)
        self.stats = {"cache_hits": 0, "cache_misses": 0, "live_calls": 0, "fallbacks": 0, "ai_off": 0}

    @staticmethod
    def _round_price(value: Any) -> float:
        try:
            return round(float(value or 0.0), 10)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _snapshot_hash(plan: TradePlan) -> str:
        snapshot_parts = {
            "htf_path": plan.snapshot_htf_path,
            "ltf_path": plan.snapshot_ltf_path,
            "context": plan.snapshot_context,
            "vision_model_version": plan.vision_model_version,
        }
        if not any(snapshot_parts.values()):
            return ""
        return hashlib.sha256(_stable_json(snapshot_parts).encode("utf-8")).hexdigest()[:24]

    def _snapshot_policy(self) -> dict[str, Any]:
        enabled = bool(self.config.use_snapshot_ai or self.config.require_snapshots)
        return {
            "enabled": enabled,
            "required": bool(self.config.require_snapshots and enabled),
            "use_snapshot_ai": bool(self.config.use_snapshot_ai),
            "reason": "" if enabled else "snapshots_disabled_by_config",
        }

    def _timestamp_bucket(self, plans: list[TradePlan]) -> int:
        raw_ts = 0
        if plans:
            plan = plans[0]
            raw_ts = int(plan.point_in_time_snapshot_ts or plan.last_confirm_bar_time or plan.created_at or now_ts() or 0)
        else:
            raw_ts = now_ts()
        bucket_seconds = max(1, int(self.config.backtest_step_seconds or 60))
        return int(raw_ts // bucket_seconds * bucket_seconds)

    def _plan_signature_parts(self, plan: TradePlan) -> dict[str, Any]:
        return {
            "symbol": plan.symbol,
            "po3_type": plan.po3_type or plan.po3.po3_type,
            "po3_subtype": getattr(plan, "po3_subtype", "") or plan.po3.po3_subtype,
            "entry_model": plan.entry_model,
            "fvg_geometry": {
                "lower": self._round_price(plan.fvg.lower),
                "upper": self._round_price(plan.fvg.upper),
                "mid": self._round_price(plan.fvg.mid),
                "t_form": int(plan.fvg.t_form or 0),
                "cluster_id": plan.fvg.fvg_cluster_id or plan.fvg_id,
            },
            "regime_bucket": plan.volatility_profile or plan.market_regime or "",
            "setup_score": round(float(plan.setup_score or 0.0), 2),
            "snapshot_hash": self._snapshot_hash(plan),
        }

    def setup_signature(self, plans: list[TradePlan]) -> tuple[str, dict[str, Any]]:
        metadata = {
            "mode": self.mode,
            "timestamp_bucket": self._timestamp_bucket(plans),
            "snapshot_policy": self._snapshot_policy(),
            "candidates": [self._plan_signature_parts(plan) for plan in plans],
        }
        digest = hashlib.sha256(_stable_json(metadata).encode("utf-8")).hexdigest()
        return digest, metadata

    def _fallback_decision(self, plans: list[TradePlan], reason: str, payload: dict[str, Any], *, source: str = "fallback_ai") -> tuple[AiDecision, dict[str, Any]]:
        if hasattr(self.inner, "_fallback_allowed") and self.inner._fallback_allowed():
            decision = self.inner._fallback_decision(plans, fallback_reason=reason, external_available=False)
            decision.source = source
            decision.decision_source = source
            decision.fallback_reason = reason
            decision.fallback_allowed = True
        else:
            decision = AiDecision(
                ok=True,
                allow=False,
                score=0.0,
                chosen_index=0,
                confidence=0.0,
                reasons_json=json.dumps({"fallback": reason, "error": "fallback_disabled"}),
                source=source,
                decision_source=source,
                external_available=False,
                fallback_reason=reason,
                fallback_allowed=False,
            )
        self.stats["fallbacks"] += 1
        return decision, payload

    @staticmethod
    def _cacheable_decision(decision: AiDecision, source: str) -> AiDecision:
        cached = model_from_dict(AiDecision, model_to_dict(decision))
        cached.source = source
        cached.decision_source = source
        return cached

    def evaluate(self, plans: list[TradePlan]) -> tuple[AiDecision, dict[str, Any]]:
        mode = normalize_backtest_ai_mode(self.mode)
        if mode not in {"off", "cached", "live_limited"}:
            LOGGER.warning("Unknown BYBIT_PO3_BACKTEST_AI_MODE=%s; using cached mode", mode)
            mode = "cached"
        signature, metadata = self.setup_signature(plans)
        cached = self.cache.get(signature)
        if cached is not None and mode in {"cached", "live_limited"}:
            snapshot_only_rejection = getattr(self.inner, "_snapshot_only_rejection", None)
            snapshots_disabled = getattr(self.inner, "_snapshots_disabled", None)
            if callable(snapshot_only_rejection) and callable(snapshots_disabled) and snapshots_disabled() and snapshot_only_rejection(cached[0]):
                self.stats["cache_misses"] += 1
                LOGGER.info(
                    "Backtest AI cache ignored snapshot-only veto while snapshots are disabled signature=%s symbol=%s",
                    signature[:12],
                    plans[0].symbol if plans else "unknown",
                )
            else:
                self.stats["cache_hits"] += 1
                LOGGER.info("Backtest AI cache hit signature=%s symbol=%s", signature[:12], plans[0].symbol if plans else "unknown")
                return cached
        else:
            self.stats["cache_misses"] += 1
        payload = self.inner.build_payload(plans)
        if mode == "off":
            self.stats["ai_off"] += 1
            decision, payload = self._fallback_decision(plans, "backtest_ai_off", payload, source="ai_off")
            LOGGER.info("Backtest AI off signature=%s source=%s allow=%s", signature[:12], decision.source, decision.allow)
            return decision, payload
        if mode == "cached":
            decision, payload = self._fallback_decision(plans, "backtest_ai_cache_miss_live_disabled", payload, source="fallback_ai")
            LOGGER.info("Backtest AI cache miss signature=%s using fallback source=%s allow=%s", signature[:12], decision.source, decision.allow)
            return decision, payload
        if not self.allow_live_calls:
            decision, payload = self._fallback_decision(plans, "backtest_live_limited_calls_disabled", payload, source="fallback_ai")
            self.cache.put(signature, decision, payload, {**metadata, "ai_source": decision.source})
            LOGGER.info("Backtest AI live_limited without live calls signature=%s cached fallback allow=%s", signature[:12], decision.allow)
            return decision, payload
        decision, live_payload = self.inner.evaluate(plans)
        self.stats["live_calls"] += 1
        source = "live_ai" if decision.source in {"external_ai", "live_ai"} and not decision.fallback_reason else "fallback_ai"
        decision = self._cacheable_decision(decision, source)
        self.cache.put(signature, decision, live_payload, {**metadata, "ai_source": source})
        LOGGER.info("Backtest AI live_limited call signature=%s source=%s allow=%s", signature[:12], source, decision.allow)
        return decision, live_payload


class LocalAIGate:
    def __init__(self, workspace_root: Path, config: RuntimeConfig | None = None):
        self.workspace_root = workspace_root
        self.config = config
        self._external_module: ModuleType | None = None
        self._external_module_path: Path | None = None

    def _snapshots_disabled(self) -> bool:
        if self.config is None:
            return False
        return not bool(self.config.use_snapshot_ai or self.config.require_snapshots)

    def _snapshot_policy(self) -> dict[str, Any]:
        if self.config is None:
            return {"enabled": True, "required": False, "reason": "config_missing"}
        enabled = not self._snapshots_disabled()
        return {
            "enabled": enabled,
            "required": bool(self.config.require_snapshots and enabled),
            "use_snapshot_ai": bool(self.config.use_snapshot_ai),
            "reason": "" if enabled else "snapshots_disabled_by_config",
        }

    @staticmethod
    def _snapshot_only_rejection(decision: AiDecision) -> bool:
        if decision.allow:
            return False
        tokens: list[str] = []
        tokens.extend(str(item) for item in (decision.rejection_codes or []))
        tokens.extend(str(item) for item in (decision.missing_confirmations or []))
        tokens.extend(str(item) for item in (decision.invalidation_risks or []))
        if not tokens:
            return False
        return all("snapshot" in token.lower() for token in tokens)

    def _ignore_disabled_snapshot_veto(self, decision: AiDecision, plans: list[TradePlan]) -> AiDecision | None:
        if not self._snapshots_disabled() or not self._snapshot_only_rejection(decision):
            return None
        fallback = self._fallback_decision(
            plans,
            fallback_reason="snapshot_disabled_external_snapshot_veto_ignored",
            external_available=bool(decision.external_available),
        )
        if not fallback.fallback_allowed and not fallback.allow:
            return fallback
        fallback.source = "snapshot_disabled_local_auditor"
        fallback.decision_source = "snapshot_disabled_local_auditor"
        fallback.external_available = bool(decision.external_available)
        try:
            reason_payload = json.loads(fallback.reasons_json) if fallback.reasons_json else {}
            if isinstance(reason_payload, dict):
                reason_payload["ignored_external_rejection_codes"] = list(decision.rejection_codes or [])
                reason_payload["ignored_external_missing_confirmations"] = list(decision.missing_confirmations or [])
                reason_payload["ignored_external_invalidation_risks"] = list(decision.invalidation_risks or [])
                reason_payload["snapshot_policy"] = self._snapshot_policy()
                fallback.reasons_json = json.dumps(reason_payload)
        except Exception:
            pass
        return fallback

    @staticmethod
    def _snapshot_metadata_path(path: str | Path) -> Path:
        image_path = Path(path)
        return image_path.with_suffix(f"{image_path.suffix}.json")

    def _read_snapshot_metadata(self, path: str) -> dict[str, Any]:
        if not path:
            return {}
        metadata_path = self._snapshot_metadata_path(path)
        if not metadata_path.exists():
            return {}
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _snapshot_metadata_payload(self, plan: TradePlan) -> dict[str, Any]:
        ltf_metadata = self._read_snapshot_metadata(plan.snapshot_ltf_path)
        htf_metadata = self._read_snapshot_metadata(plan.snapshot_htf_path)
        metadata = dict(ltf_metadata or htf_metadata)
        if not metadata:
            return {}
        if htf_metadata:
            metadata["htf"] = htf_metadata
        if ltf_metadata:
            metadata["ltf"] = ltf_metadata
        return metadata

    def _candidate_module_paths(self) -> list[Path]:
        candidates: list[Path] = []
        raw = os.getenv("PO3_AI_GATE_PATH", "").strip()
        if raw:
            candidates.append(Path(raw).expanduser())
        candidates.extend(
            [
                self.workspace_root / "python" / "ai_gate.py",
                self.workspace_root / "MT5" / "python" / "ai_gate.py",
                self.workspace_root / "bybit_spot_python" / "python" / "ai_gate.py",
                self.workspace_root.parent / "MT5" / "python" / "ai_gate.py",
                self.workspace_root.parent / "python" / "ai_gate.py",
            ]
        )
        unique: list[Path] = []
        seen: set[str] = set()
        for candidate in candidates:
            try:
                key = str(candidate.resolve(strict=False))
            except Exception:
                key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            unique.append(candidate)
        return unique

    def _load_external_module(self) -> ModuleType | None:
        if self._external_module is not None:
            return self._external_module
        ai_gate_path: Path | None = None
        for candidate in self._candidate_module_paths():
            if candidate.exists():
                ai_gate_path = candidate
                break
        if ai_gate_path is None:
            LOGGER.warning(
                "No external ai_gate module found. Checked: %s",
                ", ".join(str(path) for path in self._candidate_module_paths()),
            )
            return None
        module_name = f"mt5_po3_external_ai_gate_{abs(hash(str(ai_gate_path.resolve())))}"
        sys.modules.pop(module_name, None)
        importlib.invalidate_caches()
        spec = importlib.util.spec_from_file_location(module_name, ai_gate_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            LOGGER.exception("Failed to load external ai_gate module from %s", ai_gate_path)
            return None
        self._external_module = module
        self._external_module_path = ai_gate_path
        LOGGER.info("Loaded external ai_gate module from %s", ai_gate_path)
        return module

    def _is_tester_mode(self) -> bool:
        if self.config is None:
            return False
        return bool(self.config.dry_run or self.config.bybit.testnet)

    def _fallback_allowed(self) -> bool:
        if self.config is None:
            return True
        if not self.config.ai_deterministic_fallback_enable:
            return False
        if self.config.ai_fallback_enable:
            return True
        if self.config.ai_strict:
            return False
        if self._is_tester_mode() and self.config.ai_fallback_allow_tester:
            return True
        if self.config.bybit.demo and self.config.ai_fallback_allow_demo:
            return True
        if (
            not self.config.dry_run
            and not self.config.bybit.testnet
            and not self.config.bybit.demo
            and self.config.ai_fallback_allow_live
        ):
            return True
        return False

    @staticmethod
    def _local_reject_code(note: str) -> str:
        token = str(note or "").strip().lower().replace(" ", "_")
        mapping = {
            "missing_displacement": "displacement_missing",
            "missing_bos_mss_after_displacement": "bos_missing",
            "real_liquidity_sweep_not_proven": "no_closed_sweep",
            "fvg_not_in_displacement_leg": "fvg_before_sweep",
            "fvg_mitigation_or_invalidation_failed": "fvg_invalidated",
            "rr2_too_low": "target_too_close",
            "target_realism_fails_after_costs": "execution_cost_too_high",
            "nearby_opposing_imbalance_or_obstacle": "opposing_obstruction_too_close",
            "news_risk": "news_risk_high",
            "continuation_missing_impulse": "continuation_no_active_impulse",
            "deep_retrace": "continuation_retrace_too_deep",
            "strict_requires_external": "rule_only_live_blocked",
            "missing_confirmation:not_armed": "po3_state_invalid",
            "derivatives_short_disabled": "derivatives_short_disabled",
            "liquidation_too_close": "liquidation_too_close",
            "liquidation_before_stop": "liquidation_before_stop",
            "mark_last_deviation_too_high": "mark_last_deviation_too_high",
            "adverse_funding_window": "adverse_funding_window",
            "anti_flip_guard_blocked": "anti_flip_guard_blocked",
        }
        if token.startswith("missing_confirmation:"):
            return token.split(":", 1)[1] or "po3_state_invalid"
        if token.startswith("touch_state="):
            return "fvg_invalidated"
        return mapping.get(token, token)

    def build_payload(self, plans: list[TradePlan]) -> dict[str, Any]:
        if not plans:
            return {}
        plan = plans[0]
        risk_dist = abs(plan.entry_est - plan.sl)
        rr2 = abs(plan.tp2 - plan.entry_est) / risk_dist if risk_dist > 0 else 0.0
        liquidity_rr = 0.0
        if risk_dist > 0 and plan.po3.liquidity_target > 0:
            reward = plan.po3.liquidity_target - plan.entry_est if plan.is_buy else plan.entry_est - plan.po3.liquidity_target
            if reward > 0:
                liquidity_rr = reward / risk_dist
        snapshot_metadata = self._snapshot_metadata_payload(plan)
        payload: dict[str, Any] = {
            "id": plan.req_id,
            "symbol": plan.symbol,
            "direction": "long" if plan.is_buy else "short",
            "is_buy": plan.is_buy,
            "product_mode": plan.product_mode,
            "product_category": plan.product_category,
            "order_intent": plan.order_intent,
            "position_side": plan.position_side,
            "position_idx": plan.position_idx,
            "leverage": plan.leverage,
            "margin_mode": plan.margin_mode,
            "liquidation_distance_r": plan.liquidation_distance_r,
            "funding_rate": plan.funding_rate,
            "minutes_to_funding": plan.minutes_to_funding,
            "mark_last_deviation_pct": plan.mark_last_deviation_pct,
            "reduce_only_exit_plan": plan.reduce_only_exit_plan,
            "tpsl_mode": plan.tp_sl_mode,
            "candidate_count": len(plans),
            "deterministic_final_authority": True,
            "configured_stop_model": str(getattr(self.config, "stop_model", "") or plan.stop_model or ""),
            "snapshot_policy": self._snapshot_policy(),
            "snapshot_metadata": snapshot_metadata,
            "audit_instructions": (
                "For derivatives mode, audit liquidation distance, funding window, mark/last deviation, "
                "position side, and whether TP/SL protection is realistic. Do not approve trades where "
                "the strategy stop is beyond or too close to liquidation. Do not approve accidental position flips. "
                "AI must not decide leverage; leverage is config/risk-engine controlled. Keep the PO3/FVG narrative audit intact. "
                "Do not reject solely because a configured stop model is named structural_sweep, structural_swing, or fvg_edge; "
                "judge the actual entry, SL, TP, RR, obstacle distance, cost in R, and whether the narrative remains valid. "
                "Treat an opposing imbalance before target as risk context unless the deterministic payload marks it as a hard block."
            ),
            "po3": {
                "po3_type": plan.po3.po3_type,
                "po3_subtype": getattr(plan, "po3_subtype", "") or plan.po3.po3_subtype,
                "po3_discovery_tier": plan.po3.po3_discovery_tier,
                "po3_execution_tier": plan.po3.po3_execution_tier,
                "tier_penalty_reason": plan.po3.tier_penalty_reason,
                "tier_allowed_for_watchlist": plan.po3.tier_allowed_for_watchlist,
                "tier_allowed_for_execution": plan.po3.tier_allowed_for_execution,
                "po3_state": plan.po3.po3_state,
                "po3_state_reason": plan.po3.po3_state_reason,
                "final_setup_class": plan.po3.final_setup_class,
                "has_sweep": plan.po3.has_sweep,
                "has_displacement": plan.po3.has_displacement,
                "has_bos": plan.po3.has_bos,
                "t_sweep": plan.po3.t_sweep,
                "t_disp": plan.po3.t_disp,
                "t_bos": plan.po3.t_bos,
                "source_context": {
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
                },
                "dr_high": plan.po3.dr_high,
                "dr_low": plan.po3.dr_low,
                "dr_mid": plan.po3.dr_mid,
                "dealing_range_kind": plan.po3.dealing_range_kind,
                "dealing_range_source_score": plan.po3.dealing_range_source_score,
                "dealing_range_selection_reason": plan.po3.dealing_range_selection_reason,
                "dr_quality_score": plan.po3.dr_quality_score,
                "dr_width_atr": plan.po3.dr_width_atr,
                "dr_touch_count": plan.po3.dr_touch_count,
                "dr_compression_score": plan.po3.dr_compression_score,
                "dr_session_relevance_score": plan.po3.dr_session_relevance_score,
                "dr_overlap_score": plan.po3.dr_overlap_score,
                "manip_low": plan.po3.manip_low,
                "manip_high": plan.po3.manip_high,
                "bos_level": plan.po3.bos_level,
                "sweep_strength": plan.po3.sweep_strength,
                "sweep_side": plan.po3.sweep_side,
                "sweep_class": plan.po3.sweep_class,
                "sweep_penetration_ticks": plan.po3.sweep_penetration_ticks,
                "sweep_penetration_atr": plan.po3.sweep_penetration_atr,
                "sweep_close_reclaim_frac": plan.po3.sweep_close_reclaim_frac,
                "sweep_wick_ratio": plan.po3.sweep_wick_ratio,
                "sweep_volume_ratio": plan.po3.sweep_volume_ratio,
                "sweep_session_name": plan.po3.sweep_session_name,
                "sweep_in_killzone": plan.po3.sweep_in_killzone,
                "sweep_quality_score": plan.po3.sweep_quality_score,
                "sweep_penalty_reason": plan.po3.sweep_penalty_reason,
                "structure_type": plan.po3.structure_type,
                "structure_grade": plan.po3.structure_grade,
                "structure_break_level": plan.po3.structure_break_level,
                "structure_break_close_distance": plan.po3.structure_break_close_distance,
                "structure_break_body_fraction": plan.po3.structure_break_body_fraction,
                "structure_followthrough_score": plan.po3.structure_followthrough_score,
                "structure_quality_score": plan.po3.structure_quality_score,
                "htf_structure_type": plan.po3.htf_structure_type,
                "ltf_structure_type": plan.po3.ltf_structure_type,
                "internal_structure_confirmed": plan.po3.internal_structure_confirmed,
                "external_structure_confirmed": plan.po3.external_structure_confirmed,
                "session_name": plan.po3.session_name,
                "in_killzone": plan.po3.in_killzone,
                "session_template": plan.po3.session_template,
                "session_template_score": plan.po3.session_template_score,
                "session_start": plan.po3.session_start,
                "session_end": plan.po3.session_end,
                "session_expiry_ts": plan.po3.session_expiry_ts,
                "session_high": plan.po3.session_high,
                "session_low": plan.po3.session_low,
                "asia_high": plan.po3.asia_high,
                "asia_low": plan.po3.asia_low,
                "london_high": plan.po3.london_high,
                "london_low": plan.po3.london_low,
                "newyork_high": plan.po3.newyork_high,
                "newyork_low": plan.po3.newyork_low,
                "prev_day_high": plan.po3.prev_day_high,
                "prev_day_low": plan.po3.prev_day_low,
                "prev_week_high": plan.po3.prev_week_high,
                "prev_week_low": plan.po3.prev_week_low,
                "liquidity_target": plan.po3.liquidity_target,
                "liquidity_target_high": plan.po3.liquidity_target_high,
                "liquidity_kind": plan.po3.liquidity_kind,
                "liquidity_scope": plan.po3.liquidity_scope,
                "liquidity_target_role": plan.po3.liquidity_target_role,
                "liquidity_cluster_count": plan.po3.liquidity_cluster_count,
                "target_objects": plan.po3.target_objects[:6],
                "htf_mss": plan.po3.htf_mss,
                "htf_choch": plan.po3.htf_choch,
                "htf_bias_state": plan.po3.htf_bias_state,
                "d1_bias": plan.po3.d1_bias,
                "h4_bias": plan.po3.h4_bias,
                "h1_bias": plan.po3.h1_bias,
                "htf_alignment_score": plan.po3.htf_alignment_score,
                "ltf_bos": plan.po3.ltf_bos,
                "ltf_mss": plan.po3.ltf_mss,
                "ltf_choch": plan.po3.ltf_choch,
                "ltf_structure_time": plan.po3.ltf_structure_time,
                "ltf_structure_level": plan.po3.ltf_structure_level,
                "entry_model": plan.po3.entry_model,
                "target_model": plan.po3.target_model,
                "target_story": plan.po3.target_story,
                "target_ladder": plan.po3.target_ladder,
                "session_target_ladder": plan.po3.session_target_ladder,
                "invalidation_rule": plan.po3.invalidation_rule,
                "ote_required": plan.po3.ote_required,
                "ote_low": plan.po3.ote_low,
                "ote_high": plan.po3.ote_high,
                "current_stage": plan.po3.current_stage,
                "previous_stage": plan.po3.previous_stage or plan.previous_stage,
                "stage_transition_reason": plan.po3.stage_transition_reason or plan.stage_transition_reason,
                "stage_history": plan.po3.stage_history,
                "swing_low": plan.po3.swing_low,
                "swing_high": plan.po3.swing_high,
                "active_impulse_confirmed": plan.po3.active_impulse_confirmed,
                "active_impulse_score": plan.po3.active_impulse_score,
                "active_impulse_bars": plan.po3.active_impulse_bars,
                "active_impulse": plan.po3.active_impulse,
                "impulse_followthrough_atr": plan.po3.impulse_followthrough_atr,
                "impulse_retrace_frac": plan.po3.impulse_retrace_frac,
                "displacement_leg": plan.po3.displacement_leg,
                "displacement_reject_codes": plan.po3.displacement_reject_codes,
                "obstacle_levels": plan.po3.obstacle_levels[:5],
            },
            "regime": {
                "atr_pct": plan.atr_pct,
                "htf_alignment_score": plan.po3.htf_alignment_score,
                "trend_strength": plan.trend_strength,
                "trend_slope_pct": plan.trend_slope_pct,
                "adx_value": plan.adx_value,
                "adr_pct": plan.adr_pct,
                "session_vol_ratio": plan.session_vol_ratio,
                "session_vol_ratio_normalized": plan.session_vol_ratio_normalized,
                "vwap_dist_atr": plan.vwap_dist_atr,
                "compression_score": plan.compression_score,
                "expansion_score": plan.expansion_score,
                "news_risk": plan.news_risk,
                "adverse_context_score": plan.adverse_context_score,
            },
            "plan": {
                "setup_id": plan.setup_id,
                "fvg_id": plan.fvg_id,
                "candidate_id": plan.candidate_id,
                "product_mode": plan.product_mode,
                "product_category": plan.product_category,
                "order_intent": plan.order_intent,
                "position_side": plan.position_side,
                "position_idx": plan.position_idx,
                "leverage": plan.leverage,
                "margin_mode": plan.margin_mode,
                "liquidation_price_est": plan.liquidation_price_est,
                "liquidation_distance_r": plan.liquidation_distance_r,
                "liquidation_distance_pct": plan.liquidation_distance_pct,
                "funding_rate": plan.funding_rate,
                "next_funding_time": plan.next_funding_time,
                "minutes_to_funding": plan.minutes_to_funding,
                "funding_risk_score": plan.funding_risk_score,
                "mark_price_at_signal": plan.mark_price_at_signal,
                "index_price_at_signal": plan.index_price_at_signal,
                "mark_last_deviation_pct": plan.mark_last_deviation_pct,
                "reduce_only_exit_plan": plan.reduce_only_exit_plan,
                "tpsl_mode": plan.tp_sl_mode,
                "lineage_root_id": plan.lineage_root_id,
                "setup_family": plan.setup_family,
                "setup_branch": plan.setup_branch,
                "fvg_execution_class": plan.fvg_execution_class,
                "setup_class": plan.setup_class,
                "entry_est": plan.entry_est,
                "entry_zone_low": plan.entry_zone_low,
                "entry_zone_high": plan.entry_zone_high,
                "preferred_entry": plan.preferred_entry,
                "acceptable_entry": plan.acceptable_entry,
                "invalid_entry": plan.invalid_entry,
                "entry_tolerance_r": plan.entry_tolerance_r,
                "entry_model": plan.entry_model,
                "tp_model": plan.tp_model,
                "target_source": plan.target_source,
                "target_source_rank": plan.target_source_rank,
                "target_object": plan.target_object,
                "target_capped": plan.target_capped,
                "target_effective_reward": plan.target_effective_reward,
                "target_obstacle_kind": plan.target_obstacle_kind,
                "sl": plan.sl,
                "stop_model": plan.stop_model,
                "stop_source": plan.stop_source,
                "structural_invalidation_price": plan.structural_invalidation_price,
                "structural_invalidation_source": plan.structural_invalidation_source,
                "stop_reason": plan.stop_reason,
                "stop_adjustment_reason": plan.stop_adjustment_reason,
                "stop_adjustment_amount": plan.stop_adjustment_amount,
                "stop_quality_category": plan.stop_quality_category,
                "stop_quality_score": plan.stop_quality_score,
                "stop_min_distance": plan.stop_min_distance,
                "stop_noise_band": plan.stop_noise_band,
                "tp1": plan.tp1,
                "tp2": plan.tp2,
                "tp1_model": plan.tp1_model,
                "tp1_source": plan.tp1_source,
                "tp1_noise_guard_pass": plan.tp1_noise_guard_pass,
                "rr2": rr2,
                "effective_rr": plan.effective_rr,
                "setup_score": plan.setup_score,
                "target_quality_score": plan.target_quality_score,
                "branch_quality_score": plan.branch_quality_score,
                "branch_quality_reason": plan.branch_quality_reason,
                "expected_value_r": plan.expected_value_r,
                "expected_win_rate": plan.expected_win_rate,
                "liquidity_rr": liquidity_rr,
                "execution_cost_r": plan.execution_cost_r,
                "estimated_execution_cost_price": plan.estimated_execution_cost_price,
                "slippage_penalty_r": plan.slippage_penalty_r,
                "commission_cost_r": plan.commission_cost_r,
                "obstacle_r": plan.obstacle_r,
                "target_story": plan.target_story,
                "ote_state": plan.ote_state,
                "ote_zone_low": plan.ote_zone_low,
                "ote_zone_high": plan.ote_zone_high,
                "ote_drift_r": plan.ote_drift_r,
                "management_profile": plan.management_profile,
                "expected_duration_class": plan.expected_duration_class,
                "duration_reason": plan.duration_reason,
                "be_trigger_reason": plan.be_trigger_reason,
                "be_block_reason": plan.be_block_reason,
                "trailing_source": plan.trailing_source,
                "trailing_reason": plan.trailing_reason,
                "runner": plan.runner,
                "runner_filter_pass": plan.runner_filter_pass,
                "runner_reason": plan.runner_reason,
                "sequence_quality_score": plan.sequence_quality_score,
                "history_tp_r_hint": plan.history_tp_r_hint,
                "history_sl_r_hint": plan.history_sl_r_hint,
                "deterministic_block_reason": plan.deterministic_block_reason,
                "deterministic_block_codes": plan.deterministic_block_codes,
                "event_risk_class": plan.event_risk_class,
                "event_name": plan.event_name or plan.news_event_name,
                "minutes_to_event": plan.minutes_to_event or plan.news_minutes_to_event,
                "minutes_after_event": plan.minutes_after_event or plan.news_minutes_after_event,
                "affected_symbols": plan.affected_symbols or plan.news_affected_symbols,
                "volatility_profile": plan.volatility_profile,
                "news_event_name": plan.news_event_name,
                "vwap_mode": plan.vwap_mode,
                "vwap_value": plan.vwap_value,
                "vwap_reclaim_state": plan.vwap_reclaim_state,
                "premium_discount_zone": plan.premium_discount_zone,
                "bias_transition_state": plan.bias_transition_state,
                "target_ladder_attempts": plan.target_ladder_attempts,
                "scheduler_components": plan.scheduler_components,
                "previous_candidate_id": plan.previous_candidate_id,
                "replacement_reason": plan.replacement_reason,
                "candidate_redundancy_group": plan.candidate_redundancy_group,
                "candidate_rank_reason": plan.candidate_rank_reason,
            },
            "history": {
                "lookback_days": plan.history_lookback_days,
                "trade_count": plan.history_trade_count,
                "effective_trade_count": plan.history_effective_trade_count,
                "win_rate": plan.history_win_rate,
                "win_rate_shrunk": plan.history_win_rate_shrunk,
                "avg_r": plan.history_avg_r,
                "avg_mfe_r": plan.history_avg_mfe_r,
                "avg_mae_r": plan.history_avg_mae_r,
                "tp_r_hint": plan.history_tp_r_hint,
                "sl_r_hint": plan.history_sl_r_hint,
                "risk_multiplier": plan.history_risk_multiplier,
                "scope": plan.history_scope,
                "sample_age_days": plan.history_sample_age_days,
                "oos_trade_count": plan.history_oos_trade_count,
                "oos_win_rate": plan.history_oos_win_rate,
                "oos_avg_r": plan.history_oos_avg_r,
                "validation_ok": plan.history_validation_ok,
            },
            "portfolio": {
                "cluster_size": plan.portfolio_cluster_size,
                "max_correlation": plan.max_portfolio_correlation,
                "rank": plan.portfolio_rank,
                "cluster": plan.portfolio_cluster,
                "correlated_symbols": plan.portfolio_correlated_symbols,
                "usd_exposure_key": plan.portfolio_usd_exposure_key,
                "usd_exposure_value": plan.portfolio_usd_exposure_value,
                "asset_cluster": plan.portfolio_asset_cluster,
                "session_bucket": plan.portfolio_session_bucket,
                "scheduler_score": plan.scheduler_score,
                "scheduler_action": plan.scheduler_action,
                "scheduler_reason": plan.scheduler_reason,
                "scheduler_components": plan.scheduler_components,
                "factor_bucket": plan.portfolio_factor_bucket,
                "factor_beta_btc": plan.factor_beta_btc,
                "factor_beta_eth": plan.factor_beta_eth,
                "factor_exposure_score": plan.factor_exposure_score,
                "regime_cap": plan.portfolio_regime_cap,
                "cluster_block_reason": plan.cluster_block_reason,
                "setup_family_exposure": plan.setup_family_exposure,
                "setup_family_cap_reason": plan.setup_family_cap_reason,
            },
            "watchlist": {
                "armed": plan.armed,
                "mid_touched": plan.mid_touched,
                "b50_touched": plan.b50_touched,
                "bars_waited": plan.bars_waited,
                "last_confirm_bar_time": plan.last_confirm_bar_time,
                "watchlist_added_at": plan.watchlist_added_at,
                "armed_at": plan.armed_at,
                "current_stage": plan.current_stage,
            },
            "snapshots": (
                {
                    "enabled": False,
                    "required": False,
                    "reason": "snapshots_disabled_by_config",
                }
                if self._snapshots_disabled()
                else {
                    "enabled": True,
                    "required": bool(self.config.require_snapshots) if self.config is not None else False,
                    "htf_path": plan.snapshot_htf_path,
                    "ltf_path": plan.snapshot_ltf_path,
                    "context": plan.snapshot_context,
                    "metadata": snapshot_metadata,
                    "vision_invalid": plan.vision_invalid,
                    "vision_reason": plan.vision_reason,
                    "vision_confidence": plan.vision_confidence,
                    "vision_model_version": plan.vision_model_version,
                    "vision_shadow_only_reason": plan.vision_shadow_only_reason,
                    "detected_entry_zone": plan.vision_detected_entry_zone,
                }
            ),
            "fvg": {
                "fvg_id": plan.fvg_id,
                "t_form": plan.fvg.t_form,
                "lower": plan.fvg.lower,
                "upper": plan.fvg.upper,
                "mid": plan.fvg.mid,
                "score": plan.fvg.score,
                "fvg_subtype": plan.fvg.fvg_subtype,
                "execution_class": plan.fvg.execution_class,
                "fvg_age_bars": plan.fvg.fvg_age_bars,
                "fvg_age_minutes": plan.fvg.fvg_age_minutes,
                "fvg_stale_limit_bars": plan.fvg.fvg_stale_limit_bars,
                "fvg_stale_reason": plan.fvg.fvg_stale_reason,
                "fvg_cluster_id": plan.fvg.fvg_cluster_id,
                "fvg_cluster_rank": plan.fvg.fvg_cluster_rank,
                "fvg_overlap_frac": plan.fvg.fvg_overlap_frac,
                "fvg_sweep_time": plan.fvg.fvg_sweep_time,
                "fvg_displacement_time": plan.fvg.fvg_displacement_time,
                "impulse_leg_start": plan.fvg.impulse_leg_start,
                "impulse_leg_end": plan.fvg.impulse_leg_end,
                "inverse_fvg": plan.fvg.inverse_fvg,
                "inverse_retest_valid": plan.fvg.inverse_retest_valid,
                "inverse_retest_quality": plan.fvg.inverse_retest_quality,
                "breaker_high": plan.fvg.breaker_high,
                "breaker_low": plan.fvg.breaker_low,
                "breaker_valid": plan.fvg.breaker_valid,
                "breaker_retest_depth": plan.fvg.breaker_retest_depth,
                "breaker_retest_reclaim": plan.fvg.breaker_retest_reclaim,
                "breaker_retest_quality": plan.fvg.breaker_retest_quality,
                "is_reversal": plan.fvg.is_reversal,
                "is_continuation": plan.fvg.is_continuation,
                "touch_state": plan.fvg.touch_state,
                "mitigation_state": plan.fvg.mitigation_state,
                "touch_depth_frac": plan.fvg.touch_depth_frac,
                "fvg_touch_depth_frac": plan.fvg.fvg_touch_depth_frac,
                "fvg_mitigation_quality": plan.fvg.fvg_mitigation_quality,
                "fvg_tradable_after_touch": plan.fvg.fvg_tradable_after_touch,
                "fallback_used": plan.fvg.fallback_used,
                "fallback_reason": plan.fvg.fallback_reason,
                "fvg_fallback_penalty": plan.fvg.fvg_fallback_penalty,
                "invalidated": plan.fvg.invalidated,
                "entry_invalid": plan.fvg.touch_state in {"invalidated", "deep_filled"} or plan.fvg.mitigation_state in {"fully_mitigated", "structure_invalidated"},
                "structure_invalidated": plan.fvg.mitigation_state == "structure_invalidated" or plan.fvg.invalidated,
                "invalidation_reason": plan.invalidation_reason,
                "htf_overlap_score": plan.fvg.htf_overlap_score,
                "nesting_score": plan.fvg.nesting_score,
                "impulse_leg_score": plan.fvg.impulse_leg_score,
                "premium_discount_score": plan.fvg.premium_discount_score,
                "origin_score": plan.fvg.origin_score,
                "cleanliness_score": plan.fvg.cleanliness_score,
                "age_score": plan.fvg.age_score,
                "retest_score": plan.fvg.retest_score,
                "continuation_score": plan.fvg.continuation_score,
                "reversal_score": plan.fvg.reversal_score,
                "displacement_candle_score": plan.fvg.displacement_candle_score,
                "middle_candle_body_score": plan.fvg.middle_candle_body_score,
                "volume_impulse_score": plan.fvg.volume_impulse_score,
                "gap_width_atr_score": plan.fvg.gap_width_atr_score,
                "opposing_obstruction_score": plan.fvg.opposing_obstruction_score,
                "entry_models": plan.fvg.entry_models,
            },
            "story": {
                "accumulation": {
                    "range_high": plan.po3.dr_high,
                    "range_low": plan.po3.dr_low,
                    "range_mid": plan.po3.dr_mid,
                },
                "manipulation": {
                    "time": plan.po3.t_sweep,
                    "toward_sellside": plan.is_buy,
                    "strength": plan.po3.sweep_strength,
                },
                "distribution": {
                    "time": plan.po3.t_bos,
                    "bos_level": plan.po3.bos_level,
                    "target": plan.po3.liquidity_target,
                    "target_is_high": plan.po3.liquidity_target_high,
                    "target_kind": plan.po3.liquidity_kind,
                    "cluster_count": plan.po3.liquidity_cluster_count,
                },
            },
        }
        payload["candidates"] = []
        for idx, candidate in enumerate(plans):
            candidate_risk = abs(candidate.entry_est - candidate.sl)
            candidate_rr2 = abs(candidate.tp2 - candidate.entry_est) / candidate_risk if candidate_risk > 0 else 0.0
            candidate_liq_rr = 0.0
            if candidate_risk > 0 and candidate.po3.liquidity_target > 0:
                reward = candidate.po3.liquidity_target - candidate.entry_est if candidate.is_buy else candidate.entry_est - candidate.po3.liquidity_target
                if reward > 0:
                    candidate_liq_rr = reward / candidate_risk
            payload["candidates"].append(
                {
                    "candidate_index": candidate.candidate_index,
                    "candidate_count": candidate.candidate_count,
                    "candidate_id": candidate.candidate_id,
                    "setup_id": candidate.setup_id,
                    "fvg_id": candidate.fvg_id,
                    "lineage_root_id": candidate.lineage_root_id,
                    "product_mode": candidate.product_mode,
                    "product_category": candidate.product_category,
                    "order_intent": candidate.order_intent,
                    "position_side": candidate.position_side,
                    "position_idx": candidate.position_idx,
                    "leverage": candidate.leverage,
                    "margin_mode": candidate.margin_mode,
                    "liquidation_distance_r": candidate.liquidation_distance_r,
                    "funding_rate": candidate.funding_rate,
                    "minutes_to_funding": candidate.minutes_to_funding,
                    "mark_last_deviation_pct": candidate.mark_last_deviation_pct,
                    "reduce_only_exit_plan": candidate.reduce_only_exit_plan,
                    "tpsl_mode": candidate.tp_sl_mode,
                    "setup_family": candidate.setup_family,
                    "setup_branch": candidate.setup_branch,
                    "setup_class": candidate.setup_class,
                    "entry_model": candidate.entry_model,
                    "tp_model": candidate.tp_model,
                    "target_source": candidate.target_source,
                    "target_source_rank": candidate.target_source_rank,
                    "target_object": candidate.target_object,
                    "target_ladder_attempts": candidate.target_ladder_attempts,
                    "target_capped": candidate.target_capped,
                    "target_effective_reward": candidate.target_effective_reward,
                    "target_obstacle_kind": candidate.target_obstacle_kind,
                    "entry_est": candidate.entry_est,
                    "entry_zone_low": candidate.entry_zone_low,
                    "entry_zone_high": candidate.entry_zone_high,
                    "entry_tolerance_r": candidate.entry_tolerance_r,
                    "sl": candidate.sl,
                    "stop_model": candidate.stop_model,
                    "stop_source": candidate.stop_source,
                    "stop_reason": candidate.stop_reason,
                    "stop_model_reason": candidate.stop_model_reason,
                    "stop_quality_category": candidate.stop_quality_category,
                    "stop_quality_score": candidate.stop_quality_score,
                    "stop_min_distance": candidate.stop_min_distance,
                    "stop_noise_band": candidate.stop_noise_band,
                    "tp1": candidate.tp1,
                    "tp2": candidate.tp2,
                    "tp1_model": candidate.tp1_model,
                    "tp1_source": candidate.tp1_source,
                    "tp1_noise_guard_pass": candidate.tp1_noise_guard_pass,
                    "rr2": candidate_rr2,
                    "effective_rr": candidate.effective_rr,
                    "liquidity_rr": candidate_liq_rr,
                    "setup_score": candidate.setup_score,
                    "family_min_score": candidate.family_min_score,
                    "family_score_pass": candidate.family_score_pass,
                    "family_min_reason": candidate.family_min_reason,
                    "required_rr2_by_branch": candidate.required_rr2_by_branch,
                    "required_rr2_reason": candidate.required_rr2_reason,
                    "target_quality_score": candidate.target_quality_score,
                    "branch_quality_score": candidate.branch_quality_score,
                    "branch_quality_reason": candidate.branch_quality_reason,
                    "exploration_mode": candidate.exploration_mode,
                    "exploration_reason": candidate.exploration_reason,
                    "evidence_sample_count": candidate.evidence_sample_count,
                    "conflicting_context_summary": candidate.conflicting_context_summary,
                    "event_risk_class": candidate.event_risk_class,
                    "event_name": candidate.event_name or candidate.news_event_name,
                    "minutes_to_event": candidate.minutes_to_event or candidate.news_minutes_to_event,
                    "minutes_after_event": candidate.minutes_after_event or candidate.news_minutes_after_event,
                    "affected_symbols": candidate.affected_symbols or candidate.news_affected_symbols,
                    "volatility_profile": candidate.volatility_profile,
                    "vwap_mode": candidate.vwap_mode,
                    "vwap_reclaim_state": candidate.vwap_reclaim_state,
                    "expected_duration_class": candidate.expected_duration_class,
                    "management_profile": candidate.management_profile,
                    "be_trigger_reason": candidate.be_trigger_reason,
                    "be_block_reason": candidate.be_block_reason,
                    "trailing_source": candidate.trailing_source,
                    "trailing_reason": candidate.trailing_reason,
                    "expected_value_r": candidate.expected_value_r,
                    "expected_win_rate": candidate.expected_win_rate,
                    "execution_cost_r": candidate.execution_cost_r,
                    "adverse_context_score": candidate.adverse_context_score,
                    "obstacle_r": candidate.obstacle_r,
                    "ote_state": candidate.ote_state,
                    "ote_zone_low": candidate.ote_zone_low,
                    "ote_zone_high": candidate.ote_zone_high,
                    "ote_drift_r": candidate.ote_drift_r,
                    "management_profile": candidate.management_profile,
                    "runner": candidate.runner,
                    "runner_filter_pass": candidate.runner_filter_pass,
                    "runner_reason": candidate.runner_reason,
                    "sequence_quality_score": candidate.sequence_quality_score,
                    "fvg_lower": candidate.fvg.lower,
                    "fvg_upper": candidate.fvg.upper,
                    "fvg_mid": candidate.fvg.mid,
                    "fvg_execution_class": candidate.fvg_execution_class,
                    "fvg_is_reversal": candidate.fvg.is_reversal,
                    "fvg_is_continuation": candidate.fvg.is_continuation,
                    "fvg_score": candidate.fvg.score,
                    "fvg_touch_state": candidate.fvg.touch_state,
                    "fvg_mitigation_state": candidate.fvg.mitigation_state,
                    "fvg_invalidated": candidate.fvg.invalidated,
                    "fvg_touch_depth_frac": candidate.fvg.touch_depth_frac,
                    "fvg_mitigation_quality": candidate.fvg.fvg_mitigation_quality,
                    "fvg_tradable_after_touch": candidate.fvg.fvg_tradable_after_touch,
                    "fvg_fallback_used": candidate.fvg.fallback_used,
                    "fvg_fallback_reason": candidate.fvg.fallback_reason,
                    "fvg_fallback_penalty": candidate.fvg.fvg_fallback_penalty,
                    "origin_score": candidate.fvg.origin_score,
                    "cleanliness_score": candidate.fvg.cleanliness_score,
                    "age_score": candidate.fvg.age_score,
                    "nesting_score": candidate.fvg.nesting_score,
                    "htf_overlap_score": candidate.fvg.htf_overlap_score,
                    "retest_score": candidate.fvg.retest_score,
                    "impulse_leg_score": candidate.fvg.impulse_leg_score,
                    "premium_discount_score": candidate.fvg.premium_discount_score,
                    "entry_models": candidate.fvg.entry_models,
                    "po3_type": candidate.po3_type,
                    "session_template": candidate.session_template,
                    "htf_bias_state": candidate.htf_bias_state,
                    "history_win_rate": candidate.history_win_rate,
                    "history_trade_count": candidate.history_trade_count,
                    "portfolio_rank": candidate.portfolio_rank,
                    "portfolio_cluster": candidate.portfolio_cluster,
                    "portfolio_correlated_symbols": candidate.portfolio_correlated_symbols,
                    "portfolio_usd_exposure_key": candidate.portfolio_usd_exposure_key,
                    "portfolio_usd_exposure_value": candidate.portfolio_usd_exposure_value,
                    "portfolio_asset_cluster": candidate.portfolio_asset_cluster,
                    "portfolio_factor_bucket": candidate.portfolio_factor_bucket,
                    "factor_beta_btc": candidate.factor_beta_btc,
                    "factor_beta_eth": candidate.factor_beta_eth,
                    "factor_exposure_score": candidate.factor_exposure_score,
                    "portfolio_session_bucket": candidate.portfolio_session_bucket,
                    "scheduler_score": candidate.scheduler_score,
                    "scheduler_action": candidate.scheduler_action,
                    "scheduler_reason": candidate.scheduler_reason,
                    "scheduler_components": candidate.scheduler_components,
                    "candidate_redundancy_group": candidate.candidate_redundancy_group,
                    "candidate_rank_reason": candidate.candidate_rank_reason,
                    "snapshot_context": candidate.snapshot_context,
                    "vision_invalid": candidate.vision_invalid,
                    "vision_reason": candidate.vision_reason,
                    "vision_confidence": candidate.vision_confidence,
                    "vision_model_version": candidate.vision_model_version,
                    "vision_detected_entry_zone": candidate.vision_detected_entry_zone,
                }
            )
        return payload

    def _fallback_candidate(self, plan: TradePlan) -> tuple[float, float, list[str]]:
        risk = abs(plan.entry_est - plan.sl)
        rr2 = abs(plan.tp2 - plan.entry_est) / risk if risk > 0 else 0.0
        score = 1.8
        penalties = 0.0
        notes: list[str] = []
        score += min(2.6, max(0.0, plan.setup_score) / 45.0)
        score += min(1.7, max(0.0, plan.fvg.score) / 42.0)
        score += min(1.1, max(0.0, plan.trend_strength) * 1.4)
        score += min(0.9, max(0.0, plan.adx_value) / 30.0)
        score += min(1.0, max(0.0, rr2) / 2.5)
        score += min(0.8, max(0.0, plan.history_avg_r))
        if plan.history_validation_ok:
            score += 0.45
            notes.append("validated_history")
        if plan.po3.active_impulse_confirmed:
            score += 0.45
            notes.append("impulse_confirmed")
        if plan.po3.has_displacement:
            score += 0.30
        elif plan.po3.valid:
            penalties += 1.2
            notes.append("missing_displacement")
        if plan.po3.has_bos:
            score += 0.25
        elif plan.po3.valid and not (plan.po3.htf_mss or plan.po3.htf_choch):
            penalties += 1.0
            notes.append("missing_bos_mss_after_displacement")
        if plan.po3.in_killzone:
            score += 0.20
        if plan.po3.valid and (not plan.po3.has_sweep or not plan.po3.sweep_side):
            penalties += 1.2
            notes.append("real_liquidity_sweep_not_proven")
        if self.config is not None and self.config.require_fvg_after_disp and plan.po3.t_disp > 0 and plan.fvg.t_form > 0 and plan.fvg.t_form < plan.po3.t_disp:
            penalties += 1.1
            notes.append("fvg_not_in_displacement_leg")
        if plan.fvg.touch_state in {"untouched", "edge_touched"}:
            score += 0.20
        elif plan.fvg.touch_state in {"mid_touched", "deep_filled", "invalidated"}:
            score -= 0.35
            notes.append(f"touch_state={plan.fvg.touch_state}")
        if plan.fvg.invalidated or plan.fvg.mitigation_state in {"fully_mitigated", "structure_invalidated"}:
            penalties += 2.0
            notes.append("fvg_mitigation_or_invalidation_failed")
        if rr2 < 1.0:
            penalties += 1.6
            notes.append("rr2_too_low")
        if plan.execution_cost_r > 0 and self.config is not None and plan.execution_cost_r > self.config.execution_max_cost_r:
            penalties += 1.4
            notes.append("target_realism_fails_after_costs")
        if plan.target_obstacle_kind or (plan.obstacle_r > 0 and self.config is not None and plan.obstacle_r < self.config.execution_min_obstacle_r):
            penalties += 1.0
            notes.append("nearby_opposing_imbalance_or_obstacle")
        if plan.news_risk >= 1.0:
            penalties += 2.5
            notes.append("news_risk")
        if plan.product_mode == "derivatives":
            if plan.order_intent == "OPEN_SHORT" and self.config is not None and not self.config.derivatives_allow_shorts:
                penalties += 3.0
                notes.append("derivatives_short_disabled")
            if plan.liquidation_distance_r > 0 and self.config is not None and plan.liquidation_distance_r < self.config.derivatives_min_liquidation_distance_r:
                penalties += 3.0
                notes.append("liquidation_too_close")
            if plan.liquidation_price_est > 0:
                if plan.position_side == "Long" and plan.sl <= plan.liquidation_price_est:
                    penalties += 3.0
                    notes.append("liquidation_before_stop")
                if plan.position_side == "Short" and plan.sl >= plan.liquidation_price_est:
                    penalties += 3.0
                    notes.append("liquidation_before_stop")
            if self.config is not None and abs(plan.mark_last_deviation_pct) > self.config.derivatives_max_mark_last_deviation_pct:
                penalties += 2.0
                notes.append("mark_last_deviation_too_high")
            if self.config is not None and self.config.derivatives_funding_filter_enable:
                adverse = (
                    plan.position_side == "Long" and plan.funding_rate > self.config.derivatives_max_adverse_funding_rate
                ) or (
                    plan.position_side == "Short" and plan.funding_rate < -self.config.derivatives_max_adverse_funding_rate
                )
                if adverse and 0 <= plan.minutes_to_funding <= self.config.derivatives_funding_block_minutes_before:
                    penalties += 2.5
                    notes.append("adverse_funding_window")
        if plan.vwap_dist_atr > 3.0:
            penalties += min(1.8, (plan.vwap_dist_atr - 3.0) * 0.15)
            notes.append("far_from_vwap")
        if plan.expansion_score < 0.60:
            penalties += 0.40
            notes.append("weak_expansion")
        if plan.po3.po3_type == "continuation":
            if not plan.po3.active_impulse_confirmed:
                penalties += 2.0
                notes.append("continuation_missing_impulse")
            if plan.po3.impulse_followthrough_atr < 0.25:
                penalties += 0.75
                notes.append("weak_followthrough")
            if plan.po3.impulse_retrace_frac > 0.80:
                penalties += 0.75
                notes.append("deep_retrace")
        if not plan.armed:
            notes.append("missing_confirmation:not_armed")
        if plan.current_stage and plan.current_stage not in {"entry_reclaim_confirmed", "entry_triggered", "confirmed", "ENTRY_ARMED", "EXECUTED"}:
            notes.append(f"narrative_state={plan.current_stage}")
        score = max(0.0, min(10.0, round(score - penalties, 2)))
        if score > 8.0:
            score = round(8.0 + (score - 8.0) * 0.35, 2)
        confidence = 0.28 + score * 0.05
        confidence += 0.03 if len(plan.fvg.entry_models) <= 2 else 0.0
        confidence -= min(0.12, penalties * 0.03)
        confidence = max(0.25, min(0.90, round(confidence, 2)))
        return score, confidence, notes

    @staticmethod
    def _is_local_rejection_note(note: str) -> bool:
        token = str(note or "").strip()
        if not token:
            return False
        if token.startswith("narrative_state="):
            return False
        if token in {"validated_history", "impulse_confirmed", "structure_confirmed", "active_impulse_confirmed"}:
            return False
        if token.startswith(("touch_state=untouched", "touch_state=edge_touched")):
            return False
        positive_prefixes = ("history_ok", "rr_ok", "target_ok", "regime_ok")
        if token.startswith(positive_prefixes):
            return False
        return True

    def _fallback_decision(
        self,
        plans: list[TradePlan],
        *,
        fallback_reason: str,
        error: str = "",
        external_available: bool = False,
    ) -> AiDecision:
        if not self._fallback_allowed():
            return AiDecision(
                ok=True,
                allow=False,
                score=0.0,
                chosen_index=0,
                confidence=0.0,
                reasons_json=json.dumps({"fallback": fallback_reason, "error": error or "fallback_disabled", "fallback_disabled": True}),
                source="ai_fail_closed",
                decision_source="ai_fail_closed",
                external_available=external_available,
                fallback_reason=fallback_reason,
                fallback_allowed=False,
            )
        if not plans:
            return AiDecision(
                ok=True,
                allow=False,
                score=0.0,
                chosen_index=0,
                confidence=0.0,
                reasons_json=json.dumps({"fallback": fallback_reason, "error": error or "no_candidates"}),
                source="fallback_ai",
                decision_source="fallback_ai",
                external_available=external_available,
                fallback_reason=fallback_reason,
                fallback_allowed=True,
            )
        scored: list[tuple[int, float, float, list[str]]] = []
        for idx, plan in enumerate(plans):
            score, confidence, notes = self._fallback_candidate(plan)
            scored.append((idx, score, confidence, notes))
        scored.sort(key=lambda item: (item[1], item[2], plans[item[0]].setup_score, plans[item[0]].fvg.score), reverse=True)
        idx, score, confidence, notes = scored[0]
        plan = plans[idx]
        risk = abs(plan.entry_est - plan.sl)
        rr2 = abs(plan.tp2 - plan.entry_est) / risk if risk > 0 else 0.0
        hard_block = (
            rr2 <= 0
            or plan.news_risk >= 1.0
            or (plan.po3.po3_type == "continuation" and not plan.po3.active_impulse_confirmed)
            or "real_liquidity_sweep_not_proven" in notes
            or "missing_displacement" in notes
            or "missing_bos_mss_after_displacement" in notes
            or "fvg_mitigation_or_invalidation_failed" in notes
            or "target_realism_fails_after_costs" in notes
        )
        allow = (not hard_block) and score >= 6.0 and confidence >= 0.58
        if (
            self.config is not None
            and self.config.ai_strict
            and self.config.ai_strict_requires_external
            and not external_available
        ):
            allow = False
            notes.append("strict_requires_external")
        missing_confirmations = [note.split(":", 1)[1] for note in notes if note.startswith("missing_confirmation:")]
        rejection_codes = [self._local_reject_code(note) for note in notes if self._is_local_rejection_note(note)]
        narrative_state = next((note.split("=", 1)[1] for note in notes if note.startswith("narrative_state=")), plan.current_stage or plan.po3.po3_state)
        invalidation_risks = [
            note
            for note in notes
            if note
            in {
                "news_risk",
                "nearby_opposing_imbalance_or_obstacle",
                "fvg_mitigation_or_invalidation_failed",
                "target_realism_fails_after_costs",
                "far_from_vwap",
            }
        ]
        return AiDecision(
            ok=True,
            allow=allow,
            score=score,
            chosen_index=idx,
            confidence=confidence,
            reasons_json=json.dumps(
                {
                    "fallback": fallback_reason,
                    "error": error,
                    "setup_score": round(plan.setup_score, 2),
                    "fvg_score": round(plan.fvg.score, 2),
                    "rr2": round(rr2, 2),
                    "vwap_dist_atr": round(plan.vwap_dist_atr, 2),
                    "history_avg_r": round(plan.history_avg_r, 2),
                    "history_validation_ok": bool(plan.history_validation_ok),
                    "notes": notes,
                    "rejection_codes": rejection_codes,
                    "narrative_state": narrative_state,
                    "invalidation_risks": invalidation_risks,
                    "missing_confirmations": missing_confirmations,
                    "suggested_risk_multiplier": round(max(0.0, min(1.0, plan.history_risk_multiplier)), 3),
                    "model_version": "bybit_po3_fallback_auditor_v2",
                }
            ),
            source="fallback_ai",
            decision_source="fallback_ai",
            external_available=external_available,
            fallback_reason=fallback_reason,
            fallback_score=score,
            fallback_risk_multiplier=max(0.0, min(1.0, plan.history_risk_multiplier)),
            fallback_allowed=True,
            rejection_codes=rejection_codes,
            narrative_state=narrative_state,
            invalidation_risks=invalidation_risks,
            missing_confirmations=missing_confirmations,
            suggested_risk_multiplier=max(0.0, min(1.0, plan.history_risk_multiplier)),
            model_version="bybit_po3_fallback_auditor_v2",
        )

    def evaluate(self, plans: list[TradePlan]) -> tuple[AiDecision, dict[str, Any]]:
        payload = self.build_payload(plans)
        symbol = plans[0].symbol if plans else "unknown_symbol"
        module = self._load_external_module()
        if module is None or not hasattr(module, "score_setup"):
            if not self._fallback_allowed():
                decision = AiDecision(
                    ok=True,
                    allow=False,
                    score=0.0,
                    chosen_index=0,
                    confidence=0.0,
                    reasons_json=json.dumps({"fallback": "missing_external_ai_gate", "error": "fallback_disabled"}),
                    source="ai_fail_closed",
                    decision_source="ai_fail_closed",
                    external_available=False,
                    fallback_reason="missing_external_ai_gate",
                    fallback_allowed=False,
                )
            else:
                decision = self._fallback_decision(plans, fallback_reason="missing_external_ai_gate", external_available=False)
            LOGGER.info(
                "%s AI gate [%s]: allow=%s score=%.2f confidence=%.2f chosen=%s reason=%s",
                symbol,
                decision.source or "fallback_ai",
                decision.allow,
                decision.score,
                decision.confidence,
                decision.chosen_index,
                decision.reasons_json,
            )
            return decision, payload
        try:
            decision = module.score_setup(payload)
            reasons = decision.reasons
            reason_dict = reasons if isinstance(reasons, dict) else {}
            def list_field(value: Any) -> list[str]:
                if value is None:
                    return []
                if isinstance(value, list):
                    return [str(item) for item in value]
                if isinstance(value, tuple):
                    return [str(item) for item in value]
                return [str(value)]
            normalized = AiDecision(
                ok=True,
                allow=bool(decision.allow),
                score=float(decision.score),
                chosen_index=int(decision.chosen_index),
                confidence=float(decision.confidence),
                reasons_json=json.dumps(reasons) if isinstance(reasons, dict) else str(reasons or ""),
                source="external_ai",
                external_available=True,
                rejection_codes=list_field(getattr(decision, "rejection_codes", reason_dict.get("rejection_codes", []))),
                narrative_state=str(getattr(decision, "narrative_state", reason_dict.get("narrative_state", "")) or ""),
                invalidation_risks=list_field(getattr(decision, "invalidation_risks", reason_dict.get("invalidation_risks", []))),
                missing_confirmations=list_field(getattr(decision, "missing_confirmations", reason_dict.get("missing_confirmations", []))),
                suggested_risk_multiplier=float(getattr(decision, "suggested_risk_multiplier", reason_dict.get("suggested_risk_multiplier", 1.0)) or 1.0),
                model_version=str(getattr(decision, "model_version", reason_dict.get("model_version", "external_ai")) or "external_ai"),
            )
            normalized.rejection_codes = [self._local_reject_code(code) for code in normalized.rejection_codes]
            normalized.decision_source = normalized.source
            snapshot_override = self._ignore_disabled_snapshot_veto(normalized, plans)
            if snapshot_override is not None:
                LOGGER.warning(
                    "%s AI gate snapshot veto ignored because snapshots are disabled: rejected_codes=%s fallback_allow=%s fallback_score=%.2f",
                    symbol,
                    normalized.rejection_codes,
                    snapshot_override.allow,
                    snapshot_override.score,
                )
                return snapshot_override, payload
            fallback_kind = ""
            error_text = ""
            if reason_dict:
                fallback_kind = str(reason_dict.get("fallback", "") or "")
                error_text = str(reason_dict.get("error", "") or reason_dict.get("bridge_error", "") or "")
            if fallback_kind:
                if not self._fallback_allowed():
                    fail_closed = AiDecision(
                        ok=True,
                        allow=False,
                        score=0.0,
                        chosen_index=0,
                        confidence=0.0,
                        reasons_json=json.dumps(
                            {
                                "fallback": fallback_kind,
                                "error": error_text or "external_ai_returned_fallback",
                                "fallback_disabled": True,
                            }
                        ),
                        source="ai_fail_closed",
                        decision_source="ai_fail_closed",
                        external_available=True,
                        fallback_reason=fallback_kind,
                        fallback_allowed=False,
                    )
                    LOGGER.warning(
                        "%s AI gate [ai_fail_closed]: external fallback=%s blocked by deterministic fallback switch error=%s",
                        symbol,
                        fallback_kind,
                        error_text or "n/a",
                    )
                    return fail_closed, payload
                normalized.source = "external_ai_fallback"
                normalized.decision_source = "external_ai_fallback"
                normalized.fallback_reason = fallback_kind
                normalized.fallback_allowed = True
                LOGGER.warning(
                    "%s AI gate [%s]: allow=%s score=%.2f confidence=%.2f chosen=%s fallback=%s error=%s",
                    symbol,
                    normalized.source,
                    normalized.allow,
                    normalized.score,
                    normalized.confidence,
                    normalized.chosen_index,
                    fallback_kind,
                    error_text or "n/a",
                )
            else:
                LOGGER.info(
                    "%s AI gate [%s]: allow=%s score=%.2f confidence=%.2f chosen=%s",
                    symbol,
                    normalized.source,
                    normalized.allow,
                    normalized.score,
                    normalized.confidence,
                    normalized.chosen_index,
                )
            return (
                normalized,
                payload,
            )
        except Exception as exc:
            LOGGER.exception("%s AI gate failed", symbol)
            if not self._fallback_allowed():
                decision = AiDecision(
                    ok=True,
                    allow=False,
                    score=0.0,
                    chosen_index=0,
                    confidence=0.0,
                    reasons_json=json.dumps({"fallback": "external_ai_gate_error", "error": str(exc), "fallback_disabled": True}),
                    source="ai_fail_closed",
                    decision_source="ai_fail_closed",
                    external_available=True,
                    fallback_reason="external_ai_gate_error",
                    fallback_allowed=False,
                )
            else:
                decision = self._fallback_decision(plans, fallback_reason="external_ai_gate_error", error=str(exc), external_available=True)
            LOGGER.info(
                "%s AI gate [%s]: allow=%s score=%.2f confidence=%.2f chosen=%s reason=%s",
                symbol,
                decision.source or "fallback_ai",
                decision.allow,
                decision.score,
                decision.confidence,
                decision.chosen_index,
                decision.reasons_json,
            )
            return decision, payload

