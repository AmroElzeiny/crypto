# Mission

Run ID: assigned by delegate.ps1
Exchange mode: Testnet
Risk tier: Deep

Read `.crypto-orchestrator/current/MIGRATION_CONTRACT.md` (copied into this run as
`MIGRATION_CONTRACT.md`) before touching any file. Section 0 explains why this is
Mission A of Part 2, and section 1b records the fork topology that is the root cause of
finding S10. Do not re-derive those facts from scratch; verify them.

## User outcome

The operator reviewed the eleven "accepted, not fixed" findings from the Part 1 report
(`.crypto-orchestrator/runs/20260911T-direct-part1/SUPERVISOR_REPORT.md` §5) and ruled
that they must be **fixed**, not documented: "these notes won't help me achieve
consistency and stability". The architect has chosen the fix for each below. Deliver
those fixes so that Part 2 (Mission B) is built on a tree where:

- managed Spot inventory is never left without a working exit, native or strategy-owned;
- a take-profit or stop is never blind because one data channel is down;
- a foreign actor on the account cannot freeze all trading for a week;
- the exchange cannot silently downgrade a protective order without detection;
- a restart does not cost minutes of cold bootstrap per symbol;
- this repository's tests assert against this repository's code;
- the full Python suite is literally green.

Do NOT port PO3, FVG, setup, indicator or AI logic. Do NOT change the AI request schema,
candidate identity, candidate hash, execution fingerprint, contract-manifest material or
any contract version constant (MIGRATION_CONTRACT.md §0). Do NOT change the sizing formula
in `account.size_buy` beyond the added rejection in S9.

## Baseline measured by the architect on 2026-09-12

- `python\.venv\Scripts\python.exe -m pytest -q -p no:randomly` from `python\`:
  **1 failed, 1053 passed, 11 skipped, 584 subtests passed in 57.89s.**
  The one failure is `tests/test_openrouter_provider_contract.py::PythonMqlProviderModeAgreementTests::test_mql_accepts_every_python_trading_provider_mode`
  — requirement S10.
- The authoritative test interpreter is `python\.venv\Scripts\python.exe` (CPython
  3.11.0, the gate's own runtime). The bare `python` on PATH is a different interpreter
  (3.12, `autonomous_ai_browser_bridge\.venv`); do not use it for acceptance.
- No MT5 terminal and no Python gate is running. Keep it that way: do not launch the
  FxPro terminal, do not start `ai_gate.py`.
- Free RAM ~3.3 GB of 15.4 GB. Six earlier delegated runs died mid-mission without a
  report. Keep PROGRESS.json current at every work-package boundary and after every
  worker handoff, run one pytest process at a time, and never read a large log or the
  1 MB `TradeEngine.mqh` whole — grep it.

## Requirements

Each requirement is one Part 1 finding, with the architect's chosen fix.

- **S1 — No working exit when native protection fails.** Add a **software stop guard**:
  while a trade holds managed inventory above one `qty_step` and its native protection is
  not in a verified state (install failing, deadline exceeded, read-back unproven, or the
  stop deliberately cancelled inside a take-profit exit), the maintainer compares a fresh
  bid against the plan's own `stop_loss`; at or below it, it runs the strategy exit
  sequence for exactly the managed quantity, reason `software_stop_triggered`. Add a
  **bounded unprotected dwell**: `BYBIT_UNPROTECTED_MAX_SEC` (default `300`; `0` disables,
  and disabling is logged loudly at startup) — a trade continuously unprotected longer than
  that is exited the same way, reason `unprotected_dwell_exceeded`. Keep re-attempting
  native installation with backoff until then. Both exits: deterministic `orderLinkId`,
  idempotent under retry/restart, never exceed `validate_sell`, persisted, logged, and new
  entries stay blocked while any trade is unprotected (existing behaviour).
- **S2 — Unprotected window during the take-profit exit.** Keep the cancel-then-sell
  sequence (WP2 of Part 1 proved no second inventory-reserving order can coexist), but:
  the software stop guard of S1 covers the window; the sell is submitted as soon as the
  exchange reports the stop terminal (driven by the private order event, not only by the
  next maintenance tick — respect the existing threading model); the measured
  `unprotected_window_ms` is persisted per exit and logged.
- **S3 — Take-profit blind without the public stream.** Add a **management-only REST
  quote fallback** (`/v5/market/orderbook`, public, `limit=1`, per-symbol minimum interval,
  its own freshness clock and a `quote_source` field). It may feed `_check_strategy_take_profit`
  and the S1 guard only. It must never make `allow_new_entries`, `EntryReady` or any entry
  readiness true.
- **S4 — Attached TP/SL on limit entries never proven live.** Prove L1-L4 and A1
  (MIGRATION_CONTRACT.md §4) on demo in WP2. If the limit path's current attached shape is
  refused or silently downgraded, the limit path must stop relying on it and use the
  verified post-fill protection instead. Never assume.
- **S5 — Foreign activity froze reconciliation for up to 7 days.** Classify rows that
  carry no own-prefix `orderLinkId`/`parentOrderLinkId` and match no identity-bound trade as
  `foreign_activity`: recorded, counted, logged with ids, never replayed into state, and
  **non-blocking** — unless they encroach on managed inventory (wallet base below managed,
  already blocking; or foreign open orders locking base so that free base is below managed
  minus own reservations), in which case block and name it `foreign_inventory_encroachment`.
  Own-prefix rows with no identity stay orphans and keep blocking. The history window for
  own identities starts at the earliest non-terminal trade's creation minus a margin, capped
  at 7 days. Confirm the own prefix from code (`p3...`) rather than assuming it.
- **S6 — P2O silent downgrade.** (a) A payload allowlist: the protective-order builder may
  emit only shapes proven accepted-and-correct (P3M, and L1/L2 if WP2 proves them); an
  `OcoOrder`, `BidirectionalTpslOrder`, or `Sell Limit`+`stopLoss` payload is impossible to
  build. (b) A read-back shape assertion: every protective row read back must carry the
  expected `stopOrderType`, `orderType`, `triggerPrice` and quantity; any mismatch cancels
  that row, marks the trade unprotected with `protection_shape_mismatch`, and lets S1 take
  over.
- **S7 — Cold-start cost.** Keep the 180,000-bar M1 requirement. Add: a persistent,
  validated per-symbol kline cache so a restart fetches only the delta; bootstrap that
  performs its own delta catch-up before declaring readiness (so a long bootstrap can no
  longer outlive its freshness window and trip `live_kline_gap`); bounded concurrency across
  symbols behind one rate limiter for public market endpoints; and a separate
  `BYBIT_KLINE_REST_TIMEOUT_SEC` so history pagination no longer needs the order-path
  `BYBIT_REST_TIMEOUT_SEC` raised. A corrupt or discontinuous cache is discarded and
  re-fetched, never trusted.
- **S8 — Nearly every Bybit entry is MARKET, therefore SL-only.** If and only if WP2 proves
  L1 or L2, execute MT5 market intent as a **price-capped marketable limit carrying attached
  TP/SL**, with the limit price derived from the `max_entry_price` MT5 already forwards
  (never above it), so market intent keeps immediate execution with bounded slippage and
  gains full native protection. Degraded SL-only stays as the fallback, selected only when
  the proven shape is unavailable, and stays loudly logged. If WP2 proves neither, record
  S8 as BLOCKED with the evidence and leave behaviour unchanged.
- **S9 — Sub-minimum protection gap fails closed and blocks everything.** (a) Sizing rejects
  before exposure, reason `protectable_quantity_below_exchange_minimum`, when the fee-adjusted
  acquired quantity (buy fees are charged in base — MIGRATION_CONTRACT.md §4) floored to
  `qty_step` would be below `min_qty`, or its stop notional below `min_notional`. (b) A stop
  that must grow after a partial fill is **amended** to the new total if WP2 proves A1,
  otherwise cancelled and replaced by one whole-quantity stop under the S1 guard — never left
  as an un-placeable tranche. (c) A residual that is below `min_qty` and below `min_notional`
  is classified `UNPROTECTABLE_RESIDUAL`: kept in managed inventory, logged, bounded, and
  non-blocking for new entries (the same reasoning as Part 1's `DUST_BELOW_QTY_STEP`).
- **S10 — The red provider-mode test.** Root cause is MIGRATION_CONTRACT.md §1b. Fix it
  structurally: (a) every test in this repository resolves MQL source from this repository
  (`MT5_PO3_Codex Include`, `MT5_PO3_Codex Experts`) through one shared resolver that keeps
  the `PO3_MQL_INCLUDE_ROOT` override; remove every hardcoded terminal include/expert path
  from tests; (b) add a guard test that fails if any test in this repository reads a
  `...\Terminal\<id>\MQL5\Include\MT5_PO3_Codex` or `...\Experts\MT5_PO3_Codex` path;
  (c) sweep runtime Python (e.g. `ai_gate.py:1069`, `tools/`) for reads of the MT5 fork's
  terminal tree and report each; fix the ones on a Bybit-mode runtime path; (d) give this
  fork its own MQL namespace so it can never overwrite the live MT5 fork: EA `#include`
  paths and any deployment tooling target `Include\PO3_Codex_Crypto` / `Experts\PO3_Codex_Crypto`;
  (e) bus isolation: determine whether this fork's gate and Bybit service would share
  `PO3_AI_BUS` with the MT5 fork's live gate. If isolating it (a distinct default bus
  folder, consistent across `Config.mqh` input default, `ai_gate.py`, `BybitConfig`,
  `bybit_spot_env.example`) would change `RuntimeInputHash`/`DecisionInputHash` or any
  contract-manifest material, do NOT change it — record it as a Mission B item with the
  evidence. Do NOT add `OPENCODE_API` to `ai_provider.py`, do NOT touch the MT5 fork, do NOT
  write under the FxPro terminal directory, do NOT weaken the provider-mode test.
- **S11 — Undeclared dependency.** Add `python/requirements.txt` declaring every
  third-party runtime import of `python/` (pin to the versions installed in
  `python\.venv`; include `-r bybit_spot/requirements.txt`) and a separate
  `python/requirements-dev.txt` for test-only packages. Add a startup dependency preflight
  to the Bybit service that fails with an actionable message naming the requirements file,
  and a test that fails if a third-party module imported under `python/bybit_spot/` is not
  declared.
- **S0 — Whole-tree acceptance.** Full suite with the authoritative interpreter is
  literally green (0 failed); no test deleted, skipped, xfailed or weakened; MQL compiles
  with the FxPro MetaEditor in an isolated scratch tree with 0 errors and 0 warnings; MT5
  venue behaviour unchanged in decision terms.

## Work packages

### WP1 — Test hermeticity and fork isolation (S10, S11)
Objective: this repository's tests read this repository; the two forks cannot collide.
Runtime authority: none changed; test and tooling layer only, plus EA include paths.
Allowed scope: `python/tests/**`, `python/tools/mql_source_manifest.py`, `python/ai_gate.py`
(path resolution only, and only if on a Bybit-mode path), `MT5_PO3_Codex Experts/*.mq5`
include lines, `python/requirements.txt`, `python/requirements-dev.txt`,
`python/bybit_spot/service.py` (dependency preflight only), `python/bybit_spot_env.example`.
Forbidden: `python/ai_provider.py` provider-mode sets; anything under `%APPDATA%\MetaQuotes`;
the sibling `...\PO3_Codex\MT5` repository; contract version constants.
Acceptance: provider-mode test green by resolution, not by edit of either side's mode set;
guard test present and proven to fail when a terminal path is reintroduced; every
repointed test still passes against this repo's sources (if one now fails because it
encoded the MT5 fork's behaviour, report which side is right with evidence — do not bend
this repo's code to the MT5 fork); EA compiles under the new namespace.
Escalation: a repointed test reveals a genuine defect in this repo's MQL.

### WP2 — Live demo protection probe for the entry shapes (S4, gate for S8/S9)
Objective: settle L1, L2, L3, L4, A1 from live demo responses.
Runtime authority: `python/bybit_spot/rest.py` is the only client.
Allowed scope: extend `python/bybit_spot/probe_wp2.py` or add a sibling probe; evidence
under this run's directory.
Acceptance: hard assertion that the resolved REST base URL is `https://api-demo.bybit.com`
(or `https://api-testnet.bybit.com`) immediately before every mutation; BTCUSDT or
another liquid USDT pair; notional per order ≤ 20 USDT; for every attempt the exact request
(no credentials), full response, `retCode`/`retMsg`, and `/v5/order/realtime` rows before and
after fill including `orderFilter`, `stopOrderType`, `triggerPrice`, `qty`, `orderStatus`;
a bounded wait (≤ 10 min) for L4, otherwise L4 recorded unverified; clean teardown proven by
empty open orders and zero probe inventory. Written verdict per item.
Escalation: any response implying margin, borrow or leverage; an unreachable demo.

### WP3 — Entry shape and protection sizing (S8, S9, S4 consequence)
Objective: apply the WP2 verdicts.
Allowed scope: `python/bybit_spot/{execution,account,state,models,config}.py`,
`MT5_PO3_Codex Include/BybitBridge.mqh`, `MT5_PO3_Codex Include/TradeEngine.mqh`
(`_PlaceBybitSpot` region only), `python/bybit_spot_env.example`, tests.
Forbidden: changing the sizing formula; sending quantity from MQL; any limit price above
`max_entry_price`; any change to MT5-venue branches.
Acceptance: offline tests for the marketable-limit path (if adopted), fallback selection,
protectable-quantity rejection, amend-or-replace top-up, `UNPROTECTABLE_RESIDUAL`; if the
Bybit execution request contract changes, bump its own schema/version constant on both
sides and pin it with a test.

### WP4 — Always an exit (S1, S2, S3)
Objective: software stop guard, bounded dwell, event-driven exit, REST quote fallback.
Allowed scope: `python/bybit_spot/{execution,market_data,service,state,config,rest}.py`,
`python/bybit_spot_env.example`, tests.
Forbidden: any fallback quote reaching entry readiness; any exit larger than managed
inventory; removing an existing fail-closed branch.
Acceptance: offline tests — guard fires at/below stop with each quote source; does not fire
with a stale quote; dwell exit fires once and is idempotent across restart; window measured;
REST fallback never flips `allow_new_entries`; exit amounts bounded by `validate_sell`.

### WP5 — Reconciliation scoping and shape integrity (S5, S6)
Allowed scope: `python/bybit_spot/{execution,state,account}.py`, tests.
Acceptance: offline tests — foreign order/execution on a managed symbol is recorded and
non-blocking; foreign reservation encroaching on managed inventory blocks with the named
reason; own-prefix orphan still blocks; history window derived from open trades; builder
cannot emit forbidden shapes (test enumerates them); read-back mismatch cancels and hands
over to S1.

### WP6 — Cold start (S7)
Allowed scope: `python/bybit_spot/{market_data,service,config,rest}.py`,
`python/bybit_spot_env.example`, tests.
Acceptance: offline tests — cache round-trip, delta-only fetch on restart, corrupt and
discontinuous cache discarded, bootstrap catch-up leaves no `live_kline_gap`, limiter bounds
request rate under concurrency, bootstrap timeout separate from order-path timeout.

### WP7 — Demo re-proof and whole-tree gates (S0)
Objective: prove the changed paths live and the tree green.
Acceptance, on demo, one recorded run with the same endpoint assertions as WP2: an entry
through the S8 shape (or the degraded path if S8 is BLOCKED) with authoritative fill and
read-back protection; a stop quantity top-up if S9(b) is reachable; a restart that loads the
kline cache and fetches only the delta; a clean teardown. Offline: full suite with the
authoritative interpreter — 0 failed; MQL compile with
`C:\Program Files\FxPro - MetaTrader 5\metaeditor64.exe` in an isolated scratch tree
(**never** in the FxPro terminal directory) — 0 errors, 0 warnings.

### WP8 — Independent reviews and report
Two independent reviewers from different model families; the exchange reviewer must attack
wrong-size, wrong-side, duplicate-order, oversell, stale-state and accidental-live
assumptions, and specifically whether any new exit path can sell foreign or unrelated
inventory. Every finding resolved, accepted as unverified, or escalated. Produce
`SUPERVISOR_REPORT.json` and `SUPERVISOR_REPORT.md` per the report contract, with
requirement accounting S0-S11 and the migration matrix.

## Exchange safety
- Mainnet mutation: forbidden
- Secret values: forbidden

Testnet authorization: YES

The authorized environment is **Bybit Demo Trading**, exactly as in Part 1: the
orchestrator's `Testnet` mode here means "an authorized non-real-money Bybit environment".
Authenticated mutation is limited to WP2 and WP7, only after proving the resolved REST base
URL is `https://api-demo.bybit.com` or `https://api-testnet.bybit.com`. `https://api.bybit.com`
is forbidden for any authenticated call; unauthenticated public market data from mainnet
(`/v5/market/*`, `wss://stream.bybit.com/v5/public/spot`) is allowed because Demo publishes
no public stream. Credentials live in `python/.env`, which no agent may open, print or
summarize. Every demo mutation must be torn down.

## Final proof required
- requirement accounting S0-S11 with evidence per PASS;
- WP2 raw evidence and verdicts;
- WP7 demo transcript;
- full-suite output (0 failed) and compile log;
- complete diff audit, including a statement that no file under `%APPDATA%\MetaQuotes` and
  nothing in `...\PO3_Codex\MT5` was written;
- two independent reviews;
- explicit list of items moved to Mission B.
