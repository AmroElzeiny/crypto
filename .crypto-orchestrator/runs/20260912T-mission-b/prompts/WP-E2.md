# Lane WP-E2 - B4 realized cost, B8 research records, B7 Spot managed-exposure lifecycle

You are a write-capable implementation worker in the crypto repository (your --dir).
The architect (Claude) supervises; your diff and every test will be re-run independently, and
the architect will prove the result on a live Bybit Demo round trip afterwards.
Read first: CLAUDE.md (Exchange safety, Risk semantics), python/CLAUDE.md,
.crypto-orchestrator/current/MISSION.md rows B4, B7, B8, .crypto-orchestrator/current/
MIGRATION_CONTRACT.md sections 4, 6 and 7. Never read a file over 100 KB whole: grep, then
ranged reads of at most 200 lines.

## What already exists (read it, do not rewrite it)
- python/bybit_spot/cost.py: expected_trade_cost -> ExpectedTradeCost (as_row), per_base_cost,
  realized_trade_cost(symbol, base_coin, quote_coin, entry_fills, exit_fills, planned_entry,
  planned_stop, planned_exit) -> RealizedTradeCost (as_row), cost_prediction_error(expected,
  realized). BUY fees are charged in the base coin and converted at that leg's average price.
- python/bybit_spot/state.py: trades columns expected_cost_json, realized_cost_json,
  cost_error_json (never read by an authority path); research_records table with
  field_authority_json; record_research(...) and research_records(...).
- Earlier lanes: WP-B made sizing cost-aware (read account.size_buy and its caller in
  execution.submit_approved_plan: sizing_mode, ExpectedTradeCost); WP-D added child orders
  (parent_execution_id, child_index, child_count); WP-E1 added failure_taxonomy.py and
  retry_policy.py. Read their final code first and build on it.

## Files you may change
- python/bybit_spot/execution.py, state.py, service.py (manifest exposure fields only),
  cost.py (only if a helper is missing), research.py (new, optional)
- python/tests/test_bybit_spot_cost_lifecycle.py (new), python/tests/test_bybit_research_records.py
  (new), python/tests/test_bybit_spot_exposure_lifecycle.py (new)
Forbidden: account.py sizing math, config.py risk defaults, rest.py, every MQL file, ai_*.py,
python/.env*. Never run a git command that changes the working tree or index. No network.
Nothing you add may feed back into sizing, gating or protection: realized cost and research
records are evidence only (python/CLAUDE.md: no silent trading-authority mutation).

## B4 - persist expected cost, realized cost, cost error, slippage and commission
1. At trade creation (each child row for split plans) persist expected_cost_json = the
   ExpectedTradeCost row sizing used (if WP-B already persists it, verify and test it instead).
2. When a trade's managed inventory is closed (find the transition: _managed_inventory_closed,
   on_execution, maintain/_advance_strategy_exit, reconcile), compute realized_trade_cost from
   the trade's own executions rows (entry fills = BUY rows of the entry link; exit fills = SELL
   rows of the strategy's TP/SL/exit links), planned_entry = the plan entry, planned_stop, and
   planned_exit = the price the exit was aiming for (TP price for a take-profit fill, stop for a
   stop fill, the observed bid for a strategy exit); then cost_prediction_error; persist
   realized_cost_json and cost_error_json exactly once per trade (idempotent on replayed events
   and on reconcile), and log [trade_cost_realized] execution_id= symbol= expected_r=
   realized_r= error_r= entry_fee_quote= exit_fee_quote= entry_slippage_quote=
   exit_slippage_quote= complete= incomplete_reason=.
3. A partially exited trade records an incomplete realized row (complete=false) and is updated
   when the rest closes.

## B8 - research records with per-field authority
Write research records at these stages through store.record_research: plan_submitted (request
identity, symbol, sizing_mode, sized qty, child plan, expected cost row), entry_filled,
protection_verified, trade_closed (realized cost row, cost error, gross and net PnL in quote and
in R), execution_rejected (failure_category and domain from failure_taxonomy). Every payload key
carries a field_authority entry, one of authoritative | derived | diagnostic | research_only
(authoritative = an exchange fact or a code-owned plan value; derived = computed from
authoritative inputs; diagnostic = tells how far to trust other fields, e.g. fee_rate_source,
impact_source; research_only = calibration evidence such as cost_error_*). A missing
classification must raise, not default. Records are best-effort evidence: a failure to write one
is logged ([research_record_failed]) and never blocks or alters trading.

## B7 - Spot managed-exposure lifecycle
1. One pure function managed_exposure_state(trade_row, orders, executions) returning NONE |
   ENTRY_PENDING | HELD_PROTECTED | HELD_UNPROTECTED | EXITING | CLOSED, and use it where the
   manifest publishes has_managed_exposure / has_active_entry_order / strategy_managed_qty
   (service.py publish_manifest) plus a new per-symbol managed_exposure_state field, so the
   manifest flags are derived from one definition.
2. Short signals: an OPEN request with side SELL is already refused (spot_open_must_be_long_buy);
   make sure it is classified REQUEST_CONTRACT_REJECTED by failure_taxonomy and recorded as an
   execution_rejected research record with reason spot_long_only_short_signal_non_trading, and
   that nothing is closed or cancelled as a side effect.
3. test_bybit_spot_exposure_lifecycle.py walks one trade through every state with the existing
   fakes (create -> REST ack -> fill -> attached protection verified -> TP fill -> closed; and a
   stop-fill variant; and a 2-child split plan), asserting the manifest flags at every step.

## Acceptance (from python\, venv interpreter, one pytest process at a time)
1. .\.venv\Scripts\python.exe -m pytest -q -p no:randomly tests/test_bybit_spot_cost_lifecycle.py tests/test_bybit_research_records.py tests/test_bybit_spot_exposure_lifecycle.py tests/test_bybit_spot_account_execution.py tests/test_bybit_spot_end_to_end.py
2. The full suite once at the end: .\.venv\Scripts\python.exe -m pytest -q -p no:randomly
   Exact counts; failures in files you did not touch belong to other lanes: quote, do not fix.
Do not pass --timeout to pytest.

## Final message (required)
Files changed; where each record and each cost row is written (function, line); the field
authority table; the lifecycle state table; exact test counts; anything not done and why.
