# Supervisor report contract

Required final files:
- `SUPERVISOR_REPORT.json`
- `SUPERVISOR_REPORT.md`

Wrapper-owned transcript files:
- `SUPERVISOR_STDOUT_RAW.txt`
- `SUPERVISOR_STDOUT.txt`

The supervisor must never write, append, truncate, rename or delete wrapper-owned transcript files.
Optional narrative:
- `SUPERVISOR_NARRATIVE.md`

## Mandatory report content

### Identity and baseline
- run ID;
- branch and baseline commit;
- pre-existing working-tree state;
- exchange mode;
- unrelated changes preserved.

### Runtime authority
State the executable owner of:
- strategy decisions;
- market data;
- execution;
- risk sizing;
- durable/local state;
- runtime entrypoint/scheduler.

Classify MT5 and Bybit paths with evidence.

### Models
For every actual agent invocation record:
- role;
- exact model ID;
- variant if any;
- purpose;
- result.

Planned-but-unused models are not actual usage.

### Requirement accounting
Every mission requirement ID must be present with:
- PASS
- BLOCKED
- ESCALATED

Each PASS needs concrete evidence.

### Migration matrix
For migration-sensitive changes record each affected behavior as:
- PRESERVE_INTENT
- PROVIDER_ADAPTATION
- INTENTIONAL_STRATEGY_CHANGE
- BUG_FIX
- UNKNOWN_REQUIRES_DECISION

### Work-package ledger
For each package:
- objective;
- owning worker/model;
- files inspected;
- files changed;
- attempts;
- root cause/design basis;
- tests;
- outcome;
- unresolved risk.

### Changed files
Every changed file with:
- why;
- behavior affected;
- risk;
- tests covering it.

### Test evidence
For every relevant command:
- exact command;
- purpose;
- before/failing evidence when appropriate;
- after result;
- exit code;
- pass/fail counts where available.

### Test integrity audit
Explicitly state whether any test was:
- deleted;
- skipped;
- xfailed;
- weakened;
- assertion-relaxed;
- rewritten merely to fit implementation;
- bypassed with test-only production hardcodes.

### Exchange-boundary audit
Explicit findings for applicable items:
- category/symbol;
- instrument precision/minimums;
- quantity conversion;
- rounding;
- position mode/index;
- open/close/reduce-only;
- TP/SL;
- order IDs/correlation;
- acknowledgement/order/execution separation;
- partial/multiple fills;
- retries/rate limits;
- idempotency/deduplication;
- REST/WebSocket reconciliation;
- reconnect/stale-state recovery;
- time;
- fees/funding;
- balance/equity semantics;
- testnet/live separation.

Use `not_applicable` with reason instead of pretending a check happened.

### Risk integrity
State whether intended risk, exposure, sizing, leverage assumptions, stop/TP semantics and partial-close behavior changed.

### Backtest integrity
When relevant record baseline, holdout/out-of-sample protection, fee/slippage/funding assumptions, trade-count/exposure changes and any parameter tuning.

### Live-action audit
Must state every authenticated exchange mutation performed.
For Offline mode this MUST be an empty array.
Mainnet mutation is forbidden.

### Diff audit
Review the complete final diff and identify:
- unintended files;
- debug leftovers;
- duplicated implementations;
- stale legacy paths accidentally reactivated;
- secret leakage;
- provider-specific logic leaking into strategy core.

### Reviews
Record every independent reviewer, model family, findings and closure.

### Uncertainties
Anything materially unproved must be explicit.

## Verdicts

- `COMPLETE_VERIFIED`
- `COMPLETE_WITH_UNVERIFIED_EXCHANGE_ITEM`
- `ESCALATE_TO_CLAUDE`
- `BLOCKED`

Do not use `COMPLETE_VERIFIED` when material exchange behavior remains unverified.
