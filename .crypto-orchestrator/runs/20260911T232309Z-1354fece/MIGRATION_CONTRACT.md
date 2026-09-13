# Migration contract — Bybit Spot stabilization (Mission A of Part 2)

Authored by Claude (architect) on 2026-09-12 from executable paths, live-demo evidence
and a measured baseline. The Part 1 contract this supersedes is preserved verbatim in
`.crypto-orchestrator/runs/20260910T070143Z-82bd8b89/MIGRATION_CONTRACT.md`; every
Part 1 rule not contradicted below still binds.

## 0. Sequencing decision

The operator's Part 2 request (volume, correlation, total cost, cost-aware sizing,
AI contract extension, research ledger) is split into two delegated missions:

- **Mission A (this one)** closes the eleven accepted-but-unfixed findings from the
  Part 1 report. They are all stability and protection defects in the execution,
  reconciliation, market-data and test-resolution layers — the exact layers Part 2
  builds on. Building Part 2 on top of them would inherit every one.
- **Mission B** implements Part 2 sections 1-12 on the stabilized tree, including the
  single deliberate AI-contract bump.

**Mission A must not change the AI request schema, candidate identity, candidate hash,
execution fingerprint, contract-manifest material, or any contract version constant in
`Config.mqh` / `decision_integrity.py` / `compatibility_manifest.py`.** If a Mission A fix
turns out to require one of those, stop and escalate; it moves to Mission B.

## 1. Runtime authority (re-derived 2026-09-12)

| Concern | Owner | Classification | Evidence |
|---|---|---|---|
| Strategy / decision (PO3, FVG, setup, AI gate) | MT5 EA + `python/ai_gate.py` | ACTIVE_AUTHORITY | unchanged from Part 1 |
| Market data, Bybit mode | `python/bybit_spot/market_data.py` -> bus -> `BybitBridge.mqh` custom symbols | ACTIVE_AUTHORITY | Spot quote from `orderbook.1` (`on_orderbook`), ticker has no quote on Spot (Part 1 §4.1) |
| Account / sizing, Bybit mode | `python/bybit_spot/account.py` `size_buy` | ACTIVE_AUTHORITY | only quantity source; MQL never sends quantity |
| Execution + protection, Bybit mode | `python/bybit_spot/execution.py` | ACTIVE_AUTHORITY | `submit_approved_plan`, `_ensure_degraded_protection`, `_advance_strategy_exit`, `_check_strategy_take_profit`, `maintain`, `reconcile` |
| Live execution state | Bybit private order/execution WebSocket | ACTIVE_AUTHORITY | REST is reconciliation only |
| Identity-bound inventory | `python/bybit_spot/state.py` (SQLite) | ACTIVE_AUTHORITY | `managed_open_qty`, `OPEN_TRADE_WHERE` |
| Market-entry intent | `TradeEngine.mqh` `_PlaceBybitSpot` `market_ok` rule | ACTIVE_AUTHORITY | `:15836`, forwards `max_entry_price` |
| Legacy MT5 spread gate in Bybit mode | `_SpreadWithinLimits` at `_PlaceBybitSpot:15825` | ACTIVE, **out of scope for Mission A** | replaced in Mission B |

### 1b. Fork topology — newly established, and the root cause of finding 10

This repository (`...\PO3_Codex\crypto`, "the crypto fork") is a fork of the sibling
repository `...\PO3_Codex\MT5` ("the MT5 fork"), which is a separate git repository that
trades live on FxPro. **Both forks target the same FxPro terminal namespaces:**

- MQL includes: `%APPDATA%\MetaQuotes\Terminal\0148BD5691B65B0F2157627A4231F3DE\MQL5\Include\MT5_PO3_Codex`
- MQL experts: `...\MQL5\Experts\MT5_PO3_Codex`
- File bus: `%APPDATA%\MetaQuotes\Terminal\Common\Files\PO3_AI_BUS`

Measured on 2026-09-12: the deployed include tree is **the MT5 fork's**, not this repo's.
It has no `BybitBridge.mqh`, it is behind this repo on 13 files, and it is *ahead* on
`Config.mqh` (`AI_PROVIDER_MODE_OPENCODE = "OPENCODE_API"`, `InpPreCloseFlattenEnable`,
`InpPreCloseFlattenForexOnly`), `Risk.mqh` (`PO3SymbolIsForexPair`) and `TradeEngine.mqh`.
The MT5 fork's `python/ai_provider.py` implements `OPENCODE_API`; this repo's does not.

Consequence: this repo's MQL-source tests auto-resolve (`test_governance_contracts.py
_resolve_mql_include_root`) or hardcode (`test_decision_integrity.py:39`,
`test_bus_cohort_and_parity.py:32`, `test_canonical_request_wait_contract.py:35/39`,
`test_authoritative_response_contract.py:1875`, `test_order_adapter_contract.py:205`,
others) **the MT5 fork's deployed tree**, and therefore assert against another
repository's code. `test_mql_accepts_every_python_trading_provider_mode` is red for that
reason alone. The earlier descriptions ("deployed Config.mqh stale", "deployed file ahead
of the repository") both misread a two-fork topology as a one-repo drift.

Classification of the shared namespaces from this fork's point of view:

| Path | Classification |
|---|---|
| `...\MQL5\Include\MT5_PO3_Codex`, `...\MQL5\Experts\MT5_PO3_Codex` | **FOREIGN — owned by the MT5 fork, live.** Never read by this repo's tests, never written by this repo's tooling. |
| `...\PO3_Codex\MT5` (sibling repo) | FOREIGN. Never read for authority, never written. |
| `Common\Files\PO3_AI_BUS` | SHARED, hazardous: a gate from each fork would compete for the same single-instance lease and request queue. See WP1. |

## 2. Behaviour classification for Mission A

| Change | Class |
|---|---|
| Tests resolve MQL from this repository; fork namespace isolation | BUG_FIX |
| Software stop guard while native protection is absent or suspended | INTENTIONAL_STRATEGY_CHANGE — architect decision on operator delegation ("fix with what you see better"); it executes the approved plan's own stop, it opens nothing |
| Bounded unprotected dwell (`BYBIT_UNPROTECTED_MAX_SEC`) ending in a strategy-owned exit | INTENTIONAL_STRATEGY_CHANGE — same basis; sells only strategy-managed inventory |
| Management-only REST quote fallback | PROVIDER_ADAPTATION |
| Event-driven TP-exit sequencing + measured unprotected window | BUG_FIX |
| Market intent executed as a price-capped marketable limit with attached TP/SL, **only if WP2 proves it live** | PROVIDER_ADAPTATION — intent (immediate execution at or below `max_entry_price`) preserved; protection upgraded from SL-only to TP+SL |
| Protectable-quantity sizing check; sub-minimum residual classified as bounded dust | BUG_FIX |
| Stop quantity top-up by amend (if proven) instead of an un-placeable tranche | PROVIDER_ADAPTATION |
| Foreign activity classified instead of blocking for 7 days | BUG_FIX |
| Protective-order shape allowlist + read-back shape assertion | BUG_FIX |
| Persistent kline cache, delta bootstrap, bounded concurrent bootstrap, separate bootstrap deadline | PROVIDER_ADAPTATION |
| Declared Python dependencies + startup dependency preflight | BUG_FIX |

## 3. Risk invariants that may not drift in Mission A

Everything in Part 1 §3, plus:

- the sizing formula in `account.size_buy` is **unchanged** in Mission A (Mission B owns
  the cost-aware change). Mission A may only *add* the protectable-quantity rejection;
- no exit may ever sell more than strategy-managed inventory (`validate_sell`);
- a software exit never opens, never reverses, never borrows; it is a Sell of
  identity-bound inventory with a deterministic `orderLinkId`;
- `PROTECTION_TOLERANCE_STEPS` stays one `qty_step`;
- reconciliation still blocks on: own-prefix orphans, missing identity-bound orders,
  duplicate protection, unprotected inventory, ambiguity, borrowed assets, and wallet below
  managed inventory. Only *foreign* rows that encroach on nothing stop blocking.

## 4. Exchange facts already proven live (Part 1 WP2, demo, 2026-09-11)

Held-inventory protection: P1 (`Sell Limit` + `stopLoss`) 170003; P2/P2M `tpslOrder` with
both sides 170202; P2T 170130; P2B 170003; **P2O `OcoOrder` accepted but created a plain
Limit Sell with no stop** (silent downgrade); P3 and **P3M** (`tpslOrder`, Market,
`marketUnit=baseCoin`, `triggerPrice`) accepted. Buy fees on Spot were charged in the
**base** coin (`1.61e-7 BTC` on `0.000161`).

Not yet proven live — Mission A WP2 settles these:

- L1 marketable `Limit` BUY (GTC) carrying `takeProfit` + `stopLoss`: accepted? after the
  fill, which native TP/SL rows exist, with what `stopOrderType`, quantity and trigger?
- L2 the same with `timeInForce=IOC`;
- L3 what those attached rows cover after a **partial** fill (only if observable);
- L4 whether one side triggering cancels the sibling natively (only if observable within a
  bounded wait; otherwise recorded as unverified and covered by `_cancel_sibling`);
- A1 whether `amend_spot_order` can raise the `qty` of a live P3M stop.

## 5. Evidence rule

Documentation is not evidence for L1-L4 or A1. Only raw demo request/response bodies and
`/v5/order/realtime` read-backs are. A shape that is not proven is not used.
