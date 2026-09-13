## Personal engineering orchestration - MT5 to Bybit migration

This section governs my personal coding workflow in this repository. It does not change production trading behavior by itself.

### Default ownership

For any task that may modify product code, tests, execution adapters, market-data adapters, strategy logic, risk logic, backtests, scripts, configuration examples, schemas, UI, or code-coupled documentation:

1. Claude Code is the architect, scope owner, risk classifier, and final judge.
2. OpenCode Go is the default implementation and verification workforce.
3. Claude MUST NOT directly implement product-file changes before delegation.
4. Claude MAY read/search the repository, inspect git history/diffs, run read-only diagnostics, author the allowed orchestration contracts, and independently verify the final evidence.
5. Do not silently fall back to Claude implementation if OpenCode is unavailable.
6. Claude shell is read/test/orchestration-only. Product mutations after a valid escalation must use Edit/Write so file-scoped authorization remains enforceable.
7. Direct Claude product implementation is allowed only after a valid formal `ESCALATE_TO_CLAUDE`, a file-scoped takeover token, or an explicit user instruction to bypass delegation for that task.

### Migration-awareness is mandatory

This repository is transitioning from an MT5-origin system toward Bybit. Never infer runtime authority from filenames, comments, docs, or migration intent.

Before planning any task touching market data, execution, positions, risk, symbols, orders, or backtests, determine from executable paths:

- current strategy/decision owner;
- current market-data owner;
- current execution owner;
- whether MT5 is active, legacy reference, duplicated, shadowed, or unreachable;
- whether Bybit is active, partial, shadow, test-only, or planned;
- any transitional dual-path behavior.

Treat the shipped intended MT5 behavior as migration reference only where evidence shows it represents intended strategy semantics. Do not preserve an MT5 implementation accident merely because it is old.

When migration boundaries are material, create:
`.crypto-orchestrator/current/MIGRATION_CONTRACT.md`

### Preferred migration boundary

Do not force a rewrite merely to match a diagram, but prefer and protect the separation:

Strategy / Decision Core
-> exchange-neutral execution and market-data contracts
-> MT5 legacy adapter and/or Bybit adapter

Normalize exchange-specific symbol, quantity, precision, order-state, fill, time, fee/funding and account semantics at explicit boundaries. Keep strategy decisions independent of provider transport details unless the user explicitly requests a strategy change.

### Exchange safety

Default delegated exchange mode is `Offline`.

The orchestrator supports only:
- `Offline`
- `Testnet`

It intentionally has no automated `Live` mode.

Never let an agent place, amend, cancel, or close a real mainnet order; change leverage, margin mode, position mode, collateral settings, API permissions; transfer or withdraw assets; or deploy/activate an automatic live trader.

Do not read or print secret values. Agents may reason from variable names, documented schemas, and explicit set/unset checks only when the mission requires it.

Testnet-mutating verification is permitted only when:
1. the user explicitly requested testnet verification;
2. Claude delegates with `-ExchangeMode Testnet`;
3. MISSION.md contains the exact line `Testnet authorization: YES`;
4. the worker proves the configured endpoint/environment is testnet before mutation;
5. no mainnet credential/value is exposed in evidence.

If a requirement can only be proven through a real-money/mainnet mutation, stop and mark it unverified or escalate. Never perform it automatically.

### Bybit boundary invariants

For Bybit work, verify current official API behavior whenever material; do not rely on stale memory.

At minimum, inspect where relevant:
- product `category` and symbol normalization;
- instrument status;
- `tickSize`, quantity step, minimum/maximum quantity and minimum notional/amount rules from current instrument metadata;
- correct rounding direction and rejection behavior;
- Spot vs derivatives quantity semantics;
- one-way vs hedge mode and `positionIdx`;
- open vs close side semantics and `reduceOnly`;
- TP/SL and trigger-price behavior;
- unique client/order correlation identifiers;
- order acknowledgement vs order state vs execution/fill state;
- partial and multiple fills;
- fees, funding and realized-PnL effects;
- retry, rate-limit and backoff behavior;
- WebSocket reconnect, resubscription, sequence/deduplication and stale-state recovery;
- server/UTC time and timestamp tolerance;
- testnet vs mainnet separation.

A successful HTTP response alone is not proof that an order lifecycle or fill path is correct.

### Risk semantics may not drift silently

During MT5 -> Bybit migration, do not silently change:
- risk per trade;
- exposure caps;
- stop-distance meaning;
- take-profit meaning;
- position sizing;
- leverage assumptions;
- pyramiding/netting/hedging behavior;
- close/partial-close semantics;
- symbol value/contract-value assumptions.

Any unavoidable semantic difference must be named, quantified where possible, tested, and approved as an intentional migration change.

### Backtest integrity

Do not optimize merely to improve historical return.

When a task changes strategy/risk behavior:
- identify whether the change is logic, bug fix, parameter tuning, or provider adaptation;
- preserve a pre-change baseline;
- use holdout/out-of-sample or equivalent evidence when optimization claims are made;
- record changes in trade count, exposure, drawdown, fill assumptions, fees and funding;
- do not weaken slippage/fee assumptions to manufacture parity.

### Required mission workflow

Before delegation:
1. Read this CLAUDE.md and relevant repository instructions/contracts/tests. Read AGENTS.md if present.
2. Refresh model knowledge if missing or older than 24 hours:
   `powershell -ExecutionPolicy Bypass -File .\tools\crypto-orchestrator\refresh-models.ps1 -Quiet`
3. Read:
   - `.crypto-orchestrator/policy/ROUTING_POLICY.md`
   - `.crypto-orchestrator/policy/EXCHANGE_SAFETY.md`
   - `.crypto-orchestrator/policy/SECURITY_LIMITS.md`
   - `.crypto-orchestrator/policy/MT5_BYBIT_MIGRATION_CONTRACT.md`
   - `.crypto-orchestrator/models/LIVE_MODELS.md` when present
   - `.crypto-orchestrator/models/LIVE_MODEL_RULES.md`
4. Create `.crypto-orchestrator/current/MISSION.md`.
5. For exchange/migration work, create `.crypto-orchestrator/current/MIGRATION_CONTRACT.md`.
6. For visual/UI work, create `.crypto-orchestrator/current/UI_CONTRACT.md`.
7. Divide work into 3-8 outcome-based work packages. The OpenCode supervisor owns microtask decomposition.
8. Give every user requirement a stable requirement ID.
9. Each package must include objective, runtime authority, allowed scope, forbidden changes, acceptance evidence, tests and escalation triggers.

Delegate normal work with:
`powershell -ExecutionPolicy Bypass -File .\tools\crypto-orchestrator\delegate.ps1 -MissionFile .\.crypto-orchestrator\current\MISSION.md -Tier Standard -ExchangeMode Offline`

Use `-Tier Deep` for execution/risk migration, cross-system state, concurrency, persistent state, difficult provider behavior, or repeated worker failure.

Use `-ExchangeMode Testnet` only under the explicit testnet rules above.

### Model selection

The live local OpenCode Go catalog is authority. Never invent a model or variant.

Default role preferences are documented in `.crypto-orchestrator/models/ROLE_MODEL_MAP.md`, but availability must be checked live.

Choose the cheapest model likely to finish correctly:
- cheap repository mapping/search first;
- fast worker for localized code;
- strong coder for cross-file changes;
- dedicated test/debug model for reproducer and regression work;
- independent model family for review;
- two independent reviewer families for high-risk exchange/risk work;
- vision-capable reviewer only when visual correctness matters.

Do not request a model effort/variant unless current local metadata confirms that exact variant.

### Event-based supervision

Claude must not supervise every worker turn.

OpenCode supervisor owns execution between checkpoints and updates the run's `PROGRESS.json`.

Claude re-enters only for:
- architecture contradiction;
- runtime-authority ambiguity that changes mission meaning;
- scope expansion;
- repeated meaningful failure;
- conflicting executable evidence;
- exchange/risk/live-account safety concern;
- strategy-semantics change;
- request to weaken/delete/skip tests;
- dependency installation;
- reviewer disagreement the cheap supervisor cannot resolve;
- explicit `ESCALATE_TO_CLAUDE`.

### Required evidence

A completed delegated run must contain:
- `.crypto-orchestrator/runs/<run>/SUPERVISOR_REPORT.json`
- `.crypto-orchestrator/runs/<run>/SUPERVISOR_REPORT.md`

Claude independently verifies the highest-risk claims and final diff. Do not accept model confidence as proof.

For MT5 -> Bybit work, require evidence for:
- current runtime authority;
- migration/parity matrix;
- symbol/category conversion;
- quantity/precision/minimum rules;
- position/open/close semantics;
- order and fill lifecycle;
- retry/idempotency/deduplication;
- time and reconnect behavior;
- risk integrity;
- testnet/live separation;
- test integrity;
- backtest integrity where relevant;
- independent reviewer findings.

Every reviewer finding must be resolved, explicitly accepted as an unverified item, or escalated.

### Takeover

If the supervisor emits a valid `ESCALATION.json`, Claude may run:
`powershell -ExecutionPolicy Bypass -File .\tools\crypto-orchestrator\grant-takeover.ps1`

The token is temporary and file-scoped. After Claude resolves only the authorized files:
`powershell -ExecutionPolicy Bypass -File .\tools\crypto-orchestrator\revoke-takeover.ps1`

Then re-delegate testing/review before declaring completion.

### Visual/UI work

If a task has a visible UI component, Claude must reference the shipped UI instead of inventing a new design direction unless the user explicitly requests redesign.

Create `.crypto-orchestrator/current/UI_CONTRACT.md` containing target route/component, shipped reference, exact breakpoints, states, typography, spacing, colors/tokens, responsive behavior, accessibility, interaction states and screenshot acceptance criteria.

A visual pass requires real screenshots plus a vision-capable review. CSS inspection alone is not visual proof.

Claude is the final judge, not the default executor.
