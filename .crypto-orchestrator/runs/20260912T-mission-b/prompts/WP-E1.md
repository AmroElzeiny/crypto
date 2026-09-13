# Lane WP-E1 - R6 retry matrix for every Bybit action + B9 precise failure categories

You are a write-capable implementation worker in the crypto repository (your --dir).
The architect (Claude) supervises; your diff and every test will be re-run independently.
Read first: CLAUDE.md (Exchange safety, Bybit boundary invariants), python/CLAUDE.md
(error-envelope and logging-authority rules), .crypto-orchestrator/current/MISSION.md rows R6
and B9, and .crypto-orchestrator/current/MIGRATION_CONTRACT.md sections 4 and 7.
Never read a file over 100 KB whole: grep, then ranged reads of at most 200 lines.

## Files you may change
- python/bybit_spot/rest.py
- python/bybit_spot/retry_policy.py (new)
- python/bybit_spot/failure_taxonomy.py (new)
- python/bybit_spot/service.py - ONLY process_one_request and the rejection it writes, plus
  imports
- python/tests/test_bybit_retry_matrix.py (new), python/tests/test_bybit_failure_taxonomy.py
  (new)
Forbidden: python/bybit_spot/execution.py, state.py, account.py, config.py (another lane is
editing them right now), every MQL file, ai_*.py, python/.env*. Never run a git command that
changes the working tree or index. No network calls: tests inject the opener/sleeper/clock
that BybitRestClient already accepts.

## R6 - every failed action has an explicit, tested retry rule
Today BybitRestClient.request retries every method the same way on transport errors, HTTP 429/5xx
and retCode 10000/10006/10016/10018, with a fixed exponential backoff inside one absolute
deadline. That is safe for reads. For writes it is safe ONLY because each write carries a
deterministic identity: the exchange deduplicates an order create by orderLinkId (duplicate
answers 170141, which the adapter already treats as proof of presence), a cancel of an absent
order answers 170213/110001 (proof of absence), and an amend sets an absolute target. A write
without such an identity must never be resent after an ambiguous failure.
1. retry_policy.py: one declarative table, one row per action the Bybit side performs. Find
   every call site first (grep rest.py for the endpoint paths and every self.rest.* use in
   python/bybit_spot/*.py, read only) and cover each: at least order_create, order_cancel,
   order_amend, native_stop_create (P3M), open_orders_read, order_history_read,
   execution_history_read, wallet_read, fee_rate_read, instruments_read, tickers_read,
   kline_read, orderbook_read, server_time_read, plus the non-REST actions websocket_public,
   websocket_private (reconnect + resubscribe + reconciliation request), file_bus_claim,
   file_bus_finish and manifest_publish (grep bus/websocket/service code, read only, and state
   what each does today). Row fields: action, method, path (REST) or component, retry_safe,
   idempotency_basis (e.g. deterministic_order_link_id_plus_duplicate_code_170141,
   absolute_target_state, read_only, reconcile_on_reconnect), retryable_conditions,
   max_attempts, backoff (initial, max, jitter), on_exhaustion (reconcile_by_order_link_id,
   fail_closed_next_cycle, mark_ambiguous, ...), and evidence (file:function that implements
   it). Also expose a render function that prints the table as markdown.
2. rest.py: make the retry decision come from that table. Rules:
   - POST /v5/order/create, /v5/order/amend and /v5/order/cancel may be retried after a
     transport failure or timeout ONLY when the payload carries a non-empty orderLinkId (or
     orderId for cancel/amend); otherwise the first ambiguous failure is raised immediately
     (never resent) - add a guard and a test that a create without orderLinkId is sent once.
   - retCode 10006 (rate limit): wait until the reset time Bybit publishes in the
     X-Bapi-Limit-Reset-Timestamp response header when present (bounded by the deadline;
     skip the retry if it does not fit), else the backoff. Check the current official Bybit V5
     rate-limit documentation behaviour from what the code and tests already assume; do not
     invent headers beyond X-Bapi-Limit-Status and X-Bapi-Limit-Reset-Timestamp.
   - HTTP 403 (IP rate-limit ban) is not retryable inside a request deadline: raise with
     code 403 and retryable False.
   - every retry logs one line: [bybit_retry] action= method= path= attempt= max_attempts=
     reason= wait_ms= idempotency_basis= remaining_ms=  (never a secret or a signature).
   - exhaustion keeps today's exceptions (BybitDeadlineExceeded / BybitAPIError) so every
     caller keeps working.
3. test_bybit_retry_matrix.py: one test per table row that exercises the real code path with a
   fake opener (fail N times then succeed / fail always), asserting attempt counts, waits and
   the no-resend rule; a test that every REST path used anywhere in python/bybit_spot has a
   table row (grep-based, so a new endpoint without a rule fails the suite); a test that the
   rendered markdown lists every row.

## B9 - precise failure categories, never an AI label
service.process_one_request writes a rejection with state REJECTED or AMBIGUOUS and
reason=str(exc). MQL and the research records cannot tell an exchange refusal from a local
validation failure from a missing websocket.
1. failure_taxonomy.py: classify(reason, exc) -> FailureClass(category, domain, retry_safe,
   operator_action) with categories at least: EXCHANGE_REJECTED (bybit_order_rejected:<code>),
   EXCHANGE_SUBMISSION_AMBIGUOUS, CONNECTIVITY_BLOCKED (private_websocket_not_connected,
   feed not ready), RECONCILIATION_BLOCKED (execution_reconciliation_incomplete:*),
   PROTECTION_PENDING_BLOCKED (native_protection_pending_blocks_new_exposure),
   RISK_SIZING_REJECTED (every SpotAccountError reason and cost/risk reasons such as
   execution_cost_r_too_high, risk_budget_*, insufficient_quote_balance*, quantity_below_minimum,
   notional_below_minimum, protectable_quantity_below_exchange_minimum, order_split_*),
   REQUEST_CONTRACT_REJECTED (schema/venue/identity/geometry/tick/expiry/forbidden-field
   reasons from _validate_request), CAPACITY_LIMIT (max_strategy_trades_reached),
   INTERNAL_ERROR (anything unclassified - and a test that fails if a known reason string in
   execution.py/account.py is unclassified: grep them from the source).
   domain is one of exchange | infrastructure | risk | contract | internal. Never ai.
2. process_one_request adds failure_category, failure_domain, retry_safe and
   decision_authority='execution_venue' (never an AI decision) to the rejection, and logs
   [execution_failure] request_id= category= domain= reason= broker_submission_attempted=.
   Keep every existing key and value.
3. test_bybit_failure_taxonomy.py: every category from a real exception raised by the real
   adapter/account where practical (reuse the fakes in tests/test_bybit_spot_account_execution.py),
   the unclassified-reason guard, and the rejection file content.

## Acceptance (from python\, venv interpreter, one pytest process at a time)
1. .\.venv\Scripts\python.exe -m pytest -q -p no:randomly tests/test_bybit_retry_matrix.py tests/test_bybit_failure_taxonomy.py tests/test_bybit_config_rest.py
2. The full suite once at the end: .\.venv\Scripts\python.exe -m pytest -q -p no:randomly
   Exact counts; failures in files you did not touch belong to other lanes: quote, do not fix.
Do not pass --timeout to pytest.

## Final message (required)
Files changed; the rendered retry table (markdown); every gap you found where a failed action
had no safe rule and what you did; the category table; exact test counts; anything not done.
