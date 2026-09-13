# Lane WP-C2 - B6/R7 minimal AI contract extension (Bybit context) + B7 pre-AI short gate

You are a write-capable implementation worker in the crypto repository (your --dir).
The architect (Claude) supervises; your diff, the compile and every test will be re-run
independently, and the architect will replay a real request through the gate afterwards.
Read first: CLAUDE.md sections 4ab (manifest hash drift lesson) and Personal engineering
orchestration, python/CLAUDE.md, .crypto-orchestrator/current/MISSION.md rows B1, B6, B7, R7,
.crypto-orchestrator/current/MIGRATION_CONTRACT.md sections 6 and 7.
TradeEngine.mqh (~19k lines), AIGateBridge.mqh and ai_gate.py (~550 KB) must NEVER be read
whole: grep, then ranged reads of at most 200 lines.

## Context
The MQL lane WP-C1 has just added, Bybit-only: manifest v2 accessors in BybitBridge.mqh
(CostModel, Volume24h, Exposure, HeldBybitSymbols, CorrelationPolicy, CorrelationLookup), the
total cost model ([bybit_cost_model]), the correlation filter before the AI request
([correlation_filter], _ApplyCorrelationFilter) and candidate volume features
(_ComputeVolumeFeatures) with new TradePlan fields in Types.mqh. Read its final code first
(grep Types.mqh for vol_ and turnover_24h and correlation, TradeEngine.mqh for
_ApplyCorrelationFilter, _ComputeVolumeFeatures, bybit_cost_model). If a field you need was not
stored on TradePlan, add it there and set it where C1 computes the value.

## Files you may change
- MT5_PO3_Codex Include/AIGateBridge.mqh (candidate serializer only)
- MT5_PO3_Codex Include/Types.mqh (new fields only)
- MT5_PO3_Codex Include/TradeEngine.mqh (B7 gate; storing values C1 computed onto TradePlan)
- MT5_PO3_Codex Include/Config.mqh (ONLY AI_PROMPT_CONTRACT_VERSION)
- python/decision_integrity.py (ONLY AI_PROMPT_CONTRACT_VERSION and any validator of the new
  object), python/decision_evidence.py, python/evidence_catalog.py,
  python/compatibility_manifest.py (only if it pins the version), python/ai_gate.py (ONLY the
  candidate compaction whitelists near the existing execution_cost_r / volume_impulse_score
  entries around lines 2580-2730, and request validation of the new object), test fixtures
  that pin the old prompt-contract literal, and new tests below.
Forbidden: python/bybit_spot/*, ai_provider.py, opencode_routing.py, po3_env.py (other lanes),
python/.env*, anything under ..\MT5 or %APPDATA%\MetaQuotes. Never run a git command that
changes the working tree or index. No network calls.
MT5-venue payloads must stay byte-identical except the version string: every new key is
emitted only when InpExecutionVenue == PO3_EXECUTION_BYBIT.

## B6/R7 - one compact, deterministic, code-owned object per candidate
In the candidate serializer of AIGateBridge.mqh (the block that already emits
execution_cost_r, spread_r, slippage_r, commission_r, portfolio_* around lines 1579-1597) add,
Bybit-only, one object bybit_context with scalar fields only (no arrays, no raw series):
- volume: volume_feature_state, vol_relative, vol_disp_relative, vol_acceleration,
  vol_abnormal_score, market24h_state, turnover_24h, volume_24h, change_24h_pct, turnover_rank,
  volume_rank, volume_universe_size
- correlation: correlation_state, correlation_action (always allow here, blocked candidates never
  reach the AI), max_abs_correlation_with_held, correlation_counterpart, correlation_samples,
  correlation_threshold, cluster_size, cluster_winner (bool: this candidate won its cluster)
- cost: cost_model_version, total_cost_r, total_cost_bps, fee_r, slippage_r, taker_fee_rate,
  fee_rate_source, impact_source, max_total_cost_r, cost_headroom_r (= max - total)
- exposure: spot_long_only (true), symbol_has_managed_exposure, symbol_has_active_entry_order,
  held_symbol_count
Numbers with fixed decimals like the neighbouring fields. Every value is copied from what C1
computed; nothing is recomputed in the serializer and nothing comes from the model.
This is the reference system's portfolio/correlation/24h/cost depth (R7) added to our deeper
prompt; do not remove or shorten anything existing.

Python side:
1. ai_gate.py candidate compaction: forward bybit_context (only when present) as one compact
   dict through the same whitelist mechanism the neighbouring fields use; unknown keys inside
   it are dropped, not forwarded.
2. Validation: when the request says the execution venue is BYBIT (find how the request carries
   the venue; grep ai_gate.py and decision_integrity.py for execution_venue / venue), every
   candidate must carry a well-formed bybit_context (types, finite numbers, states from the
   allowed sets); otherwise fail closed as a local request-integrity error (never an AI label).
   MT5 requests without it stay valid.
3. decision_evidence.py: add evidence rows for the new fields (unit, source such as
   MQL5_bybit_volume_features / MQL5_bybit_manifest / MQL5_bybit_correlation_filter /
   MQL5_bybit_cost_model), optional (not required) so MT5 requests validate; and one rule in
   provider_decision_context.rules stating these values are deterministic, code-owned context,
   that the model may cite but never supply or alter them, that Spot is long-only, and that a
   correlation-blocked candidate never reaches the model.
4. evidence_catalog.py: make the new fields citable (both whitelists, like §4s did for
   follow_through fields in CLAUDE.md).
5. One synchronized bump: AI_PROMPT_CONTRACT_VERSION = 20260912_bybit_spot_context_v13 in
   Config.mqh AND decision_integrity.py. Grep python/ for the old literal
   20260724_canonical_frozen_request_v12 and update every pin (fixtures, compatibility
   manifest material). Do not bump any other version. State the new PO3ContractManifestHash
   value from the Python reproduction test in your final message.

## B7 - a short signal ends non-trading before any provider call
Spot cannot short. Today a sell candidate in Bybit mode is refused only at placement
(TradeEngine.mqh, grep bybit_spot_open_short_forbidden), after it has already cost an AI call.
Add, Bybit-only, the earliest gate after the candidate direction is known and before the
candidate can be queued for the AI: reason bybit_spot_short_signal_non_trading, recorded via
the existing _LogSetupReject so the funnel counts it, plus one line
[spot_short_signal] symbol= family= branch= symbol_has_managed_exposure= action=non_trading
note=spot_long_only_no_exit_side_effect. It must not close, reduce or cancel anything (an exit
policy would be a strategy change). Keep the placement guard as a second line of defence.

## Tests (new files)
- python/tests/test_bybit_ai_context_contract.py: serializer emits bybit_context only under the
  Bybit venue guard and with every field listed above (source-level, style of
  tests/test_bybit_mql_contract.py with the MQL resolver in tests/mql_sources.py); ai_gate
  compaction forwards it and drops unknown keys; BYBIT request without it fails closed with a
  local integrity category; MT5 request without it passes; fields are citable; the version
  literal is equal on both sides; the manifest material test in
  tests/test_canonical_request_wait_contract.py still passes.
- B7: a governance test that the short gate is Bybit-guarded, precedes the AI queueing path and
  performs no close/cancel.
Each new test must fail against the pre-change source (say how you checked).

## Acceptance
1. Compile: powershell -NoProfile -ExecutionPolicy Bypass -File .crypto-orchestrator\runs\20260912T-mission-b\compile_isolated.ps1
   -> every Expert errors=0 (3-4 minutes; run after batches of MQL edits).
2. From python\: .\.venv\Scripts\python.exe -m pytest -q -p no:randomly tests/test_bybit_ai_context_contract.py tests/test_canonical_request_wait_contract.py tests/test_governance_contracts.py tests/test_decision_integrity.py tests/test_evidence_catalog_contract.py
3. The full suite once at the end: .\.venv\Scripts\python.exe -m pytest -q -p no:randomly
   Exact counts; failures in files you did not touch belong to other lanes: quote, do not fix.
Do not pass --timeout to pytest.

## Final message (required)
Files changed; the exact bybit_context field list as serialized; where the B7 gate sits
(function, line) and why it is the earliest point; the new manifest hash; compile result lines;
exact test counts; anything not done and why.
