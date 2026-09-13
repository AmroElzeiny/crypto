# Lane WP-B - Cost-aware sizing, maximum-balance fallback, insufficient-balance retry, 24h turnover filter

You are a write-capable implementation worker in the crypto repository (your --dir).
The architect (Claude) supervises; your diff and every test will be re-run independently.
Read first: CLAUDE.md (sections Personal engineering orchestration, Exchange safety, Risk
semantics), python/CLAUDE.md, .crypto-orchestrator/current/MISSION.md rows B4, R3, R4, and
.crypto-orchestrator/current/MIGRATION_CONTRACT.md sections 4, 6 and 7.
Never read a large file whole: python/bybit_spot/execution.py is about 3000 lines - use grep
and ranged reads.

## Files you may change
- python/bybit_spot/account.py
- python/bybit_spot/config.py
- python/bybit_spot/universe.py
- python/bybit_spot/service.py - but NOT the UNIVERSE_SCHEMA constant (the architect owns it)
- python/bybit_spot/execution.py - ONLY the sizing call site(s) and the entry-order rejection
  path (submit_approved_plan, _marketable_limit_entry and what they call for sizing)
- python/bybit_spot_env.example
- python/tests/test_bybit_spot_sizing_fallback.py (new)
- existing python/tests/test_bybit_*.py ONLY where an expected number must change because the
  cost model became more conservative; never loosen or delete a safety assertion.
Forbidden: changing python/bybit_spot/cost.py semantics (import it), any .mqh or .mq5 file,
ai_*.py, decision_*.py, python/.env* (unreadable to you anyway). Other workers are editing the
AI provider files and the MQL files right now: never revert or reformat their changes and never
run a git command that changes the working tree or index.

## Reference behaviour (read-only copy)
.crypto-orchestrator/runs/20260912T-mission-b/reference/bybit_spot_python/execution.py
- lines 2041-2131 size_for_plan: risk budget, spendable quote, full-available-quote fallback on
  a risk shortfall, clamp to the max order qty;
- lines 2347-2467 the insufficient-balance retry: refresh the wallet, recompute from 0.99 of
  the refreshed quote, retry once under a new orderLinkId only when strictly smaller, give up
  on a second insufficient-balance reject, on a duplicate link, or on order value below minimum.

## R-B1 (B4) cost-aware sizing through the single cost definition
account.size_buy today prices cost inline as (entry + stop) * (fee_rate + slippage_rate).
Replace that with bybit_spot.cost.per_base_cost(...) - the one definition the manifest, the
persistence rows and the EA parity test use - so that
worst-case loss per base = (entry - stop) + per_base_cost(entry, stop, taker, slippage, exit_multiplier, impact).
- taker = the per-symbol account taker rate from the service FeeRateBook (rates(symbol)); when
  the book has no row it returns the configured fallback with a fallback source - keep that and
  carry the source into the sizing result.
- exit_multiplier = config.cost_slippage_exit_multiplier; impact = the orderbook impact already
  computed on the submit path if one exists (grep orderbook_impact_rate), otherwise 0 with the
  existing not-requested source. Do not invent a new impact model.
- qty_by_risk = risk_budget / worst_case_loss_per_base. The sizing result must expose the
  ExpectedTradeCost of the final quantity (cost.expected_trade_cost) so execution.py persists it
  (the state store already has expected_cost_json - grep it and wire it if it is not wired).
- If total_r of the final quantity > config.max_total_cost_r, reject with the stable reason
  execution_cost_r_too_high. Check first whether submit already enforces this: one gate, not two.

## R-B2 (R3) maximum-balance fallback
New config: BYBIT_USE_MAX_BALANCE_ON_RISK_SHORTFALL (bool, default true) and
BYBIT_MAX_BALANCE_FALLBACK_PCT (Decimal, default 0.99, valid 0 < x <= 1, otherwise a config
error at load). The shortfall is exactly: the risk-sized quantity costs more than the free quote
balance, i.e. qty_by_risk * entry * (1 + taker + slippage + impact) > available_quote_balance.
- enabled: qty_by_funds = available_quote * pct / (entry * (1 + taker + slippage + impact));
  qty = floor_step(min(qty_by_risk, qty_by_funds, max_qty)). The resulting risk is LOWER than
  requested, never higher. Emit one INFO log line:
  [sizing_balance_fallback] symbol= requested_risk= actual_risk= available_quote= pct= qty_by_risk= qty_by_funds= qty=
- disabled: reject with risk_budget_exceeds_available_balance.
- The result carries sizing_mode = risk | balance_fallback | max_qty_cap (the binding
  constraint), requested_risk_quote and actual_risk_quote (worst case, cost included).
- Every existing rejection stays: quantity_below_minimum, notional_below_minimum,
  protectable_quantity_below_exchange_minimum, insufficient_quote_balance.

## R-B3 (R3) insufficient-balance reject: refresh and retry once
When /v5/order/create for an ENTRY returns a definitive insufficient-balance rejection (Bybit
Spot retCode 170131; define INSUFFICIENT_BALANCE_CODES = frozenset({170131}) in exactly one
place), no order exists, so a resubmission under a NEW link cannot duplicate exposure. Then:
refresh the wallet once (use the account refresh the service already has), re-size with the
fallback pct, and resubmit ONCE under a new deterministic link (derived from the existing
_order_link(role, execution_id) with a distinct role such as entry_r1) only when the new
quantity is smaller than the rejected one by at least half a qty step and still passes every
minimum. Otherwise, or on a second 170131, end the execution rejected with
insufficient_quote_balance_after_refresh. Log [entry_insufficient_balance_retry] with the old and
new qty, the refreshed balance and the action. Every other error, and every ambiguous transport
outcome, keeps the existing ExecutionAmbiguous / reconcile-by-link path and is never resubmitted.

## R-B4 (R4) 24h turnover minimum
New config BYBIT_UNIVERSE_MIN_TURNOVER_24H (Decimal quote notional, default 1000000, 0 disables,
negative is a config error). UniverseBuilder applies it to the eligible tickers BEFORE the
gainer, loser and turnover rankings, so a low-liquidity coin can never enter through the gainer
or loser lists. Managed symbols stay exempt (they already become managed_only rows). volume_24h
(base units) is never used as the threshold. The service passes the config; the manifest root
gains min_turnover_24h (string) and excluded_low_turnover_count (int); the startup banner shows
the value; log [universe_turnover_filter] min= excluded= sample= (first 10 excluded symbols).

## Env example and config
Add every new key to python/bybit_spot_env.example with its default and a one-line comment.
Parse and validate them in config.py next to the existing keys.

## Tests - new file python/tests/test_bybit_spot_sizing_fallback.py, at least:
1. size_buy prices cost with cost.per_base_cost (the same Decimal as calling it directly) and
   worst-case loss (price risk + cost) <= risk budget.
2. The fee-book fallback source is carried into the result.
3. Fallback enabled: balance-bound sizing uses pct of the balance, actual risk < requested,
   sizing_mode=balance_fallback, the log line is emitted (assertLogs).
4. Fallback disabled: reject risk_budget_exceeds_available_balance.
5. Max qty binds: sizing_mode=max_qty_cap.
6. execution_cost_r_too_high when total_r > max_total_cost_r.
7. 170131 -> one refresh -> one retry under a new link with a smaller qty; the retry rejected
   170131 again -> execution rejected insufficient_quote_balance_after_refresh with exactly two
   create calls; refreshed qty not smaller -> no retry and one create call; an ambiguous
   transport error -> no retry.
8. Universe: low-turnover gainer and loser excluded; a managed low-turnover symbol is still
   present as managed_only; threshold 0 disables; a negative config is rejected.
9. The manifest carries min_turnover_24h and excluded_low_turnover_count.
Use the fakes the existing bybit tests already use (grep python/tests for them). No network.

## Acceptance - run from python\ with the venv interpreter, one pytest process at a time
1. .\.venv\Scripts\python.exe -m pytest -q -p no:randomly tests/test_bybit_spot_sizing_fallback.py tests/test_bybit_spot_account_execution.py tests/test_bybit_spot_universe_market.py tests/test_bybit_config_rest.py tests/test_bybit_spot_end_to_end.py
   -> 0 failures.
2. The full suite once at the end: .\.venv\Scripts\python.exe -m pytest -q -p no:randomly
   Report exact counts. A failure in a file you did not touch belongs to another lane (known
   right now: the provider-mode agreement test in test_openrouter_provider_contract, owned by
   lane WP-A): quote it, do not fix it.
No network calls. Do not pass --timeout to pytest.

## Final message (required)
Files changed, one line each; the exact new sizing formula; every new config key with its
default; exact test counts from the command output; anything not done and why.
