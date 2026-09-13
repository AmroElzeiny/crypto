# Migration contract — Bybit Spot Part 1, market-entry protection

Authored by Claude (architect) on 2026-09-10. Derived from executable paths, not
from filenames, comments or migration intent.

## 1. Runtime authority as established from executable code

| Concern | Owner | Classification | Evidence |
|---|---|---|---|
| Strategy / decision (PO3, FVG, setup, AI gate) | MT5 EA + `python/ai_gate.py` | ACTIVE_AUTHORITY | `TradeEngine.mqh` builds every plan; `_PlaceBybitSpot` is reached only after the full deterministic + AI gate |
| Market data (Bybit mode) | `python/bybit_spot/market_data.py` -> bus -> `BybitBridge.mqh` custom symbols | ACTIVE_AUTHORITY | `BybitBridge.mqh:110 _EnsureCustomSymbol`, `:164 _ImportHistory`, `:220 _ApplyLive` |
| Market data (MT5 mode) | FxPro terminal | ACTIVE_AUTHORITY, unchanged | `InpExecutionVenue == PO3_EXECUTION_MT5` branches |
| Scan universe (Bybit mode) | `python/bybit_spot/universe.py` -> manifest -> `BybitBridge.LoadScanSnapshot` | ACTIVE_AUTHORITY | `BybitBridge.mqh:407`, `MarketWatchScanner.mqh` |
| Account / balance / sizing (Bybit mode) | `python/bybit_spot/account.py` | ACTIVE_AUTHORITY | `size_buy` is the only quantity source; MQL is forbidden from sending `quantity` (`execution.py:129`) |
| Execution (Bybit mode) | `python/bybit_spot/execution.py` | ACTIVE_AUTHORITY | `TradeEngine.mqh:15938` routes to `_PlaceBybitSpot`, which only writes a request file |
| Execution (MT5 mode) | `CTrade` in `TradeEngine.mqh` | ACTIVE_AUTHORITY, unchanged | `_PlaceMarket` below `:15912` |
| Live execution state (Bybit mode) | Bybit private order/execution WebSocket | ACTIVE_AUTHORITY | `execution.py on_order` / `on_execution`; REST is reconciliation only |
| Identity-bound strategy inventory | `python/bybit_spot/state.py` (SQLite) | ACTIVE_AUTHORITY | `managed_open_qty`, never wallet-derived |
| MT5 balance/equity/margin in Bybit mode | — | UNREACHABLE by design | `TradeEngine.mqh:7359/7412/7996/8052/8079/8106/8130/8425/8435` return early for `PO3_EXECUTION_BYBIT` |
| Midnight flatten / rollover cancel in Bybit mode | — | UNREACHABLE by design | `TradeEngine.mqh:17150/17265/18924/19000/19010` return early; `PO3_AIGate_ScannerEA.mq5:343` gates `EntryFreezeActive` on MT5 only |
| `tester_cache_rekey.py` | — | LEGACY_REFERENCE, disarmed | raises `RekeyUnsound` (CLAUDE.md 4y) |

**MARKET entry in Bybit mode is currently UNREACHABLE.** `BybitBridge.mqh:528`
hardcodes `order_type = "LIMIT"`, and `execution.py:233` refuses `MARKET`
outright. A market-intent plan is silently converted into a limit request and
then dies at `bybit_limit_entry_adverse_drift_exceeded` (`TradeEngine.mqh:15831`).
This is the defect this mission repairs.

## 2. Behaviour classification for every change in this mission

| Change | Class |
|---|---|
| MQL emits `order_type=MARKET` when the strategy intends a market entry | PRESERVE_INTENT — MT5 mode already distinguishes market from limit; Bybit mode was erasing that intent |
| Python accepts and sizes a spot MARKET BUY | PROVIDER_ADAPTATION |
| Post-fill native protection installer | PROVIDER_ADAPTATION — Spot has no derivatives trading-stop API |
| `size_buy(market=True)` reachable, using `max_market_qty` | PRESERVE_INTENT — the branch already exists and is correct |
| SL-only degraded protection mode when a combined TP+SL sell is not creatable | INTENTIONAL_STRATEGY_CHANGE — explicitly decided by the user on 2026-09-10 |
| Explicit `isLeverage: 0` on every spot payload | BUG_FIX — the stale test asserted absence; explicit zero is strictly safer |
| Any change to MT5-mode behaviour | FORBIDDEN unless it is a shared correctness bug, named and evidenced |

## 3. Risk invariants that may not drift

Unchanged by this mission, and each must be re-proved by test:

- risk-per-trade money/percent and the strategy x AI multiplier product;
- stop distance meaning (`entry - stop`, quote-denominated);
- target semantics (`take_profit` is the plan's tp2);
- the sizing formula in `account.size_buy`, including the
  `(entry + stop) * (fee_rate + slippage_rate)` cost term;
- exposure cap `BYBIT_MAX_OPEN_TRADES`;
- long-only: no short open, no borrow, `isLeverage` always 0;
- `qty_step` / `min_qty` / `max_qty` / `min_notional` enforcement and
  ROUND_DOWN direction;
- never classify unrelated wallet holdings as strategy inventory.

A market entry legitimately sizes against `max_market_qty` rather than
`max_limit_qty` and prices risk from the plan entry, not the fill. If the
achieved average fill price makes realized risk exceed the sized risk beyond
tolerance, that is a finding to report, not something to silently accept.

## 4. Exchange-boundary checks required for this mission

- `category=spot` on every request; `orderFilter` values must be ones the live
  create-order endpoint actually accepts, proven by response, not by doc reading;
- `marketUnit` semantics: `baseCoin` vs `quoteCoin` for a spot market BUY;
- REST acceptance is not fill authority — only private WS execution events, or
  REST reconciliation of those, may establish filled quantity or average price;
- partial and multiple fills increase protection; they never duplicate it;
- `orderLinkId` is deterministic and <= 36 chars (`_order_link` yields 33);
- duplicate-request codes 10014 / 110072 are treated as ambiguity, never success;
- protection quantity tolerance is exactly one `qty_step`
  (`PROTECTION_TOLERANCE_STEPS`);
- testnet endpoint must be proved from runtime config before any mutation.

## 4b. Environment model — CORRECTED 2026-09-10, this is now a THREE-way choice

The user holds **Bybit Demo Trading** credentials, not testnet credentials.
`bybit_spot/config.py` models only two environments:

```python
return "https://api-testnet.bybit.com" if self.testnet else "https://api.bybit.com"
```

With the user's `BYBIT_TESTNET=false`, that resolves to **live mainnet**. This is
a latent foot-gun and must be closed as part of this mission.

Verified against Bybit's Demo Trading documentation on 2026-09-10:

| Environment | REST | Private WS | Public WS |
|---|---|---|---|
| `mainnet` | `https://api.bybit.com` | `wss://stream.bybit.com/v5/private` | `wss://stream.bybit.com/v5/public/spot` |
| `testnet` | `https://api-testnet.bybit.com` | `wss://stream-testnet.bybit.com/v5/private` | `wss://stream-testnet.bybit.com/v5/public/spot` |
| `demo` | `https://api-demo.bybit.com` | `wss://stream-demo.bybit.com/v5/private` | **none — mainnet public stream must be used** |

Further verified facts:

- Demo Trading **supports Spot**.
- Demo Trading has **no public WebSocket**. Bybit states public data is identical
  to mainnet and directs clients to `wss://stream.bybit.com`. So in demo mode the
  market-data path legitimately reads **mainnet public** endpoints while the
  account and execution path reads and writes **demo** endpoints. This asymmetry
  is real and must be explicit in code, never incidental.
- Demo API keys are created from the demo account on the **mainnet** site. A
  testnet-created demo key is meaningless. Demo and testnet keys are not
  interchangeable, so the environment cannot be inferred from the credential.
- Demo Trading is deliberately not feature-complete. Any endpoint this system
  needs that demo does not implement is a finding, not something to work around.

### Required environment contract

- Environment becomes an explicit, named selection. `BYBIT_TESTNET` alone is
  insufficient because `false` currently means mainnet.
- `mainnet` must be impossible to select by omission, by a falsey value, or by a
  typo. Selecting it must require a distinct explicit opt-in that this codebase
  never sets, and authenticated mutation against it stays forbidden regardless.
- The resolved REST base URL, private WS URL and public WS URL must be logged as
  a startup banner, and every authenticated mutation path must assert the
  resolved environment before acting.
- `demo` classification: ACTIVE_ADAPTER, non-real-money, authorized for this
  mission's proof work.
- `mainnet` classification: **ACTIVE_ADAPTER, real money.** Per the operator's
   instruction on 2026-09-10 this is a first-class supported product mode and must
  be fully functional once `BYBIT_ALLOW_MAINNET=true` is set. Separate the two
  ideas cleanly and do not conflate them:
  - the *product* supports real Spot trading on mainnet;
  - *no agent* may ever make an authenticated mainnet call, in this run or any
    other. Mainnet is proved by offline tests over a mocked transport; live
    validation is the operator's own manual action.
  This distinction is the whole reason the mode can be built safely by delegation.

## 5. Unresolved at authoring time — WP2 must settle it from the live API

Bybit's published documentation is self-contradictory on the one point this
mission depends on:

- attached `takeProfit` + `stopLoss` is documented for spot **Limit** orders;
- the only documented spot `orderFilter=tpslOrder` example is **single-sided**
  (`triggerPrice` alone);
- yet `OcoOrder` and `BidirectionalTpslOrder` are published `stopOrderType`
  values for spot, and are accepted `orderFilter` values on the *query*
  endpoints — which is what the Bybit UI creates for spot holdings.

Documentation is therefore NOT acceptable evidence here. WP2 must determine from
live testnet responses which of the following the create endpoint accepts for
inventory already held, and record the raw evidence:

- **P1** one Sell Limit at the TP price carrying an attached `stopLoss`
  (occupies the inventory exactly once — the architect's preferred shape);
- **P2** `orderFilter=tpslOrder` carrying both `takeProfit` and `stopLoss`;
- **P3** `orderFilter=tpslOrder` single-sided SL only (the agreed fallback).

The implementation must select among these by observed capability, never by
assumption, and must fail closed if none is available.
