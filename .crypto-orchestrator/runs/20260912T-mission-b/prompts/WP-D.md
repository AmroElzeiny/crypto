# Lane WP-D - R2: split one approved entry into several protected child orders

You are a write-capable implementation worker in the crypto repository (your --dir).
The architect (Claude) supervises; your diff and every test will be re-run independently,
and the architect will prove the result live on Bybit Demo afterwards.
Read first: CLAUDE.md (Exchange safety, Risk semantics, Bybit boundary invariants),
python/CLAUDE.md, .crypto-orchestrator/current/MISSION.md row R2, and
.crypto-orchestrator/current/MIGRATION_CONTRACT.md sections 4 and 7.
Never read a file over 100 KB whole: grep, then ranged reads of at most 200 lines.

## Why
The reference system (..\bybit_spot_python) only clamps an oversized quantity to the exchange
per-order maximum, silently shrinking the trade. The operator asked for real splitting: when
the risk-sized quantity exceeds what one order may carry, place several child orders whose sum
is the sized quantity, each individually protected by its own exchange-native TP and SL.

## Files you may change
- python/bybit_spot/execution.py (submit_approved_plan and helpers it needs; the response)
- python/bybit_spot/state.py (additive columns and store methods only)
- python/bybit_spot/account.py (size_buy only: where the per-order maximum is applied)
- python/bybit_spot/config.py (three new settings below)
- python/bybit_spot_env.example (document the three settings)
- python/tests/test_bybit_spot_order_split.py (new)
Forbidden: every other file. Another lane is editing python/bybit_spot/rest.py,
python/bybit_spot/service.py and new retry/failure modules at the same time: do not touch them.
No MQL, no ai_*.py, no python/.env*. Never run a git command that changes the working tree or
index. Make no network call: tests use the existing fakes in python/tests (read
tests/test_bybit_spot_account_execution.py first and reuse its stack fixture and fake REST).

## Current code you must understand first
- execution.py submit_approved_plan (around lines 471-670): validates, sizes once with
  account.size_buy, derives execution_id = _execution_id(request) and orderLinkIds
  _order_link(role, execution_id), creates ONE trades row with store.create_trade, sends ONE
  Limit/IOC or Market order with attached takeProfit/stopLoss (tpOrderType/slOrderType Market,
  payload shape pinned by ATTACHED_ENTRY_PAYLOAD_KEYS / _assert_payload_shape), and recovers an
  uncertain create by orderLinkId (_recover_submission_or_raise). Duplicate code 170141 proves
  presence.
- account.size_buy: min(qty_by_risk, qty_by_funds, max_qty) floored to qty_step; max_qty is
  instrument.max_market_qty or max_limit_qty. The WP-B lane has just changed this function
  (cost-aware sizing, balance fallback, sizing_mode): read its final version and keep every one
  of its behaviours and log lines.
- state.py trades table: execution_id PRIMARY KEY, request_hash UNIQUE, entry_order_link
  UNIQUE; requests table keyed by request_id with request_hash; create_trade refuses a
  request_id whose stored hash differs. open_trades(), managed quantity and every lifecycle loop
  (maintain, verify_protection, reconcile, on_order, on_execution) are per trades row.

## Design (implement exactly this; if something in the code makes a point impossible, stop that
## point, keep the rest, and explain in the final message)
1. Settings (config.py, BybitConfig fields + from_env + validation, documented in
   bybit_spot_env.example):
   BYBIT_ORDER_SPLIT_ENABLED (default true),
   BYBIT_MAX_CHILD_ORDER_NOTIONAL (quote currency, Decimal, default 0 = no operator cap),
   BYBIT_MAX_CHILD_ORDERS (int, default 10, allowed 1..50).
   Pass them to the adapter the way the existing adapter settings are passed (find where
   BybitSpotExecutionAdapter is constructed in service.py - read only - and use constructor
   keyword arguments with these defaults; if service.py must pass them, list the exact one-line
   change needed in your final message instead of editing service.py).
2. Sizing: with splitting enabled, size_buy sizes the AGGREGATE quantity without the per-order
   exchange maximum (risk budget, funds, balance fallback and every minimum still apply). With
   splitting disabled the old clamp to the per-order maximum stays exactly as it is.
3. Child plan (a pure function, e.g. plan_child_quantities(instrument, total_qty, price,
   market, max_child_notional, max_children) -> ChildPlan, unit-tested on its own):
   child_max = per-order maximum for the order type, further limited to
   floor(max_child_notional / price, qty_step) when the cap is > 0.
   n = ceil(total / child_max). If n > max_children, the total is reduced to
   max_children * child_max (this only ever reduces risk) and sizing reports split_capped.
   Quantities: base = floor(total / n, step); hand out the remainder one step at a time to the
   first children while each stays <= child_max. Sum of children <= sized total, always.
   Every child must satisfy min_qty, min_notional at the order price and the protectable
   minimum size_buy already enforces (qty*(1-fee) floored >= min_qty and * stop >= min_notional).
   If a child cannot, reduce n by one and redistribute; if no n >= 1 works, reject with
   order_split_child_below_exchange_minimum. n == 1 is the normal, unsplit case and must
   produce byte-identical payloads, links and responses to today (existing tests prove it).
   Log one line: [order_split] symbol= total_qty= child_count= child_qtys= child_max_qty=
   exchange_max_qty= max_child_notional= price= capped= reason=
4. Identity: parent_execution_id = _execution_id(request) (unchanged). For n == 1 the single
   trades row keeps execution_id = parent id (backward compatible). For n > 1 child i (1-based)
   has execution_id = sha256(parent_execution_id + |child| + i + | + n), its own links
   _order_link(e/t/s, child_execution_id), its own request_id = request_id + :c + i + of + n,
   and a child request dict = the parent request plus parent_execution_id, child_index,
   child_count, child_qty (so request_hash stays UNIQUE per row).
   Additive, idempotent state migration (same pattern as the existing ALTER TABLE loop):
   trades.parent_execution_id TEXT NOT NULL DEFAULT '', trades.child_index INTEGER NOT NULL
   DEFAULT 0, trades.child_count INTEGER NOT NULL DEFAULT 0, plus an index on
   parent_execution_id. Record the parent request in the requests table under the original
   request_id with state and aggregate response, so set_request_result keeps working.
5. Submission: create ALL child rows first, in one transaction, then submit children in index
   order, each through the existing single-order path (same payload builder, same shape
   assertion, same recovery). Refactor submit_approved_plan into a parent function and a
   per-child submit helper rather than duplicating the payload code.
   - A child definitively rejected by the exchange: that child REJECTED as today; every child
     not yet sent is closed as REJECTED with ambiguity_reason='' and
     status reason sibling_child_rejected_before_submit, protection_state NOT_REQUIRED,
     reconciliation_state RECONCILED; children already accepted stay live and protected.
   - A child whose create is ambiguous: recovery by its own orderLinkId exactly as today; if it
     stays ambiguous, close every not-yet-sent child as above (reason
     not_submitted_after_sibling_ambiguity) and then raise the ExecutionAmbiguous as today.
   - Pre-submit gates (private stream, reconciliation, max_open_trades,
     open_protection_obligations) run once for the parent, before any child row exists.
   - max_open_trades must count plans, not rows: children of one parent count once.
6. Idempotency: resubmitting the same parent request returns the aggregate response with
   idempotent=true and makes no REST call; a different payload under the same identity still
   raises execution_identity_payload_mismatch.
7. Response: keep every existing top-level key with its current meaning for n == 1. For n > 1:
   execution_id = parent id, requested_qty = sum, state = REST_ACK when every child was
   accepted, PARTIAL_REST_ACK when some were, REJECTED when none; add child_count and children
   = list of per-child responses (the existing _response shape). The bus marks a file rejected
   only for state REJECTED (service.py, read only).

## Tests - python/tests/test_bybit_spot_order_split.py, at least
1. plan_child_quantities: exchange max split (e.g. max 10, total 25, step 1 -> 9,8,8), notional
   cap split, max_children cap reduces the total, min-notional merge, impossible -> reject.
   Property check over a grid of totals/steps: sum <= total, each <= child_max, each >= minimums.
2. n == 1 path: payload, links and response identical to the pre-change behaviour.
3. n > 1: every child payload passes _assert_payload_shape, carries takeProfit/stopLoss with
   tpOrderType=Market and slOrderType=Market, links unique and <= 36 chars, sum of qty <= sized.
4. idempotent resubmission: same children, zero new create calls.
5. child 2 of 3 rejected (non-retryable code): child 1 live, child 3 never sent, response
   PARTIAL_REST_ACK, ledger rows as specified.
6. child 2 of 3 times out and is not found: ExecutionAmbiguous raised, child 3 never sent and
   closed, reconciliation flagged exactly as the single-order path does.
7. max_open_trades counts a 3-child plan once.
8. state migration on a ledger created without the new columns keeps every row.
9. splitting disabled -> old clamp behaviour.
Each new test must fail against the pre-change code (say how you checked).

## Acceptance (from python\, venv interpreter, one pytest process at a time)
1. .\.venv\Scripts\python.exe -m pytest -q -p no:randomly tests/test_bybit_spot_order_split.py tests/test_bybit_spot_account_execution.py tests/test_bybit_spot_end_to_end.py
2. The full suite once at the end: .\.venv\Scripts\python.exe -m pytest -q -p no:randomly
   Exact counts. Failures in files you did not touch belong to other lanes: quote, do not fix.
Do not pass --timeout to pytest.

## Final message (required)
Files changed with functions touched; the child-plan algorithm as implemented; the ledger
migration; the exact response for n > 1; the one-line service.py change needed (if any);
exact test counts; anything not done and why.
