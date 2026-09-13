# Manual testing readiness -- Bybit Spot

Generated 2026-09-12T17:46:31+03:00. Verified by the architect directly (no OpenCode).

## One-line status

Everything except the final order submission is ready and testable right now.
Order submission is held by the startup reconciliation until
**2026-09-13T12:37:23Z (15:37:23 local)** -- three `p3probe...` orders this
mission's own retry probe left on the Demo account at 12:36-12:37Z today, plus
their two executions, sit inside the 24 h lookback and no state database owns
them. That refusal is the designed fail-closed behaviour and was not weakened.

## Check it yourself, any time

```powershell
cd C:\Users\amroe\Downloads\NovaAIS_Systems\Trading\PO3_Codex\crypto\python
.\.venv\Scripts\python.exe -m bybit_spot.preflight
```

`-m` resolves `bybit_spot` from the working directory, so it must be run from
`python\` -- from the repository root it fails with `No module named 'bybit_spot'`.

Read-only by construction: its REST client refuses every mutating endpoint, the
state database is copied before anything touches it, the bus is only inspected,
and credentials are reported as set/unset and never read. Exit code 0 means the
service can trade; 1 means it cannot, and `blocking` names why. `--json` prints
the full report, `--out <path>` saves it.

Measured at 2026-09-12T15:33:53Z (`evidence/READINESS_preflight.json`, the latest of two runs three hours apart that agree on every line):

| Check | Result |
|---|---|
| runtime_dependencies | pass (websocket-client present in the venv) |
| configuration | pass -- environment `demo`, venue `BYBIT`, REST `https://api-demo.bybit.com`, both credentials set |
| clock_drift | pass -- -124 ms against a 2500 ms budget (half the 5000 ms recv window) |
| instrument_catalog | pass -- 538 Spot instruments, 397 tradable USDT pairs |
| account | pass -- 99,999.36 USDT, 26 coins, real taker fee 0.001 read from the account API |
| bus | pass -- all seven directories exist and are writable, 0 pending execution requests |
| state_database | pass -- 0 open trades, no ambiguity (the two 2026-09-11 dust rows are correctly excluded as `DUST_BELOW_QTY_STEP`) |
| reconciliation | **blocked** -- `orphan_orders`: `p3probeA/C/S bfad981e75` plus two executions; clears 2026-09-13T12:37:23Z |

Nothing else is blocking. Foreign activity on the account (30 orders, 19
executions from manual use) is recorded and does **not** block: it would only
block by encroaching on inventory the strategy owns, and it does not.

## The service itself boots, and the market side is fully live

Proven against the live Demo account with a read-only REST client, the bus and
the state database redirected to a scratch tree, so nothing deployed was
written and no order was placed (`evidence/READINESS_service_boot.json`):

| Measured | Value |
|---|---|
| universe | 28 symbols, 326 excluded by the 1,000,000 24 h turnover floor |
| M1 history | 27 of 28 ready; cold bootstrap took 913 s, warm 104 s |
| volume features | 27 symbols |
| correlation | 27 symbols, 351 pairs, no fault |
| fee rates | live from the account API, taker 0.001 |
| cost ceiling | `max_total_cost_r` 0.24 |
| manifest | `active_universe.json`, schema `bybit_spot_active_universe_v2`, 69,918 bytes, `universe_fresh=true` |
| new entries | blocked, reason `startup_reconciliation_required` -- the same gate the preflight names, nothing else |

Kline pages that time out are refetched by the bounded retry
(`[kline_page_retry] ... action=refetch_page`); those lines are the fix working.

The AI gate is ready too: `ai_gate.py validate-runtime` reports
`blocking_reasons: []`, `valid_for_live_authority: true`, provider healthy,
all four structured schemas valid and `ledger_integrity_status: CLEAN`.

## Before you can test in MetaTrader: the terminal tree is not synced

The Bybit build exists in the repository and compiles clean (4 programs, 0
errors, 0 warnings), but the deployed terminal still runs the MT5-only build:

* `BybitBridge.mqh` is **absent** from the deployed include directory;
* 14 of the 15 further includes differ from the repository (only one is identical);
* the deployed `PO3_AIGate_ScannerEA.mq5` differs too (17,661 b deployed vs
  20,170 b in the repository) and its `.ex5` is dated 2026-09-09, before this
  work;
* `PO3_AIGate_PositivePath_Harness.mq5` is absent, and both self-tests differ.

Deploying is your step (nothing here writes into the terminal tree). From the
repository root:

```powershell
cd C:\Users\amroe\Downloads\NovaAIS_Systems\Trading\PO3_Codex\crypto
$term = "$env:APPDATA\MetaQuotes\Terminal\0148BD5691B65B0F2157627A4231F3DE\MQL5"
Copy-Item "MT5_PO3_Codex Include\*.mqh"  "$term\Include\MT5_PO3_Codex\" -Force
Copy-Item "MT5_PO3_Codex Experts\PO3_AIGate_ScannerEA.mq5" "$term\Experts\MT5_PO3_Codex\" -Force
```

Then recompile in the **FxPro** MetaEditor
(`C:\Program Files\FxPro - MetaTrader 5\metaeditor64.exe`) and confirm the
`.ex5` timestamp is newer than every `.mqh` before trusting a run.

## Running a manual session

1. Start the authority service (it owns the exchange; the EA never calls Bybit):
   ```powershell
   cd C:\Users\amroe\Downloads\NovaAIS_Systems\Trading\PO3_Codex\crypto\python
   .\.venv\Scripts\python.exe -m bybit_spot.service
   ```
   The first start downloads M1 history for the whole universe and takes
   minutes. Kline pages that time out are refetched automatically -- the
   `[kline_page_retry] ... action=refetch_page` lines are the fix working, not a
   fault. The service logs to `<bus>\logs\bybit_spot.log`.
2. Start the AI gate -- it is a separate process, and without it the EA's
   requests are never answered:
   ```powershell
   cd C:\Users\amroe\Downloads\NovaAIS_Systems\Trading\PO3_Codex\crypto\python
   .\.venv\Scripts\python.exe ai_gate.py run --workers 2
   ```
   `ai_gate.py validate-runtime` checks the provider and authority configuration
   without processing anything. Note the measured routing state: the OpenCode Go
   usage limit is exhausted, so every primary call returns `429
   GoUsageLimitError` and falls back once to `gpt-5.6-luna`. Decisions still
   complete `FULL_STRUCTURED` (analyst 42.6 s, critic 13.0 s, adjudicator 7.8 s
   in the O4 run), the failed first leg only costs latency.
3. Attach `PO3_AIGate_ScannerEA` to a chart and set **`InpExecutionVenue` =
   `PO3_EXECUTION_BYBIT`** (it defaults to MT5 and will otherwise trade the
   broker, not Bybit).
4. Watch `<bus>\logs\ai_gate.log`, `<bus>\logs\bybit_spot.log` and the EA journal.

Two things already in place, so they are not surprises: the bus config file
`execution_venue.json` already declares `execution_venue=BYBIT` (written by the
2026-09-12 service run), and `<bus>\responses` holds 49 answers from the
2026-09-08 to 2026-09-11 sessions that MT5 never collected because no EA was
attached. They carry old request identities, so a new session cannot consume
them; they are clutter, not a hazard, and the gate's own janitor ages them into
`stale`.

## What you can prove today, before the gate opens

Everything upstream of the order itself runs normally: universe and 24 h
turnover ranking, volume features, the correlation filter, the cost model and
its `total_r` ceiling, the AI request and its decision, and every EA-side gate.
A submission that reaches the service is refused with
`execution_reconciliation_incomplete:orphan_orders` and sends nothing -- so a
full dry run of the whole chain is available now, and only the order is held.

Tomorrow after 12:37:23Z, re-run the preflight; when it prints `ready`, the same
chain places the order.

## Two operational rules that matter

* **Never place a manual order whose `orderLinkId` starts with `p3`.** That is
  the strategy identity prefix: any such order the service does not own blocks
  every trade for 24 hours from the moment it was created. This is exactly what
  is blocking now.
* Manual orders under any other identity are fine. They are recorded as foreign
  and only block if they consume inventory a managed trade is holding.

## Verification behind this document

* Python suite: **1391 passed, 12 skipped, 604 subtests**, 0 failed.
* Isolated MQL compile: 4 programs, **0 errors, 0 warnings**
  (`evidence/MQL_compile_final.txt`).
* The nine section-11 proofs: 43 tests passed (`evidence/nine_proofs_tests.txt`).
* The preflight's own guarantees were falsified **12/12**
  (`evidence/READINESS_preflight_falsification.json`, 21 tests green again after
  the source was restored). Each of these twelve mutations, applied one at a
  time to `preflight.py`, makes the suite fail: letting a mutating REST method
  through, skipping the state-database copy, letting the bus check create
  directories, putting a credential value in the report, scoring the closed
  private stream as blocking, dropping the orphan ages, leaving orphan
  executions undated, accepting a non-allow-listed endpoint in the
  configuration check, opening a session after a failed configuration check,
  opening a session against a non-allow-listed URL, widening the clock budget
  past the signing window, and unfreezing the reconciliation preview clock.

<!-- penalty-and-outcome:begin -->
## Weak-trade penalty and closed-trade recording (Bybit Spot) -- 2026-09-12T20:19:24Z

Scope per operator instruction: recording after close, weak-trade penalties,
verification and report. **Paused by the operator, not implemented:** the learning
tool, the TP1 partial take-profit, and the consecutive-loss trading halt.

### What exists

* `bybit_spot/penalty.py` -- a pure port of `PenaltyWatcher` for long Spot trades:
  stuck / MAE / giveback warnings, structural (swing / manipulation low) thesis
  invalidation, dealing-range and FVG escalation, strike-scaled cuts, forced full
  close at `close_strikes`, per-episode action identity, retry and reduction
  cooldowns, retry limit -> terminal (original protection retained).
* `bybit_spot_management_v1` block written by `_BybitManagementJson`
  (`TradeEngine.mqh`) and carried by `BybitBridge::QueueOpen` together with
  `trade_key`; validated strictly by the adapter (malformed block -> refused before
  any order). Absent block -> Python defaults, recorded as `python_defaults`.
* Execution: reductions run through the strategy-exit machine (cancel protection,
  market sell the cut, re-arm a native stop for the remainder). An
  attached-TP/SL trade is switched to native stop + strategy-managed target before
  its first reduction.
* `bybit_spot/outcome.py` -- `bybit_spot_trade_outcome_v1`: ledger row first-class
  (`trades.outcome_json`), file under `bybit/trade_outcomes/`, idempotent, swept
  every 60 s and at startup reconcile.
* `BYBIT_PENALTY_ENABLED` (default true), announced in the startup banner.

### Named Spot deviations from the MT5 watcher

1. A cut below the exchange minimum is raised to the minimum (`cut_raised_to_exchange_minimum`).
2. A remainder that could not carry its own stop escalates to a full close.
3. Closed-bar confirmation reads REST klines; unreadable or stale series never confirm.
4. The MT5 asset-class policy file mode is refused (`management_confirmation_mode_unsupported`).
5. Attached TP/SL cannot be re-attached to held inventory, hence the switch in the section above.

### Verification

* Python suite: **1484 passed, 12 skipped, 604 subtests (2026-09-12T20:11Z)**.
* `tests/test_bybit_penalty_and_outcome.py`: 36 tests; source falsification
  **22/22** mutations caught (Python and MQL).
* Isolated MQL compile: 4 programs, 0 errors, 0 warnings (isolated build po3_crypto_mql_build_20260912_225236).
* Bybit Demo end to end (`evidence/PENALTY_demo_e2e_evidence.json`), verdict
  **proven_on_demo**, mutation hosts ['https://api-demo.bybit.com']. The trigger levels were
  synthetic probe inputs; every order, fill, cancel, stop and kline is Demo's own.

| check | result |
|---|---|
| `closed_bar_read_from_rest` | PASS |
| `A_partial_cut_succeeded` | PASS |
| `A_attached_row_cancelled_before_sell` | PASS |
| `A_switched_to_native_stop_and_strategy_target` | PASS |
| `A_remainder_reprotected_by_native_stop` | PASS |
| `A_outcome_recorded_ledger_and_file` | PASS |
| `B_penalty_full_close_succeeded` | PASS |
| `B_outcome_recorded_ledger_and_file` | PASS |

### Operator notes

* Earlier probe identities were acknowledged **only in the probe's own state database**
  (`probe_bus/.../penalty_probe.sqlite3`). The five acknowledgement rows written earlier into the
  deployed database remain; undo with `python -m bybit_spot.orphans forget --identity <id>`.
* Set the universe refresh interval in `python/.env` to 900 seconds for the 15-minute scan cadence.
<!-- penalty-and-outcome:end -->
