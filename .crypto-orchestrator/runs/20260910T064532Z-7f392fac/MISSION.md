# Mission

Run ID: assigned by delegate.ps1
Exchange mode: Testnet
Risk tier: Deep

Read `.crypto-orchestrator/current/MIGRATION_CONTRACT.md` before touching any
file. It records the runtime-authority map, the behaviour classification and the
one unresolved exchange question this mission must settle from the live API.

## User outcome

Bybit Spot Part 1 must complete this path end to end, with a **MARKET** entry as
well as a limit entry:

`Bybit universe -> Bybit market data -> MT5 custom symbol -> existing strategy
candidate -> approved plan -> Bybit Spot order -> authoritative fill -> verified
exchange-side protection -> persisted managed exposure`

Today the market half is dead. `BybitBridge.mqh:528` hardcodes
`order_type = "LIMIT"`, so a market-intent plan loses its intent at the bridge;
`execution.py:233` then refuses `MARKET` with
`market_entry_native_oco_unavailable_fail_closed_before_exposure`. The stated
reason is that post-fill native Spot protection was believed undocumented. The
user has directed that this be settled against the real Bybit API and fixed.

Do NOT port PO3, FVG, setup, indicator or AI logic out of MT5. MT5 remains the
strategy and research engine.

## Runtime authority to establish first

Re-derive and confirm (or correct) the table in section 1 of
MIGRATION_CONTRACT.md from executable paths before editing. Report any row you
find to be wrong. In particular confirm from code, not from names:

- that `_PlaceBybitSpot` is the only Bybit placement path and that no `CTrade`
  call is reachable when `InpExecutionVenue == PO3_EXECUTION_BYBIT`;
- which MT5 call sites decide market-vs-limit entry intent for a plan, so that
  intent can be forwarded rather than invented;
- that `account.size_buy(market=True)` is currently unreachable and why.

## Requirements

- **R1** The five currently failing Bybit tests are green, each by an explicit
  decision about which side held the correct contract. The user has ruled that
  explicit `isLeverage: 0` on spot payloads is the correct contract, so that
  assertion is the side that is wrong. Decide the other four on evidence and say
  why in the report.
- **R2** The Bybit Spot protection contract is established from **live responses
  in the authorized non-mainnet environment (demo)**, not from documentation. Record which of P1 / P2 / P3
  (MIGRATION_CONTRACT.md section 5) the create endpoint actually accepts for
  already-held inventory, with raw request/response evidence, secrets redacted.
- **R3** A spot MARKET BUY is submitted, its authoritative fill quantity and
  average price are taken from private execution events (never from REST
  acceptance), native exchange-side protection is then installed for the actual
  acquired quantity, and its existence is verified by reading it back from Bybit.
- **R4** The protection invariant holds at all times:
  `protected_quantity >= managed_open_quantity` within one `qty_step`. Partial
  fills increase protection rather than duplicating it. Combined exits can never
  sell more base asset than strategy-owned inventory. When one protective side
  executes, the sibling is cancelled or deactivated.
- **R5** If R2 proves no combined TP+SL order is creatable, the market path uses
  the user-approved degraded mode: install a **native exchange-side stop-loss
  covering the full filled quantity**, mark take-profit as strategy-managed,
  record the degraded protection mode explicitly in state and in the response,
  and never leave inventory unprotected. Fail closed before creating further
  exposure if even the stop-loss cannot be installed.
- **R6** MT5 forwards genuine market-entry intent: `order_type=MARKET` reaches
  the execution request when the strategy intended a market entry, and the
  limit-only adverse-drift guard is not applied to it. Limit behaviour is
  unchanged.
- **R7** Restart and reconciliation handle market-entry trades and every
  protection mode: rebuild identity-bound inventory, restore
  entry/fill/protection bindings, detect orphaned, duplicated or missing
  protective orders, and block new entries while state is ambiguous.
- **R8** MT5-mode behaviour is byte-for-byte unchanged in decision terms, and
  Bybit mode provably uses no leverage, margin, derivative position mode,
  midnight flatten, or MT5 broker submission.
- **R9** `python/bybit_spot_env.example` documents every Bybit variable this
  mission adds or changes, including the protection-mode configuration. Do not
  read, write or open `python/.env`.
- **R10** The environment model becomes an explicit three-way selection per
  MIGRATION_CONTRACT.md section 4b — `mainnet`, `testnet`, `demo`. Today
  `BYBIT_TESTNET=false` silently resolves to **live mainnet**; that foot-gun must
  be closed. `mainnet` must be unselectable by omission, by a falsey value or by
  a typo, and authenticated mutation against it stays forbidden regardless of how
  it is selected. Demo mode must resolve REST and private WebSocket to the demo
  hosts while resolving the **public** WebSocket to the mainnet host, because
  Bybit Demo Trading publishes no public stream. That asymmetry must be explicit
  and logged in a startup banner, never incidental. The existing `BYBIT_TESTNET`
  variable must keep working for anyone already using it.

  Use exactly these names so the operator's file and the code agree:
  - `BYBIT_ENV` = `demo` | `testnet` | `mainnet`. This is the authority when set.
  - `BYBIT_TESTNET` stays supported as the legacy input, used only when
    `BYBIT_ENV` is absent: `true` -> `testnet`, `false` -> **not mainnet**, but
    an explicit error telling the operator to set `BYBIT_ENV`. Silently
    resolving a bare `false` to mainnet is the exact defect being removed.
  - `BYBIT_ALLOW_MAINNET` must be required, and separately `true`, before
    `mainnet` can ever resolve. Nothing in this repository may set it, and
    authenticated mutation stays forbidden even when it is set.

  The operator's file now contains `BYBIT_ENV=demo` alongside the legacy
  `BYBIT_TESTNET=false`. `BYBIT_ENV` wins; the legacy value must not fight it.
  A file with `BYBIT_TESTNET=false` and **no** `BYBIT_ENV` must produce a clear,
  actionable startup error rather than a mainnet connection.

- **R11 — real mainnet Spot trading is a first-class supported mode.** The
  operator has asked for it explicitly. `BYBIT_ENV=mainnet` must be a complete,
  working production path, not a stub, not a permanently rejected branch, and not
  a crippled variant:
  - resolves REST `https://api.bybit.com`, private
    `wss://stream.bybit.com/v5/private`, public
    `wss://stream.bybit.com/v5/public/spot`;
  - requires `BYBIT_ALLOW_MAINNET=true` as a separate, deliberate opt-in, so a
    copied or inherited `.env` can never put real funds at risk by accident.
    Once the operator sets it, mainnet must work fully — the guard exists to
    prevent an accident, never to obstruct intended real trading;
  - the startup banner must state unmistakably that real funds are at risk, and
    print the resolved environment and all three URLs;
  - every fail-closed invariant applies at least as strictly as in demo: no entry
    while reconciliation is incomplete or state is ambiguous; no market BUY
    unless the protection shape proved in WP2 can actually be installed; no
    unprotected managed inventory; long-only, no borrow, `isLeverage` always 0.
  - the R5 degraded SL-only protection mode applies in every environment and must
    be loudly logged whenever it engages, so a real-money operator always knows
    the take-profit is strategy-managed rather than exchange-side.

  **Agent prohibition, which is separate from the product capability:** no agent
  in this or any delegated run may make an authenticated mainnet call. Prove this
  mode with deterministic offline tests over a mocked transport — URL resolution,
  the `BYBIT_ALLOW_MAINNET` guard in both states, banner content, and every
  refusal path. Live mainnet validation is the operator's own manual action and
  is out of scope for every work package here. Do not weaken the WP2/WP7
  endpoint assertions to accommodate this requirement; they stay demo-only.

## Prior run state — READ THIS BEFORE PLANNING

Run `20260910T054511Z-9aff94fe` was killed by the operating system for low
memory partway through WP3. Its work is still in the tree. Verify each claim
below yourself before relying on it; do not take this section as evidence.

- **WP1 is complete and applied.** The five target test files were repaired and
  the full suite reported 1023 passed. Do not redo WP1. Re-run the five files to
  confirm, and if they are green, record WP1 as verified-from-tree and move on.
- **WP3-R10 is partially applied.** `python/bybit_spot/config.py` already
  carries `BybitEnvironment` (demo/testnet/mainnet with the correct REST,
  private-WS and public-WS table), `_resolve_environment` (mainnet unreachable
  by omission, by a falsey `BYBIT_TESTNET`, or by a typo; `BYBIT_ALLOW_MAINNET`
  as the second opt-in) and `startup_banner`.
- **The tree is red because that change is half-migrated.** `BybitConfig.testnet`
  is now a derived property, so constructing `BybitConfig(testnet=...)` raises
  `TypeError`. `tests/test_bybit_spot_end_to_end.py:79` still does exactly that,
  and three end-to-end tests fail on it:
  `test_manifest_plan_fill_protection_persistence_and_restart_recovery`,
  `test_failed_universe_refresh_keeps_management_rows_but_blocks_new_entries`,
  `test_service_reconnect_requires_rest_resync_before_fresh_ws_readiness`.
  Your first action is to finish that migration — move every remaining caller
  onto `environment=` — and re-establish a fully green baseline before any new
  work package. Fix the callers; do not reintroduce a writable `testnet` field.
- Then sweep the whole tree for any other construction site or assertion still
  written against the two-environment model, in `python/bybit_spot/`, the tests,
  `bybit_spot_env.example`, and the MQL contract tests.

### Verified by the architect at 2026-09-10 06:5x, before this run started

- The five Bybit files are green: `42 passed`. WP1 is closed. Record it as
  verified-from-tree and start at WP2.
- `python -m compileall bybit_spot tests` exits 0; no file was left half-written.
- `bybit_spot_env.example` already carries `BYBIT_ENV=demo`,
  `BYBIT_ALLOW_MAINNET=`, and `BYBIT_TESTNET` demoted to the legacy switch.
- **Full suite measured: `1 failed, 1023 passed, 11 skipped, 584 subtests`.**

### The one red test is OUT OF SCOPE — read this before touching it

```
FAILED tests/test_openrouter_provider_contract.py::
  PythonMqlProviderModeAgreementTests::test_mql_accepts_every_python_trading_provider_mode
AssertionError: Items in the first set but not the second:
  'OPENCODE_API' : Config.mqh and ai_provider.PROVIDER_MODES_TRADING disagree
```

Established facts — do not re-derive them, and do not accept the earlier run's
description of this as "deployed Config.mqh stale", which was wrong:

- These governance tests read the **deployed FxPro terminal includes**, not the
  repository. `MQL_STAGE` resolves to
  `…\Terminal\0148BD5691B65B0F2157627A4231F3DE\MQL5\Include\MT5_PO3_Codex`.
- The **deployed** `Config.mqh` (written 2026-09-09 23:41) declares a fourth
  mode `AI_PROVIDER_MODE_OPENCODE = "OPENCODE_API"` and accepts it in
  `AiProviderModeIsTradeable`. The **repository** `Config.mqh` and
  `python/ai_provider.py` declare only `REMOTE_API`,
  `LOCAL_OPENAI_COMPATIBLE`, `OPENROUTER_API`. The deployed file is therefore
  *ahead* of the repository, not behind it.
- It is pre-existing, it predates every run in this mission, and it concerns the
  **MT5 AI-provider path**, not the Bybit Spot path. Nothing in this mission
  causes it or depends on it.

Required handling:

- **Do not** add `OPENCODE_API` to `ai_provider.py`. Declaring a provider mode
  with no implementation behind it is exactly the placeholder this repository
  forbids, and it would make an unimplemented mode tradeable.
- **Do not** edit any file under the FxPro terminal directory. Deployed
  terminal files are the operator's live runtime and are outside this mission's
  allowed scope.
- **Do not** delete, skip, xfail or weaken the test.
- **Do** carry it in your report as a named pre-existing finding, with the two
  file paths and the direction of the drift, for the operator to decide. Your
  full-suite acceptance criterion is "no failure other than this one, and no new
  failure", not a literally green run.

Operational constraint: this machine is memory-constrained — roughly 3.2 GB free
of 15.4 GB, with commit at 29.6 GB of a 36.4 GB limit. Three previous runs were
terminated under memory pressure. **Measured fact: the full Python suite peaks at
only 200 MB, so the test suite is not the constraint — do not contort the test
strategy to save memory, and do run the full suite normally.** The pressure comes
from the rest of the machine and from your own worker processes. Keep your own
footprint modest: one pytest process at a time, do not read large logs into
memory, and prefer targeted greps over whole-file reads on the multi-hundred-KB
MQL and `ai_gate.py` sources. Keep `PROGRESS.json` current at every work-package
boundary so a termination costs at most one package.

## Work packages

### WP1 — Authority map and red-baseline repair
Objective: produce the confirmed runtime-authority map, then make
`tests/test_bybit_config_rest.py`, `test_bybit_mql_contract.py`,
`test_bybit_spot_account_execution.py`, `test_bybit_spot_end_to_end.py` and
`test_bybit_spot_universe_market.py` green with no behaviour weakened.
Runtime authority: read-only for this package except the five test files and any
implementation genuinely proved wrong.
Allowed scope: the five test files; implementation only where the test is right.
Forbidden changes: deleting or skipping a test; relaxing an assertion to make it
pass; touching MT5-mode code.
Acceptance criteria: 42/42 green; every one of the five failures has a written
verdict naming which side was wrong and why.
Required evidence/tests: full pytest output before and after; the diff.
Escalation triggers: a failure that indicates a real safety defect rather than a
stale assertion.

### WP2 — Establish the Spot protection contract from live testnet
Objective: settle MIGRATION_CONTRACT.md section 5 from real API responses.
Runtime authority: `python/bybit_spot/rest.py` is the only client used.
Allowed scope: a purpose-built probe script under `python/bybit_spot/` or
`tools/`, plus its recorded evidence artifacts.
Forbidden changes: any mainnet call; printing, echoing or storing any credential
value; opening `python/.env`.
Acceptance criteria:
0. Implement R10 first — this package cannot run until the environment model
   exists, because the operator's credentials are **Demo Trading** credentials
   and today's config resolves them to live mainnet.
1. Prove from runtime config that the resolved REST base URL is exactly
   `https://api-demo.bybit.com` (or `https://api-testnet.bybit.com` if the
   operator later switches), and refuse to proceed on anything else — most of all
   on `https://api.bybit.com`. This check must precede every mutation, and must
   be a hard assertion in the probe, not a log line.
2. On a liquid `USDT` spot symbol, acquire a minimum-notional quantity, then
   attempt P1, then P2, then P3 against the held inventory.
3. For each attempt record: the exact request body with credentials absent, the
   full response body, `retCode`, `retMsg`, and the resulting rows from
   `/v5/order/realtime` including `orderFilter`, `stopOrderType` and
   `ocoTriggerBy`.
4. Clean up: cancel every order the probe created and sell back the probe
   inventory, then prove open orders and managed inventory are clean.
Required evidence/tests: the raw evidence file committed under the run
directory; a written verdict naming the accepted shape.
Escalation triggers: none of P1/P2/P3 accepted; the environment unreachable; any
response that suggests margin, borrow or leverage was engaged; **any Bybit
Demo Trading limitation that means a protection endpoint this system depends on
is simply not implemented in demo** — report that as a finding, never work
around it, and say plainly which behaviour therefore remains provable only on
testnet or mainnet.

### WP3 — Market BUY submission and post-fill protection installer
Objective: implement the market path in `python/bybit_spot/execution.py`.
Runtime authority: Python is the account and execution authority; Bybit private
WS is live execution authority.
Allowed scope: `execution.py`, `state.py`, `account.py`, `service.py`,
`models.py`, `rest.py`, `config.py`, `connectivity.py`, `market_data.py`,
`bybit_spot_env.example`. R10's environment model lands here.
Forbidden changes: removing any existing fail-closed branch; making REST
acceptance imply a fill; introducing `reduceOnly`, `positionIdx`, leverage or
margin fields; changing the sizing formula.
Acceptance criteria:
1. `submit_approved_plan` accepts `order_type == "MARKET"`, sizes with
   `market=True`, and submits `orderType=Market` with the `marketUnit` proved
   correct in WP2.
2. Filled quantity and average price come only from recorded execution events.
3. A new protection installer creates the WP2-proved native protection for the
   actual acquired quantity, is idempotent under retry, REST timeout, process
   restart, WS reconnect and delayed acknowledgement, and uses a deterministic
   `orderLinkId` derived from the existing execution identity.
4. Protection is verified by reading it back from Bybit before the trade is
   reported protected.
5. If protection cannot be established within a bounded deadline, the trade is
   marked unprotected, reconciliation is blocked, and no further exposure is
   created. Apply R5's degraded mode if and only if WP2 proved P1/P2
   unavailable.
Required evidence/tests: deterministic offline tests for every branch above.
Escalation triggers: any design that would require selling inventory the
strategy does not own, or that cannot guarantee single-occupancy of the base
asset.

### WP4 — Protection lifecycle, partial fills and reconciliation
Objective: extend `verify_protection`, `_cancel_sibling`, `reconcile` and the
state store to the market path and every protection mode.
Runtime authority: as WP3.
Allowed scope: `execution.py`, `state.py`.
Forbidden changes: weakening the one-`qty_step` tolerance; treating a failed
cancel as a successful one.
Acceptance criteria: partial fills raise protection without duplicating it;
duplicate protective orders are detected and reduced to one; sibling
cancellation on TP or SL execution; duplicate and out-of-order WS events are
idempotent; restart rebuilds bindings and detects orphaned, missing or
unprotected state; ambiguity blocks new entries.
Required evidence/tests: offline tests per bullet.
Escalation triggers: a state transition that cannot be made idempotent.

### WP5 — MQL market-entry intent and venue contract
Objective: let genuine market-entry intent reach Python.
Runtime authority: MT5 strategy owns entry intent; it owns no quantity.
Allowed scope: `MT5_PO3_Codex Include/BybitBridge.mqh`,
`MT5_PO3_Codex Include/TradeEngine.mqh`,
`MT5_PO3_Codex Include/Config.mqh`, `python/tests/test_bybit_mql_contract.py`.
Forbidden changes: any MT5-mode behaviour change; MQL sending a quantity; any
`CTrade` call reachable in Bybit mode.
Acceptance criteria:
1. `QueueOpenLimit` gains a truthful market-capable form (rename or sibling) that
   emits `order_type` reflecting real intent.
2. The adverse-drift guard at `TradeEngine.mqh:15831` applies to limit entries
   only; a market entry gets its own explicit, evidenced guard.
3. `live.intended_order_type` and the `[bybit_execution]` journal line report the
   real order type.
4. Compile with the FxPro MetaEditor at
   `C:\Program Files\FxPro - MetaTrader 5\metaeditor64.exe`: zero errors, zero
   warnings, `.ex5` newer than every `.mqh`.
Required evidence/tests: compile log; the Python-side MQL contract tests.
Escalation triggers: the strategy has no clean existing signal for market intent.

### WP6 — Part 1 test matrix
Objective: cover the acceptance list the user specified.
Allowed scope: `python/tests/`.
Forbidden changes: weakening existing tests to accommodate new code.
Acceptance criteria: tests exist and pass for — universe gainers/losers/turnover
ranking, filtering, dedup, refresh, a managed symbol leaving the universe, and
the MT5 scanner using exactly the manifest; market-data history bootstrap,
mapping, OHLC continuity, live updates, stale rejection, reconnect, duplicate and
out-of-order data; quote balance, base inventory, strategy-owned vs unrelated
holdings, quantity/min-notional enforcement, insufficient funds; long-only
enforcement, market BUY, limit BUY, SELL exit, idempotency, rejection, retry,
partial fill, restart recovery; attached protection, market-entry post-fill
protection, partial-fill protection, TP execution, SL execution, sibling
cancellation, duplicate-event handling, protection failure, unprotected-exposure
recovery; and removal proofs for leverage, margin, derivative position modes,
midnight flatten and MT5 broker submission.

Also required, all over a mocked transport with no network call: environment
resolution for `demo`, `testnet` and `mainnet` including all three URLs each;
the demo public-stream-from-mainnet split; `BYBIT_ENV` winning over a
contradictory legacy `BYBIT_TESTNET`; `BYBIT_TESTNET=false` with no `BYBIT_ENV`
raising an actionable error instead of resolving to mainnet; `mainnet` refused
without `BYBIT_ALLOW_MAINNET=true` and fully functional with it; and the
real-funds startup banner content.
Required evidence/tests: full `python -m pytest python/tests -q` output.
Escalation triggers: a required behaviour that cannot be tested offline — name
it for WP7 instead of skipping it.

### WP7 — Testnet end-to-end proof
Objective: prove the user's full Part 1 chain on testnet with a market entry.
Allowed scope: a run script and its evidence artifacts.
Acceptance criteria: one recorded run showing, in order — non-mainnet endpoint
proved (`api-demo.bybit.com`), and the demo/mainnet public-stream split logged
explicitly; universe manifest published; market data bootstrapped; a spot market BUY
submitted; authoritative fill observed via private execution events; protection
installed for the actual filled quantity; protection read back from Bybit and
verified; managed exposure persisted; then a clean teardown that cancels the
protection and sells the inventory back, leaving no orphaned orders. Every
artifact free of credential values.
Required evidence/tests: the recorded transcript and the state-store contents.
Escalation triggers: any step that would require a mainnet action.

### WP8 — Independent review and report
Objective: two independent reviews from different model families, at least one
attacking quantity, risk, order-state and idempotency assumptions.
Acceptance criteria: every reviewer finding is resolved, explicitly accepted as
an unverified item, or escalated. Produce `SUPERVISOR_REPORT.json` and
`SUPERVISOR_REPORT.md` per the report contract, including the workflow map,
files and functions changed, contracts changed, test and compile results,
end-to-end evidence, and remaining blockers relevant to Part 2.

## Exchange safety
- Mainnet mutation: forbidden
- Secret values: forbidden

Testnet authorization: YES

**Read this carefully — the authorized environment is DEMO, not testnet.**

The orchestrator's `-ExchangeMode` accepts only `Offline` and `Testnet`, so this
run is launched as `Testnet`. That flag here means "an authorized non-real-money
Bybit environment". The operator holds **Bybit Demo Trading** credentials, so the
actual authorized destination is `https://api-demo.bybit.com` with private
streams on `wss://stream-demo.bybit.com`. Treat every `EXCHANGE_SAFETY.md` rule
written about testnet as applying to demo identically.

Authorized mutation is limited to WP2 and WP7, and only after the worker has
proved from runtime configuration that the resolved REST base URL is
`https://api-demo.bybit.com` or `https://api-testnet.bybit.com`.

`https://api.bybit.com` is forbidden for any authenticated call. **One
exception, read-only:** in demo mode Bybit publishes no public stream, so
mainnet public market data (`/v5/market/*` and
`wss://stream.bybit.com/v5/public/spot`) is the correct source and is explicitly
allowed — unauthenticated, read-only, never signed.

Credentials live in `python/.env`, which no agent may open, print or summarize.
Use only the variable names.

## Final proof required
- requirement coverage R1-R9;
- complete diff audit;
- two independent reviews;
- exchange, risk and removal audits;
- explicit uncertainties, including anything provable only on mainnet.
