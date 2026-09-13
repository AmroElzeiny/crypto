# Lane WP-C1 - MQL side of Part 2: manifest reader, total cost model, correlation filter, volume features, sessions audit

You are a write-capable implementation worker in the crypto repository (your --dir).
The architect (Claude) supervises; your diff, the compile and every test will be re-run
independently. Read first: CLAUDE.md (sections Personal engineering orchestration, Exchange
safety, Risk semantics), python/CLAUDE.md, .crypto-orchestrator/current/MISSION.md rows B1, B2,
B3, B5, and .crypto-orchestrator/current/MIGRATION_CONTRACT.md sections 6 and 7.

MT5_PO3_Codex Include/TradeEngine.mqh is about 19,000 lines. NEVER read it whole: grep for the
function you need and read ranges of at most 200 lines.

## Files you may change
- MT5_PO3_Codex Include/BybitBridge.mqh
- MT5_PO3_Codex Include/TradeEngine.mqh
- MT5_PO3_Codex Include/Types.mqh (new TradePlan fields only)
- MT5_PO3_Codex Include/Config.mqh - ONLY new input declarations. Do NOT change any contract
  version constant, PO3ContractManifestMaterial, or the AI_PROVIDER_MODE lines.
- python/tests/test_bybit_mql_part2_contract.py (new)
Forbidden: AIGateBridge.mqh and StateStore.mqh (another lane owns the AI payload next; touch
StateStore only if a new field must survive a restart, and say why), every python/*.py product
file (other lanes are editing python/ai_*.py and python/bybit_spot/* right now), python/.env*,
anything under ..\MT5, and any terminal data directory under %APPDATA%\MetaQuotes. Never run a
git command that changes the working tree or index.
Every new behaviour is guarded by InpExecutionVenue == PO3_EXECUTION_BYBIT (or reads a manifest
that does not exist in MT5 mode). MT5-venue behaviour must stay byte-for-byte the same.

## What Python already publishes (read python/bybit_spot/service.py publish_manifest, cost.py,
## volume.py, correlation.py - read-only for you)
Manifest file <bus>/bybit/active_universe.json. Root: schema_version, cost_model_version,
fee_rate_available, fee_rate_fault, max_total_cost_r (string), exit_slippage_multiplier
(string), correlation_policy {enabled, timeframe, lookback, threshold, min_samples},
correlation {schema_version, timeframe, lookback_bars, min_samples, threshold, generated_at_ms,
basis, symbols[], unavailable_symbols[], pairs[{a, b, correlation, samples, state}], fault},
symbols[]. Each symbols[] item adds: estimated_taker_fee_rate, estimated_slippage_rate,
maker_fee_rate, taker_fee_rate, fee_rate_source (account | fallback), fee_rate_fetched_at_ms,
volume_feature_state, volume_rank, turnover_rank, volume_universe_size and the 24h ticker fields
of manifest_row(), strategy_managed_qty, has_managed_exposure, has_active_entry_order, bid_size,
ask_size, quote_depth_state. Correlation pairs are keyed by the Bybit symbol (bybit_symbol, e.g.
BTCUSDT), not the MT5 custom symbol (BYBIT_BTCUSDT).

## W1 - manifest contract v2 (BybitBridge.mqh)
_ReadManifest must require schema_version bybit_spot_active_universe_v2 (the architect bumps the
Python constant BybitSpotService.UNIVERSE_SCHEMA to the same literal when your lane lands). Add
fail-closed accessors that read the scan snapshot manifest when a scan snapshot is active,
otherwise the live manifest:
- CostModel(mt5_symbol, &taker, &slippage, &exit_multiplier, &max_total_cost_r, &fee_source)
  from taker_fee_rate / fee_rate_source (item), estimated_slippage_rate (item),
  exit_slippage_multiplier and max_total_cost_r (root). Replace CostRates with it; reject values
  outside [0, 0.05] for rates, exit multiplier < 1, max_total_cost_r <= 0.
- Volume24h(mt5_symbol, ...) returning turnover_24h, volume_24h, change_24h, volume_rank,
  turnover_rank, volume_universe_size (state UNAVAILABLE when absent).
- Exposure(mt5_symbol, &has_managed_exposure, &has_active_entry_order, &managed_qty) and
  HeldBybitSymbols(string &out[]) = every item with has_managed_exposure or has_active_entry_order.
- CorrelationPolicy(&enabled, &threshold, &min_samples, &fault) and
  CorrelationLookup(bybit_a, bybit_b, &correlation, &samples, &state) - a pair absent from
  pairs[] returns state INSUFFICIENT_SAMPLES; a symbol listed in unavailable_symbols returns
  UNAVAILABLE.

## W2 - one total round-trip cost model (B3), exact parity with python cost.per_base_cost
In _EstimateExecutionCosts (TradeEngine.mqh around line 5366) the Bybit branch becomes, for a
long with entry E, stop S, taker t, slippage s, exit multiplier m, impact i:
  fee_per_base      = E*t + S*t
  slippage_per_base = E*s + S*s*m
  impact_per_base   = E*i          (i = 0 here, impact source pre_sizing_not_walked: Python walks
                                    the real book at submit and re-gates with it)
  total_per_base    = fee_per_base + slippage_per_base + impact_per_base
  risk              = E - S
  commission_r = fee_per_base / risk; slippage_r = slippage_per_base / risk;
  total cost R = total_per_base / risk;  bps = total_per_base / E * 10000;  pct = bps / 100
This is exactly python/bybit_spot/cost.py per_base_cost; read it and match term for term. The
spread is NOT added (it would double count: the marketable entry is priced at the live ask and
exit slippage carries the exit crossing); record spread / risk only as a diagnostic spread_r.
Read _TotalExecutionCostR and _CanonicalNetRewardAfterCostR and make sure that in Bybit mode the
total they use equals total cost R above exactly once (no spread, no second commission term).
MT5 mode keeps its current formula untouched.
_ExecutionCostHardGate: in Bybit mode reject when total cost R > manifest max_total_cost_r with
the unchanged stable reason execution_cost_r_too_high (one authority: the Python config via the
manifest); a missing or invalid cost model fails closed with bybit_cost_model_unavailable. Emit
[bybit_cost_model] symbol= entry= stop= taker= fee_source= slippage= exit_mult= impact=0
impact_source=pre_sizing_not_walked fee_r= slippage_r= total_r= total_bps= total_pct= spread_r=
max_total_cost_r= action= (journal-on-change keyed per symbol, like the existing
[broker_cost_estimate] line).
_SpreadWithinLimits (around line 8665): in Bybit mode it never rejects; it still logs
[spread_gate] with action=diagnostic_only_total_cost_model. MT5 mode unchanged.

## W3 - correlation filter before the AI request (B2), mirroring python evaluate_exposure
The portfolio scheduler at the end of the scan (around TradeEngine.mqh lines 17400-17505) ranks
symbols into selected_symbols[] (strongest first, with selected_scores[]) and then queues one
group per symbol with _QueueCandidateGroup. Insert _ApplyCorrelationFilter between the ranking
loop and the queue loop, Bybit-only, so a blocked symbol never costs a provider call:
- policy disabled -> no-op, one [correlation_filter] action=disabled line per scan.
- held set = HeldBybitSymbols() plus symbols with an armed watchlist plan plus symbols with a
  pending AI request (m_pending_ai), mapped to Bybit symbols.
- walk selected_symbols in rank order. If the candidate correlates >= threshold with any held
  symbol other than itself (take the highest such correlation) -> block_existing_exposure,
  reason correlated_with_open_spot_exposure. Otherwise, if it correlates >= threshold with an
  already-admitted candidate of this scan (first match in admission order) ->
  block_cluster_duplicate, reason duplicate_of_stronger_same_scan_candidate, cluster winner = that
  admitted symbol. Otherwise allow, reason no_correlated_duplicate_exposure. A pair that is absent
  or not OK never blocks (allow, correlation_state INSUFFICIENT_SAMPLES or UNAVAILABLE).
  These action and reason strings must be identical to python/bybit_spot/correlation.py.
- remove blocked symbols from selected_symbols before the queue loop, set their candidates'
  scheduler_action to correlation_blocked and scheduler_reason to the reason, and record a setup
  reject through the existing _LogSetupReject(symbol, portfolio, <reason>, details) so the funnel
  table shows it.
- one line per decision: [correlation_filter] symbol= bybit_symbol= rank= score= action= reason=
  counterpart= correlation= samples= threshold= cluster_id= cluster_members= cluster_winner=
  correlation_state=
Long-only Spot: only buy candidates are compared.

## W4 - candidate volume features (B1, MQL-owned per MIGRATION_CONTRACT 6.1)
_ComputeVolumeFeatures(TradePlan &p), Bybit-only, from the candidate symbol's closed bars on
InpEntryTF (read _ImportHistory in BybitBridge.mqh first to learn which rate field carries the
imported Bybit volume - tick_volume or real_volume - and use that one). New input
InpBybitVolumeWindowBars (default 48, minimum 10). Deterministic features stored on TradePlan:
volume_feature_state (OK | INSUFFICIENT_HISTORY | UNAVAILABLE), vol_last_closed, vol_mean,
vol_median, vol_relative (last closed / mean of the prior window), vol_disp_relative (volume of
the displacement bar identified by p.po3.t_disp divided by the mean of the window before it; 0
with the state when the bar is not found), vol_acceleration (mean of the last 3 closed / window
mean), vol_abnormal_score (robust z = (last - median) / (1.4826 * MAD), 0 when MAD is 0). Call it
wherever _EstimateExecutionCosts is called for a candidate plan. It is context only: it gates
nothing (a volume gate would be a strategy change). Log [volume_features] with every field,
journal-on-change per symbol. Also copy the manifest 24h context (Volume24h accessor) onto new
TradePlan fields (turnover_24h, volume_24h, change_24h, turnover_rank, volume_rank,
volume_universe_size, market24h_state) at the same point.

## W5 - sessions are analytical only in Bybit mode (B5)
Grep TradeEngine.mqh and the other includes for every session-close, market-close, weekend,
rollover, flatten, cancel-at-session-end or trade-session availability check
(InpCloseManagedTradesBeforeMarketCloseMin, SymbolInfoSessionTrade, SESSION_, rollover, weekend,
market_closed, _IsMarketOpen and similar). Crypto Spot trades 24/7: each such exit, cancel or
block must be unreachable in Bybit mode (many already return early with an
InpExecutionVenue == PO3_EXECUTION_BYBIT guard - list them). PO3 killzones and session names stay
as analytical context. Put the full audit table (site, line, Bybit behaviour, guard) in your
final message.

## W6 - tests: new python/tests/test_bybit_mql_part2_contract.py
Source-level governance tests in the style of python/tests/test_bybit_mql_contract.py (use the
repository MQL resolver in python/tests/mql_sources.py / MQL_STAGE), at least:
1. BybitBridge requires bybit_spot_active_universe_v2 and the literal equals
   bybit_spot.service.BybitSpotService.UNIVERSE_SCHEMA (this one fails until the architect bumps
   the Python constant - expected; do not edit service.py).
2. The Bybit cost branch contains the fee, slippage and exit-multiplier terms of per_base_cost and
   does not add the spread; a numeric fixture: compute python cost.per_base_cost for E=100, S=98,
   t=0.001, s=0.0005, m=1.5, i=0 and assert the MQL formula written as the same expression gives
   the same total R (parse the coefficients or document the mapping in the test).
3. _ExecutionCostHardGate reads max_total_cost_r from the manifest in Bybit mode.
4. _SpreadWithinLimits cannot return false when InpExecutionVenue == PO3_EXECUTION_BYBIT.
5. _ApplyCorrelationFilter is called after the scheduler ranking and before the first
   _QueueCandidateGroup, and its action and reason strings equal those in correlation.py.
6. _ComputeVolumeFeatures exists, is Bybit-guarded, and gates nothing.
7. Every session exit site in your audit table is Bybit-guarded.
Each test must fail against the pre-change source (say how you checked).

## Acceptance
1. Compile: powershell -NoProfile -ExecutionPolicy Bypass -File .crypto-orchestrator\runs\20260912T-mission-b\compile_isolated.ps1
   -> every Expert errors=0; no new warnings. It takes 3-4 minutes; run it after each batch of
   MQL edits, not after every line.
2. From python\: .\.venv\Scripts\python.exe -m pytest -q -p no:randomly tests/test_bybit_mql_part2_contract.py tests/test_bybit_mql_contract.py tests/test_governance_contracts.py
   -> 0 failures except the expected v2 schema-literal test.
3. The full suite once at the end (.\.venv\Scripts\python.exe -m pytest -q -p no:randomly),
   exact counts; failures in files you did not touch belong to other lanes: quote, do not fix.
No network calls. Do not pass --timeout to pytest.

## Final message (required)
Files changed with the functions touched; the exact cost formula as implemented; the
correlation filter placement (function and line); the sessions audit table; compile result
lines; exact test counts; anything not done and why.
