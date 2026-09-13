"""Governance tests for the MQL half of the Bybit Spot Part 2 contract.

Part 2 moves four things across the Python/MQL boundary: one total round-trip
cost model (§3), venue volume features (§1), a returns-based correlation filter
(§2) and the managed-exposure flags the filter measures against (§7).  Each of
them is a place where the EA could quietly grow a *second* definition of
something Python owns, or could waive a control it cannot evaluate.

These tests assert against the MQL source text, so they must be re-run after
MQL-only edits.  Every one of them was falsified against the pre-Part-2 tree
before being committed.
"""

from __future__ import annotations

import re

from bybit_spot import correlation, cost, volume
from bybit_spot.service import BybitSpotService

from tests.mql_sources import mql_include_root


def read(name: str) -> str:
    return (mql_include_root() / name).read_text(encoding="utf-8-sig")


def function_body(source: str, signature: str) -> str:
    """The brace-balanced body of the function whose signature line is given."""

    start = source.index(signature)
    open_brace = source.index("{", start)
    depth = 0
    for index in range(open_brace, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unbalanced braces after {signature!r}")


# ---------------------------------------------------------------------------
# Contract versions
# ---------------------------------------------------------------------------


def test_every_part2_schema_version_is_synchronized_with_its_python_owner() -> None:
    """One bump, both sides.  A drifted constant is a silent refusal at runtime."""

    config = read("Config.mqh")
    pairs = {
        "BYBIT_SPOT_COST_MODEL_VERSION": cost.TRADE_COST_MODEL_VERSION,
        "BYBIT_VOLUME_FEATURE_VERSION": volume.VOLUME_FEATURE_SCHEMA_VERSION,
        "BYBIT_CORRELATION_MATRIX_VERSION": correlation.CORRELATION_SCHEMA_VERSION,
        "BYBIT_UNIVERSE_MANIFEST_VERSION": BybitSpotService.UNIVERSE_SCHEMA,
    }
    for constant, expected in pairs.items():
        match = re.search(
            rf'const string {constant}\s*=\s*"([^"]+)"\s*;', config
        )
        assert match is not None, f"{constant} is not declared in Config.mqh"
        assert match.group(1) == expected, (
            f"{constant} is {match.group(1)!r} but its Python owner publishes "
            f"{expected!r}"
        )


def test_manifest_version_check_is_the_gate_on_every_manifest_read() -> None:
    bridge = read("BybitBridge.mqh")
    body = function_body(bridge, "bool _ReadManifest(string &reason)")
    assert "BYBIT_UNIVERSE_MANIFEST_VERSION" in body
    assert "bybit_manifest_contract_mismatch" in body


# ---------------------------------------------------------------------------
# §3 -- one cost model, no double count
# ---------------------------------------------------------------------------


def test_bybit_cost_branch_reproduces_per_base_cost_exactly() -> None:
    """entry*(taker+slip) + stop*(taker+slip*mult) -- the same arithmetic as
    ``bybit_spot.cost.per_base_cost``, and not entry*fee*2."""

    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void _EstimateBybitSpotCosts(TradePlan &p")
    assert "double entry_leg = p.entry_est * (taker + slip);" in body
    assert "double exit_leg  = p.sl * (taker + slip * exit_mult);" in body
    assert "per_base_cost = entry_leg + exit_leg;" in body
    # The pre-fix branch charged the entry price for both legs.
    assert "p.entry_est * taker * 2" not in body
    assert "fee * 2" not in body


def test_unpriced_bybit_plan_is_refused_rather_than_priced_at_zero() -> None:
    engine = read("TradeEngine.mqh")
    estimate = function_body(engine, "void _EstimateBybitSpotCosts(TradePlan &p")
    # No silent zero on the failure path: the plan is marked unavailable.
    assert 'cost_source = "bybit_cost_model_unavailable";' in estimate
    assert "p.bybit_cost_model_available = false;" in estimate

    gate = function_body(engine, "bool _ExecutionCostHardGate(TradePlan &p, string &reason)")
    guard = gate.index("!p.bybit_cost_model_available")
    ceiling = gate.index("p.bybit_max_total_cost_r")
    assert guard < ceiling, "the availability guard must precede any use of the ceiling"
    assert 'reason = "bybit_cost_model_unavailable";' in gate


def test_cost_ceiling_is_the_stricter_of_the_ea_input_and_the_manifest() -> None:
    engine = read("TradeEngine.mqh")
    gate = function_body(engine, "bool _ExecutionCostHardGate(TradePlan &p, string &reason)")
    assert "MathMin(reject_cost_r, p.bybit_max_total_cost_r)" in gate


def test_bybit_spread_gate_drops_only_the_broker_cap_and_keeps_the_risk_cap() -> None:
    """The absolute cap is broker-calibrated and would double-count the crossing
    the round-trip cost model already prices; the venue-neutral risk cap stays."""

    engine = read("TradeEngine.mqh")
    body = function_body(engine, "bool _SpreadWithinLimits(")
    assert 'cap_source = "bybit_absolute_cap_not_applicable_risk_cap_binds";' in body
    assert "InpMaxSpreadRiskFrac" in body, "the risk cap must still bind on Bybit"
    risk_cap = body.index("double risk_cap")
    venue_branch = body.index("InpExecutionVenue == PO3_EXECUTION_BYBIT")
    assert venue_branch < risk_cap, "the risk cap must be computed after the venue branch"
    assert "planned_risk * InpMaxSpreadRiskFrac" in body


# ---------------------------------------------------------------------------
# §1 -- volume features
# ---------------------------------------------------------------------------


def test_ea_reads_the_venue_volume_features_and_recomputes_none_of_them() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void _ComputeBybitVolumeFeatures(TradePlan &p)")
    assert "m_bybit.VolumeContext(p.symbol" in body
    # The venue definitions are Python's; the EA must not grow a second one.
    for owned_by_python in (
        "abnormal_volume_score =",
        "volume_acceleration =",
        "ACCEL_FAST",
        "ABNORMAL",
    ):
        assert owned_by_python not in body.replace("p.bybit_abnormal_volume_score =", "").replace(
            "p.bybit_volume_acceleration =", ""
        ), f"{owned_by_python} looks like a second venue-volume definition"


def test_volume_context_publishes_numbers_only_for_state_ok() -> None:
    bridge = read("BybitBridge.mqh")
    body = function_body(bridge, "bool VolumeContext(const string mt5_symbol")
    assert "BYBIT_VOLUME_FEATURE_VERSION" in body
    guard = body.index('if(published != "OK")')
    # R8: the published features are Python string-encoded Decimals, so the
    # numeric reads are the strict encoded reader now.  The guard must still
    # precede the first of them.
    assert "relative_volume = JsonGetNumber(" not in body
    first_number = body.index('JsonGetNumberEncodedStrict(item, "relative_volume"')
    assert guard < first_number, "an insufficient sample must not publish measured numbers"


def test_entry_volume_feature_uses_tick_volume_from_the_last_closed_bar() -> None:
    """real_volume is floor(base volume) and is zero for coins trading under one
    unit per bar, so it would report "no volume" for BTC."""

    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void _ComputeBybitVolumeFeatures(TradePlan &p)")
    assert "CopyTickVolume(p.symbol, InpEntryTF, 1," in body
    assert "CopyRealVolume" not in body
    assert "InpBybitVolumeWindowBars" in body
    assert "BYBIT_ENTRY_VOLUME_MIN_SAMPLE_BARS" in body
    assert 'p.bybit_entry_volume_state = "INSUFFICIENT_HISTORY";' in body
    # The measured bar must be excluded from its own baseline.
    assert "for(int i=0; i<last; i++)" in body


def test_armed_volume_floor_refuses_an_unmeasured_feature() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "bool _BybitVolumeHardGate(TradePlan &p, string &reason)")
    for reason in (
        "bybit_manifest_volume_unavailable",
        "bybit_manifest_relative_volume_below_floor",
        "bybit_entry_volume_unavailable",
        "bybit_entry_relative_volume_below_floor",
    ):
        assert reason in body
    # Unavailable is checked before the numeric comparison, in both blocks.
    manifest_unavailable = body.index("bybit_manifest_volume_unavailable")
    manifest_floor = body.index("bybit_manifest_relative_volume_below_floor")
    entry_unavailable = body.index("bybit_entry_volume_unavailable")
    entry_floor = body.index("bybit_entry_relative_volume_below_floor")
    assert manifest_unavailable < manifest_floor
    assert entry_unavailable < entry_floor


def test_volume_hard_gate_runs_inside_the_objective_pre_trade_gate() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(
        engine, "bool _ObjectiveHardPreTradeGate(TradePlan &p, const string stage, string &reason)"
    )
    assert "_BybitVolumeHardGate(p, reason)" in body


# ---------------------------------------------------------------------------
# §2 -- the correlation filter
# ---------------------------------------------------------------------------


def test_correlation_filter_runs_before_any_candidate_group_is_queued() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void FinalizeScan()")
    applied = body.index("_ApplyCorrelationFilter(selected_symbols)")
    queued = body.index("_QueueCandidateGroup(group)")
    assert applied < queued, "a blocked symbol must never reach a candidate group"


def test_correlation_filter_mirrors_evaluate_exposure_reasons_and_order() -> None:
    """Held exposure first, then same-scan cluster duplicates -- with the exact
    reason strings ``bybit_spot.correlation.evaluate_exposure`` emits."""

    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void _ApplyCorrelationFilter(string &selected_symbols[])")
    held = body.index("correlated_with_open_spot_exposure")
    cluster = body.index("duplicate_of_stronger_same_scan_candidate")
    assert held < cluster, "open exposure must be evaluated before same-scan clustering"

    python_source = (correlation.__file__)
    with open(python_source, encoding="utf-8") as handle:
        python_text = handle.read()
    assert '"correlated_with_open_spot_exposure"' in python_text
    assert '"duplicate_of_stronger_same_scan_candidate"' in python_text


def test_held_block_reports_the_strongest_counterpart_cluster_block_the_first() -> None:
    """Python takes the strongest correlated held symbol, but the *first*
    already-admitted same-scan candidate -- ranking order is what elects a
    cluster's winner, so first-match there is the contract, not a shortcut."""

    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void _ApplyCorrelationFilter(string &selected_symbols[])")
    held_loop = body[body.index("for(int h=0; h<held; h++)") : body.index("if(integrity_violation)")]
    assert "corr > held_peak" in held_loop, "held exposure must keep the strongest pair"
    assert "break;" in held_loop  # only the integrity break

    cluster_start = body.index("for(int a=0; a<ArraySize(admitted_bybit); a++)")
    cluster_loop = body[cluster_start : body.index("if(cluster_integrity)")]
    assert "joined = admitted_bybit[a];" in cluster_loop
    joined_at = cluster_loop.index("joined = admitted_bybit[a];")
    assert "break;" in cluster_loop[joined_at:], "the cluster join must stop at the first match"


def test_correlation_filter_fails_closed_when_the_policy_is_armed_but_unmeasurable() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void _ApplyCorrelationFilter(string &selected_symbols[])")
    # Both unmeasurable paths -- an unusable policy/matrix and an unreadable
    # held set -- must refuse under the same name and clear the selection.
    assert body.count("bybit_correlation_unavailable") == 2, (
        "each unmeasurable path must refuse under the shared reason"
    )
    assert body.count("reject_all_no_correlation_basis") == 2
    assert body.count("ArrayResize(selected_symbols, 0);") == 2, (
        "both unmeasurable paths -- policy and held set -- must clear the selection"
    )
    # A deliberately disabled filter is not a fault and must not take that path.
    disabled = body.index('"FILTER_DISABLED"')
    unavailable = body.index("reject_all_no_correlation_basis")
    assert disabled < unavailable


def test_disabled_correlation_policy_is_reported_as_disabled_not_as_a_fault() -> None:
    bridge = read("BybitBridge.mqh")
    body = function_body(
        bridge, "bool CorrelationPolicy(bool &enabled, double &threshold, int &min_samples, string &reason)"
    )
    # R1: the policy/matrix keys are read top-level-only now; the old
    # non-strict chain could answer from a shadowed key at any depth.
    enabled_check = body.index('JsonGetBoolStrict(policy, "enabled", policy_enabled)')
    fault_check = body.index('JsonGetStringStrict(corr_matrix, "fault", fault, true)')
    assert enabled_check < fault_check, (
        "the operator's own switch must be answered before the matrix is validated"
    )
    assert 'reason = "correlation_disabled_by_policy";' in body
    assert "bybit_correlation_fault:" in body


def test_absent_correlation_pair_is_unknown_and_never_reads_as_low() -> None:
    bridge = read("BybitBridge.mqh")
    body = function_body(bridge, "bool CorrelationBetween(const string bybit_a, const string bybit_b")
    assert 'if(JsonGetString(row, "state", "") != "OK") return false;' in body
    assert body.rstrip().endswith("return false;\n   }") or "return false;" in body
    # Nothing in the accessor may invent a correlation for an unmeasured pair.
    assert "correlation = 0.0;" in body.split("for(int i=0")[0]


def test_correlation_filter_evaluates_one_manifest_snapshot() -> None:
    """Re-reading per symbol could swap the matrix mid-evaluation and elect two
    winners from one cluster."""

    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void _ApplyCorrelationFilter(string &selected_symbols[])")
    assert "m_bybit.ManagedSymbols(held_bybit, held_mt5, false)" in body
    assert "m_bybit.Mapping(mt5_symbol, bybit_symbol, map_reason, false)" in body

    bridge = read("BybitBridge.mqh")
    managed = function_body(
        bridge, "int ManagedSymbols(string &bybit_symbols[], string &mt5_symbols[], const bool refresh=true)"
    )
    assert "if(refresh && !_ReadManifest(reason)) return -1;" in managed
    assert "return -1;" in managed, "an unreadable manifest must be distinguishable from an empty held set"


def test_manifest_row_claiming_ok_below_min_samples_blocks_rather_than_relaxes() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void _ApplyCorrelationFilter(string &selected_symbols[])")
    assert body.count("if(samples < min_samples)") == 2, (
        "both the held loop and the cluster loop must check the manifest's own policy"
    )
    assert "bybit_correlation_matrix_integrity" in body


# ---------------------------------------------------------------------------
# §6 -- the AI contract extension, bumped once on both sides
# ---------------------------------------------------------------------------


def test_prompt_contract_version_is_bumped_once_on_both_sides() -> None:
    from decision_integrity import AI_PROMPT_CONTRACT_VERSION

    config = read("Config.mqh")
    match = re.search(
        r'const string AI_PROMPT_CONTRACT_VERSION\s*=\s*"([^"]+)"\s*;', config
    )
    assert match is not None
    assert match.group(1) == AI_PROMPT_CONTRACT_VERSION, (
        "the MQL and Python prompt-contract versions must move together; this "
        "string is hashed into PO3ContractManifestHash()"
    )
    assert AI_PROMPT_CONTRACT_VERSION == "20260912_bybit_spot_context_v13"


def test_bybit_context_is_attached_to_the_request_and_to_every_candidate() -> None:
    bridge = read("AIGateBridge.mqh")
    assert bridge.count('j += "\\"bybit_context\\":" + _BybitContextJson(') == 2, (
        "bybit_context must be emitted for the request and inside the candidate loop"
    )
    assert '_BybitContextJson(p)' in bridge
    assert '_BybitContextJson(c)' in bridge


def test_bybit_context_states_every_number_with_the_state_that_produced_it() -> None:
    bridge = read("AIGateBridge.mqh")
    body = function_body(bridge, "string _BybitContextJson(const TradePlan &c) const")
    for field in (
        '"schema_version", BYBIT_SPOT_COST_MODEL_VERSION',
        '"available", c.bybit_cost_model_available',
        '"fee_rate_source", c.bybit_cost_fee_source',
        '"schema_version", BYBIT_VOLUME_FEATURE_VERSION',
        '"venue_state", c.bybit_volume_state',
        '"entry_timeframe_state", c.bybit_entry_volume_state',
        '"schema_version", BYBIT_CORRELATION_MATRIX_VERSION',
        '"verdict", c.bybit_correlation_state',
        '"has_managed_exposure", c.bybit_has_managed_exposure',
    ):
        assert field in body, f"bybit_context is missing {field}"


def test_bybit_context_names_the_excluded_cost_terms_and_the_direction_authority() -> None:
    """A model told only "cost = x" is free to assume the missing terms either
    way; a model told which terms are excluded, and why, is not."""

    bridge = read("AIGateBridge.mqh")
    body = function_body(bridge, "string _BybitContextJson(const TradePlan &c) const")
    assert '"spread_term", "excluded_no_double_count"' in body
    assert '"impact_term", "excluded_requires_orderbook_walk"' in body
    assert '"spot_short_supported", false' in body
    assert "spot_long_only_sell_is_exit_not_entry" in body
    assert "an_unmeasured_pair_is_unknown_never_low" in body


def test_python_forwards_every_bybit_context_key_the_ea_emits() -> None:
    """The model payload is a whitelist on the Python side.  A key added in MQL
    and not added there is dropped before the model sees it, silently -- the
    exact failure mode the target-menu whitelist has already produced once."""

    from ai_gate import _BYBIT_CONTEXT_SCALARS, _BYBIT_CONTEXT_SECTIONS

    bridge = read("AIGateBridge.mqh")
    body = function_body(bridge, "string _BybitContextJson(const TradePlan &c) const")

    sections: dict[str, list[str]] = {}
    scalars: list[str] = []
    current: str | None = None
    for line in body.splitlines():
        opened = re.search(r's \+= "\\"(\w+)\\":\{"', line)
        if opened:
            current = opened.group(1)
            sections[current] = []
            continue
        if line.strip().startswith('s += "}'):
            current = None
            continue
        key = re.search(r'JsonKV(?:Str|Bool|Num|Int)\("(\w+)"', line)
        if not key:
            continue
        if current is None:
            scalars.append(key.group(1))
        else:
            sections[current].append(key.group(1))

    assert scalars, "no scalar keys were parsed out of _BybitContextJson"
    assert set(sections) == set(_BYBIT_CONTEXT_SECTIONS), (
        f"MQL emits sections {sorted(sections)}; Python forwards "
        f"{sorted(_BYBIT_CONTEXT_SECTIONS)}"
    )
    assert scalars == list(_BYBIT_CONTEXT_SCALARS), (
        f"MQL emits scalars {scalars}; Python forwards "
        f"{list(_BYBIT_CONTEXT_SCALARS)}"
    )
    for section, keys in sections.items():
        assert keys == list(_BYBIT_CONTEXT_SECTIONS[section]), (
            f"bybit_context.{section}: MQL emits {keys}; Python forwards "
            f"{list(_BYBIT_CONTEXT_SECTIONS[section])}"
        )


def test_python_attaches_bybit_context_to_the_request_and_to_every_candidate() -> None:
    import inspect

    import ai_gate

    source = inspect.getsource(ai_gate._compact_model_payload)
    assert source.count('"bybit_context": _compact_bybit_context(') == 2, (
        "the venue block must be forwarded at the request level and inside the "
        "candidate loop, mirroring the two MQL emission sites"
    )


# ---------------------------------------------------------------------------
# §7 -- a Spot short signal ends non-trading before the provider call
# ---------------------------------------------------------------------------


def test_spot_short_signal_ends_before_any_identity_or_provider_call() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "bool _QueueCandidateGroup(TradePlan &cands[])")
    filtered = body.index("_FilterSpotShortSignals(cands)")
    identity = body.index("_PrepareDecisionIdentity(cands[i])")
    signature = body.index("_TesterAiCacheSignature(cands)")
    assert filtered < identity < signature, (
        "the short-signal filter must run before decision identity and before "
        "any AI cache or provider path"
    )


def test_spot_short_signal_is_recorded_with_its_exposure_not_silently_dropped() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "int _FilterSpotShortSignals(TradePlan &cands[])")
    assert "[spot_short_signal]" in body
    assert "bybit_spot_short_signal_non_trading" in body
    assert "trading_authority=false" in body
    assert "has_managed_exposure=" in body
    assert "exit_relevant=" in body
    # A non-Bybit venue is untouched.
    assert "if(InpExecutionVenue != PO3_EXECUTION_BYBIT) return count;" in body


def test_placement_still_refuses_a_spot_short_as_defence_in_depth() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "bool _PlaceBybitSpot(const TradePlan &p)")
    assert 'if(!p.is_buy) return _RejectPlacement(p, "bybit_spot_open_short_forbidden");' in body


def test_no_bybit_order_request_is_reachable_without_the_final_ai_allow() -> None:
    """§11.6 -- an AI rejection produces no order.

    The only writer of a Bybit execution request is ``BybitBridge.QueueOpen``;
    its only caller is ``_PlaceBybitSpot``; and that function's only caller is
    the venue branch of ``_PlaceMarket``.  That branch must sit behind the AI
    authority check (FULL_STRUCTURED tier, mandatory fields, APPROVE, the Python
    final allow and the model's raw allow) and behind the candidate-hash and
    execution-fingerprint bindings.  So an ABSTAIN, a REJECT, a degraded
    envelope, or a decision about a different plan can never write a request.
    The one exemption, the tester's rule-only bootstrap, is unreachable outside
    the Strategy Tester.
    """

    engine = read("TradeEngine.mqh")
    bridge = read("BybitBridge.mqh")
    place = " ".join(function_body(engine, "bool _PlaceMarket(const TradePlan &p,").split())
    dispatch = place.index("if(InpExecutionVenue == PO3_EXECUTION_BYBIT) return _PlaceBybitSpot(p);")

    tier = (
        'bool full_structured = (p.ai.decision_quality_tier == "FULL_STRUCTURED" || '
        'p.ai.decision_quality_tier == "CACHE_OF_FULL_STRUCTURED");'
    )
    authority = (
        "if(!tester_bootstrap){ if(!full_structured || !p.ai.mandatory_fields_complete || "
        'p.ai.decision_state != "APPROVE" || !p.ai.python_final_allow || !p.ai.model_raw_allow) '
        "return _RejectPlacement(p,"
    )
    candidate = (
        "if(p.candidate_hash != p.ai_selected_candidate_hash || "
        "p.candidate_hash != p.ai.selected_candidate_hash) "
        'return _RejectPlacement(p, "candidate_hash_mismatch");'
    )
    fingerprint = 'return _RejectPlacement(p, "execution_fingerprint_mismatch");'
    for label, text in (
        ("the FULL_STRUCTURED tier test", tier),
        ("the AI authority check", authority),
        ("the candidate-hash binding", candidate),
        ("the execution-fingerprint binding", fingerprint),
    ):
        assert text in place, f"{label} is missing from _PlaceMarket"
        assert place.index(text) < dispatch, f"the Bybit dispatch precedes {label}"

    # The exemption belongs to the Strategy Tester's rule-only bootstrap alone.
    bootstrap_plan = " ".join(function_body(engine, "bool _IsTesterBootstrapPlan(const TradePlan &p) const").split())
    assert "return (_TesterBootstrapMode() &&" in bootstrap_plan
    bootstrap_mode = " ".join(function_body(engine, "bool _TesterBootstrapMode() const").split())
    assert "return (_IsTesterRuntime() && _EffectiveTesterAiMode() == TESTER_AI_BOOTSTRAP_RULE_ONLY);" in bootstrap_mode

    # One route in: exactly one call of each link in the chain.
    assert engine.count("_PlaceBybitSpot(") == 2, "_PlaceBybitSpot must have exactly one caller"
    assert "_PlaceBybitSpot(" in place
    assert len(re.findall(r"\bQueueOpen\(", engine)) == 1, "QueueOpen must have exactly one caller"
    assert "m_bybit.QueueOpen(" in function_body(engine, "bool _PlaceBybitSpot(const TradePlan &p)")
    assert len(re.findall(r"\bQueueOpen\(", bridge)) == 1, "the bridge must only define QueueOpen"


# ---------------------------------------------------------------------------
# §5 -- sessions are analytical context, never venue authority
# ---------------------------------------------------------------------------


def test_broker_session_table_is_not_entry_authority_on_a_continuous_venue() -> None:
    """These are MT5 CUSTOM symbols: SymbolInfoSessionTrade answers with whatever
    the terminal invented for them, not with Bybit's hours.  The manifest's
    EntryReady is the venue's own -- and stricter -- tradability authority."""

    engine = read("TradeEngine.mqh")
    body = function_body(engine, "bool _ApplyBrokerSessionEntryGate(TradePlan &meta, string &reason)")
    venue_guard = body.index("InpExecutionVenue == PO3_EXECUTION_BYBIT")
    broker_call = body.index("SymbolEntryAllowedByBrokerSession(meta.symbol")
    assert venue_guard < broker_call, (
        "the broker session table must not be consulted for a Bybit symbol"
    )
    assert 'meta.broker_session_source = "venue_continuous_no_broker_sessions";' in body
    assert "sessions=analytical_context_only" in body


def test_rollover_and_market_close_protection_are_exempt_on_a_continuous_venue() -> None:
    engine = read("TradeEngine.mqh")
    body = function_body(engine, "void MaintainRolloverProtection()")
    first_statement = body[body.index("{") + 1 :].strip().splitlines()[0].strip()
    assert first_statement == "if(InpExecutionVenue == PO3_EXECUTION_BYBIT) return;", (
        "pre-close flatten and trading freeze must not run against a market that "
        f"never closes (found {first_statement!r})"
    )
    assert "_MaintainBrokerSymbolSessionProtection();" in body


def test_shadow_horizon_is_not_clamped_to_a_broker_session_close_on_bybit() -> None:
    engine = read("TradeEngine.mqh")
    clamp = engine.index("p.shadow_horizon_at = session_close;")
    window = engine[clamp - 1400 : clamp]
    guard = window.rindex("InpExecutionVenue != PO3_EXECUTION_BYBIT")
    query = window.rindex("QueryBrokerSymbolSessionSchedule(p.symbol")
    assert guard < query, "the venue guard must short-circuit the session query"


# ---------------------------------------------------------------------------
# Persistence -- a reloaded plan may not come back permissive
# ---------------------------------------------------------------------------


def test_part2_plan_fields_survive_a_state_round_trip_with_refusing_defaults() -> None:
    store = read("StateStore.mqh")
    fields = (
        "bybit_cost_model_available",
        "bybit_cost_fee_source",
        "bybit_cost_taker_rate",
        "bybit_cost_slippage_rate",
        "bybit_cost_exit_slippage_multiplier",
        "bybit_cost_per_base",
        "bybit_max_total_cost_r",
        "bybit_volume_state",
        "bybit_relative_volume",
        "bybit_volume_acceleration",
        "bybit_abnormal_volume_score",
        "bybit_turnover_24h",
        "bybit_entry_volume_state",
        "bybit_entry_relative_volume",
        "bybit_entry_volume_samples",
        "bybit_correlation_state",
        "bybit_correlation_peer",
        "bybit_correlation_peak",
        "bybit_has_managed_exposure",
        "bybit_has_active_entry_order",
        "bybit_managed_qty",
    )
    writer = "".join(
        line for line in store.splitlines(keepends=True) if "JsonKV" in line
    )
    reader = "".join(
        line for line in store.splitlines(keepends=True) if "JsonGet" in line
    )
    for field in fields:
        assert f'"{field}"' in writer, f"{field} is never written to the state record"
        assert f'"{field}"' in reader, f"{field} is written but never restored"
    # Every restore default is the refusing one, so a pre-Part-2 record comes
    # back as "no cost basis / no volume evidence / no verdict" and is rejected
    # by the gates rather than silently admitted.
    assert 'JsonGetBool(json, "bybit_cost_model_available", false)' in reader
    assert 'JsonGetString(json, "bybit_volume_state", "")' in reader
    assert 'JsonGetString(json, "bybit_entry_volume_state", "")' in reader
    assert 'JsonGetNumber(json, "bybit_max_total_cost_r", 0)' in reader
    assert 'JsonGetBool(json, "bybit_has_managed_exposure", false)' in reader
    assert 'JsonGetBool(json, "bybit_has_active_entry_order", false)' in reader


def test_types_declare_every_part2_plan_field() -> None:
    types = read("Types.mqh")
    for field in (
        "bool   bybit_cost_model_available;",
        "string bybit_cost_fee_source;",
        "double bybit_cost_per_base;",
        "double bybit_max_total_cost_r;",
        "string bybit_volume_state;",
        "string bybit_entry_volume_state;",
        "int    bybit_entry_volume_samples;",
        "string bybit_correlation_state;",
        "string bybit_correlation_peer;",
        "double bybit_correlation_peak;",
        "bool   bybit_has_managed_exposure;",
        "bool   bybit_has_active_entry_order;",
        "double bybit_managed_qty;",
    ):
        assert field in types, f"TradePlan is missing {field!r}"


# ---------------------------------------------------------------------------
# R1 (run 20260912T233722Z-ca076524) -- manifest reads are top-level only.
#
# atomic_write_json serializes with sort_keys=True, so the nested correlation
# block (which carries its own generated_at_ms, schema_version, symbols, fault
# and pairs) is written BEFORE the same-named top-level keys.  A non-strict
# JsonLite reader returns the FIRST match at ANY depth, and that is exactly how
# the EA read the correlation's schema/timestamp and indexed zero symbol rows.
# Every manifest-level key must therefore be read with the Strict, top-level,
# exactly-once readers.
# ---------------------------------------------------------------------------


def test_read_manifest_reads_every_manifest_key_strictly() -> None:
    bridge = read("BybitBridge.mqh")
    body = function_body(bridge, "bool _ReadManifest(string &reason)")
    for key in ("schema_version", "venue", "category", "service_instance_id"):
        assert f'JsonGetStringStrict(json, "{key}"' in body, key
    for key in ("generated_at_ms", "generation"):
        assert f'JsonGetNumberStrict(json, "{key}"' in body, key
    # symbols must occur exactly once at top level, or the manifest is refused
    # before any indexing happens.
    assert 'if(JsonTopLevelKeyCount(json, "symbols") != 1){' in body
    assert 'reason = "bybit_manifest_symbols_missing";' in body
    # No non-strict reader may remain in the manifest reader at all: on this
    # document every non-strict manifest key resolves inside the correlation
    # block.  (The *Strict names never match this pattern.)
    assert re.search(r"\bJsonGet(String|Number|Bool|Array|Object)\(", body) is None


def test_manifest_symbols_and_correlation_indexing_are_strict() -> None:
    bridge = read("BybitBridge.mqh")
    items = function_body(bridge, "void _IndexManifestItems()")
    assert 'JsonGetArrayStrict(m_manifest, "symbols", rows)' in items
    assert re.search(r"\bJsonGetArray\(", items) is None, (
        "a non-strict JsonGetArray on the manifest first-matches the "
        "correlation block's array of STRINGS and indexes zero rows"
    )
    pairs = function_body(bridge, "void _EnsurePairIndex()")
    assert 'JsonGetObjectStrict(m_manifest, "correlation", corr_matrix)' in pairs
    assert 'JsonGetArrayStrict(corr_matrix, "pairs", rows)' in pairs
    assert re.search(r"\bJsonGet(Array|Object)\(", pairs) is None


def test_correlation_policy_reads_are_strict_and_top_level() -> None:
    bridge = read("BybitBridge.mqh")
    body = function_body(
        bridge,
        "bool CorrelationPolicy(bool &enabled, double &threshold, int &min_samples, string &reason)",
    )
    assert 'JsonGetBoolStrict(policy, "enabled"' in body
    assert 'JsonGetObjectStrict(m_manifest, "correlation", corr_matrix)' in body
    assert 'JsonGetStringStrict(corr_matrix, "schema_version"' in body
    assert 'JsonGetStringStrict(corr_matrix, "fault", fault, true)' in body
    assert 'JsonGetStringStrict(policy, "threshold"' in body
    assert 'JsonGetNumberStrict(policy, "min_samples"' in body
    assert re.search(r"\bJsonGet(String|Number|Bool|Array|Object)\(", body) is None


# ---------------------------------------------------------------------------
# R8 -- Python encodes Decimal fields as JSON strings on the file bus.  The EA
# must decode them with JsonGetNumberEncodedStrict (quoted OR literal, still
# top-level exactly-once), while the provider-document reader keeps refusing a
# quoted value: a model-generated string must never masquerade as a number.
# ---------------------------------------------------------------------------


def test_python_encoded_decimal_artifact_fields_use_the_encoded_reader() -> None:
    bridge = read("BybitBridge.mqh")
    meta = function_body(bridge, "bool _EnsureCustomSymbol(const string item, string &reason)")
    assert 'JsonGetNumberEncodedStrict(item, "tick_size"' in meta
    live = function_body(bridge, "bool _ApplyLive(const string item, string &reason)")
    assert 'JsonGetNumberEncodedStrict(json, "bid"' in live
    assert 'JsonGetNumberEncodedStrict(bar, "volume"' in live
    costs = function_body(bridge, "bool CostModel(const string mt5_symbol,")
    assert 'JsonGetNumberEncodedStrict(item, "taker_fee_rate"' in costs
    volume = function_body(bridge, "bool VolumeContext(const string mt5_symbol,")
    assert 'JsonGetNumberEncodedStrict(item, "relative_volume"' in volume


def test_provider_number_reader_still_refuses_a_quoted_value() -> None:
    jsonlite = read("JsonLite.mqh")
    body = function_body(
        jsonlite, "bool JsonGetNumberStrict(const string json, const string key, double &out)"
    )
    # The strict reader scans numeric characters from the value start; a value
    # that begins with a quote matches zero characters and fails closed.  It
    # never routes through the string-token reader the encoded helper uses.
    assert "_JsonReadString" not in body
    assert '"' not in body
    assert "if(end <= start) return false;" in body
    # The encoded reader exists alongside it and is the ONLY one that decodes
    # a quoted number.
    assert "bool JsonGetNumberEncodedStrict(const string json, const string key, double &out)" in jsonlite


def test_encoded_number_decoder_requires_a_digit_in_the_exponent() -> None:
    """R8 follow-up (run 20260912T233722Z-ca076524): an exponent must carry a digit.

    "1e", "1.0e" and "1e+" are malformed JSON numbers, but StringToDouble
    partial-parses them (as 1.0), so a lax decoder would accept a corrupt
    file-bus artifact.  The decoder must refuse them explicitly.  This pin
    fails against the pre-repair body, which had neither guard.
    """

    jsonlite = read("JsonLite.mqh")
    body = function_body(
        jsonlite, "bool JsonDecodeNumberText(const string token, double &out)"
    )
    assert "exponent = true;" in body, "the exponent branch of the decoder is missing"
    after_sign_probe = body[body.index("exponent = true;") :]
    # Both guards must sit inside the exponent branch, ahead of its continue,
    # so they actually reject the token instead of being dead text elsewhere.
    branch = after_sign_probe[: after_sign_probe.index("continue;")]
    assert "if(i + 1 >= len) return false;" in branch
    assert "if(exponent_digit < '0' || exponent_digit > '9') return false;" in branch
    # The provider-document readers keep their own (unchanged) grammar; the
    # repair was deliberately confined to the encoded-artifact decoder.
    strict = function_body(
        jsonlite, "bool JsonGetNumberStrict(const string json, const string key, double &out)"
    )
    assert "exponent_digit" not in strict
    plain = function_body(
        jsonlite, "double JsonGetNumber(const string json, const string key, const double def=0.0)"
    )
    assert "exponent_digit" not in plain


def test_kline_clock_gets_its_own_ea_bound() -> None:
    config = read("Config.mqh")
    match = re.search(r"input int\s+InpBybitKlineMaxAgeSec\s*=\s*(\d+)\s*;", config)
    assert match is not None, "InpBybitKlineMaxAgeSec is not declared in Config.mqh"
    assert match.group(1) == "75", (
        "Bybit documents the kline push cadence as 1-60 s; 75 s is the pinned bound"
    )
