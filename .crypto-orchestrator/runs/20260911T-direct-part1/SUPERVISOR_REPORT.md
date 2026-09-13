# Bybit Spot migration — Part 1 — supervisor report

Run id: `20260911T-direct-part1`
Mission: `.crypto-orchestrator/current/MISSION.md` (Tier Deep, `Testnet authorization: YES`,
authorized environment **demo**, authorized mutation limited to WP2 and WP7).

**Authority for direct implementation.** CLAUDE.md "Default ownership" rule 7 permits direct
Claude implementation after "an explicit user instruction to bypass delegation for that task".
The user's instruction was *"do all the work yourself"*. A file-scoped takeover token was
written to `.crypto-orchestrator/current/CLAUDE_TAKEOVER.ok` covering
`python\bybit_spot\*`, `python\tests\*`, `python\bybit_spot_env.example`,
`MT5_PO3_Codex Include\*` and `.crypto-orchestrator\runs\*`, and is revoked at the end of
this run.

---

## 1. Verdict

The target chain is proven end to end against live Bybit Demo:

```
Bybit universe -> Bybit market data -> MT5 custom symbol -> strategy candidate ->
approved plan -> Bybit Spot order -> authoritative fill -> verified exchange-side
protection -> persisted managed exposure -> clean strategy-owned exit
```

Evidence: `.crypto-orchestrator/runs/20260911T-direct-part1/evidence/WP7_demo_e2e_evidence.json`,
verdict `chain_proven_on_demo`, 4 mutations, every one of them on `https://api-demo.bybit.com`,
teardown `clean: true`.

---

## 2. Requirement coverage

| Id | Requirement | Status | Evidence |
|---|---|---|---|
| R1 | Five failing Bybit tests green, each decided on evidence | Met | `isLeverage: 0` kept as the correct contract (user ruling); the other four resolved against the live V5 payloads. Five Bybit files: 72 passed. |
| R2 | Protection contract established from live demo responses, not documentation | Met | `WP2_probe_evidence.json`. P1 `170003`, P2/P2M `170202`, P2T `170130`, P2B `170003` — all refused. P2O, P3, P3M, CONTROL accepted. Only **P3M** (`orderFilter=tpslOrder`, `orderType=Market`, `marketUnit=baseCoin`, `triggerPrice`, no `timeInForce`) is usable for held inventory. |
| R3 | MARKET BUY; fill from private execution events; protection for the acquired quantity; read back | Met | WP7 `06`–`08`. Requested `0.000161`; private stream reported `0.000161 @ 77335.6` and fee `1.61e-7 BTC`; `managed_open_qty = 0.000160839` (fee-aware, not the requested size); stop read back from Bybit as `Untriggered`, `qty 0.000160`, `triggerPrice 75788.8`, `isLeverage 0`. |
| R4 | `protected >= managed` within one `qty_step`; partial fills raise protection; no oversell; sibling cancel | Met | WP7 `08`: managed `0.000160839`, protected `0.000160`, gap `8.39e-7` < `qty_step` `1e-6`. Sibling-cancel, no-oversell and partial-fill behaviour covered by `tests/test_bybit_spot_account_execution.py`. |
| R5 | Degraded native SL-only mode, recorded in state and response, fail closed | Met | Response carries `protection_mode=DEGRADED_SL_ONLY_NATIVE`, `take_profit_mode=STRATEGY_MANAGED`, `protection_notice=degraded_native_stop_loss_only_take_profit_strategy_managed`; banner logs it at startup in every environment. |
| R6 | MT5 forwards genuine MARKET intent; limit drift guard stays limit-only | Met | `test_bybit_entry_intent_mirrors_the_mt5_market_ok_rule` pins the identical `market_ok` rule text in both placement paths and the limit-only guard. |
| R7 | Restart and reconciliation across every protection mode | Met | `test_manifest_plan_fill_protection_persistence_and_restart_recovery`; live WP7 `03` reconciled `complete: true`; `test_restart_reinstalls_the_missing_native_stop_from_persisted_identity`. |
| R8 | MT5 mode unchanged; Bybit mode uses no leverage/margin/position mode/flatten/MT5 submission | Met | `test_bybit_execution_branch_cannot_reach_ctrade_or_mt5_account_sizing`, `test_mt5_order_position_rollover_and_account_recovery_are_disabled_for_bybit`. Live payloads carry `isLeverage: 0`, no `reduceOnly`, no `positionIdx`. |
| R9 | `bybit_spot_env.example` documents every variable | Met | File lists `BYBIT_ENV`, `BYBIT_ALLOW_MAINNET`, legacy `BYBIT_TESTNET`, `BYBIT_MARKET_PROTECTION_MODE`, `BYBIT_PROTECTION_DEADLINE_SEC` and the rest. `python/.env` was never opened. |
| R10 | Three-way environment model; mainnet unselectable by omission/falsey/typo; demo public-stream asymmetry explicit | Met | `BybitEnvironment` + `_resolve_environment` + `startup_banner`; WP7 `01` records the demo split verbatim. |
| R11 | Mainnet a first-class mode behind `BYBIT_ALLOW_MAINNET=true`, proven offline only | Met | `tests/test_bybit_config_rest.py` covers URL resolution, both guard states, banner content and every refusal path over a mocked transport. **No agent made an authenticated mainnet call**; the only mainnet traffic in this run was unauthenticated public market data. |

---

## 3. Work packages

| WP | Outcome |
|---|---|
| WP1 | Verified from tree; the five target test files are green. |
| WP2 | Live demo protection probe; P3M is the only usable native shape for held inventory. |
| WP3 | Execution adapter: market/limit BUY, SELL, cancel, amend, idempotency, fills, fees, partial fills, restart recovery. |
| WP4 | Protection invariant, deadline, sibling cancel, no oversell, fail-closed. |
| WP5 | MQL side: venue switch, custom-symbol bridge, no `CTrade` reachable in Bybit mode. Compile **0 errors, 0 warnings**. |
| WP6 | Python test matrix. |
| WP7 | Live demo end-to-end, `chain_proven_on_demo`, clean teardown. |
| WP8 | This report. |

---

## 4. Defects found and fixed in this session

### 4.1 Bybit Spot publishes no best bid/ask on the `tickers` topic — the venue was unreachable

Proven from live payloads, not inferred:

```
tickers.BTCUSDT       -> {"symbol","lastPrice","highPrice24h","lowPrice24h","prevPrice24h",
                          "volume24h","turnover24h","price24hPcnt","usdIndexPrice"}   <- no quote
orderbook.1.BTCUSDT   -> {"s","b":[["77436.2","0.070652"]],"a":[["77436.3","0.499292"]],"u","seq"}
```

`MarketDataBridge.on_ticker` required `bid1Price`/`ask1Price`, so on Spot `state.bid` stayed `0`,
readiness reported `invalid_ticker` for every symbol for ever, `live_quote` never returned and
`allow_new_entries` was false everywhere. **Every Bybit entry, market or limit, was impossible.**
WP7 runs 4 and 5 died exactly there.

Fix, symmetric across the boundary:

* `market_data.py` — the quote gets its own clock, `last_quote_ms`. `on_ticker` no longer owns the
  quote (it still accepts one, because the REST ticker row and the non-Spot streams do carry it);
  a ticker with no quote and no quote yet established reports `awaiting_orderbook_quote` by name.
  New `on_orderbook` is the Spot quote source, with the same freshness/ordering/validity discipline.
  `_healthy` takes the **minimum** of the three clocks, so a live ticker can never vouch for a dead
  book. `resync` zeroes the quote clock too.
* `service.py` — subscribes `orderbook.1.<symbol>` and routes it.
* `BybitBridge.mqh` — `m_cache_last_quote_ms` cache slot, folded into `freshest_safe` and the
  out-of-order guard; the MT5 tick is stamped with the quote's own clock; the slot is zeroed on a
  fresh cache entry and on a service restart.

Six regression tests, all falsified against a reconstructed pre-fix tree (7 failed / 16 passed
before the fix, 72 passed after).

### 4.2 Unsellable dust kept a symbol managed for ever, and could block every future entry

After the WP7 exit the trade held `8.39e-7 BTC` — below `qty_step`, therefore unsellable and
unprotectable by exchange rule, and correctly labelled `DUST_BELOW_QTY_STEP`. But
`open_trades()` and `managed_symbols()` keyed on `managed_open_qty > 0`, so the symbol stayed
managed permanently. Reconciliation then treated every foreign order and execution on that symbol
from the trailing 7-day window as an orphan:

```
reconcile -> {"complete": false, "reason": "orphan_orders", "orphaned": [... 16 rows ...]}
```

`allow_new_entries` requires `reconciliation_complete`, so **one probe trade would have blocked
every Bybit entry on the account for a week.**

Fix in `state.py`: one shared `OPEN_TRADE_WHERE` clause retires a trade from the open set only
once the exchange has settled every claim on it — `DUST_BELOW_QTY_STEP` (written only when no
entry is active and no protective order lives), no exit in flight, not `PENDING`/`AMBIGUOUS`, and
no order the exchange still reports live. Nothing is forgotten: `managed_open_qty` keeps the
residue, so `managed_inventory_rows` and `managed_open_quantity` still report it and no sell can
exceed it. Two regression tests, both falsified.

### 4.3 The WP7 teardown raced the fail-closed rules it was meant to prove (probe-only)

Cancelling the native stop by hand made the maintainer re-arm a fresh stop on the next tick, and
`sell_exit` then refused with `sell_requires_entry_and_native_protection_cancel_confirmation`
because a live stop still reserved the inventory. Both refusals are correct. The teardown now
drives the adapter's own exit sequence (`_begin_strategy_exit`: cancel, prove the stop terminal on
the exchange, then market-sell exactly the managed quantity). No product behaviour was changed.

A second probe-only gap: the driver hand-drives the service instead of calling `run()`, so it never
performed the per-iteration maintenance `run()` owns. A cold 180,000-bar bootstrap outlives its own
freshness window, so the first live kline is legitimately more than one bar ahead of the last
bootstrapped bar and `live_kline_gap` is the correct fail-closed reading; the REST resync that
recovers it lives in `run()`. The probe now performs the same two duties.

---

## 5. Findings — accepted, not fixed

1. **No auto-flatten on protection failure.** If the native stop cannot be installed, the position
   is marked `UNPROTECTED` and all new exposure is blocked, but the existing inventory is not sold.
   Deliberate: a forced market exit is itself a trade.
2. **Bounded unprotected window during the strategy take-profit exit.** Between the stop cancel and
   the sell fill the inventory is unprotected by design; the sequence is deadline-bounded and
   re-arms the stop if the exit is abandoned.
3. **The strategy take-profit depends on the public feed.** With no fresh quote there is no TP
   evaluation. The native stop still protects the downside.
4. **Native attached TP/SL for *limit* entries is not live-proven on demo.** WP2 proved the market
   path only; the limit path keeps native attached TP/SL and is covered by offline tests.
5. **Foreign activity on a managed symbol holds reconciliation incomplete for up to 7 days.**
   Any order or execution on that symbol not owned by this service — a manual trade, another bot, a
   previous probe — is reported as an orphan and blocks new entries. This is deliberate fail-closed
   behaviour and was **not** weakened; the mitigation is operational (a dedicated key or sub-account).
6. **P2O is a silent downgrade.** Bybit accepts an OCO-shaped payload but returns a plain limit
   SELL with no stop; it is never used.
7. **Cold-start cost.** 180,000 M1 bars is 184 sequential kline pages per symbol; the demo host
   serves them at roughly half mainnet's rate (measured 1.74 s vs 0.85 s per page), so a cold
   bootstrap takes minutes per symbol and needs a REST deadline well above the 8 s default. WP7
   used `BYBIT_REST_TIMEOUT_SEC=30`; no validation was changed.
8. **With default MT5 inputs nearly every Bybit entry becomes MARKET**, hence degraded SL-only
   protection with a strategy-managed take profit. Operators must know this.
9. **A sub-minimum protection gap fails closed**: if the required stop quantity is below
   `minOrderQty`, protection cannot be installed and new exposure is blocked.
10. **Pre-existing, out of scope, not fixed:**
    `tests/test_openrouter_provider_contract.py::PythonMqlProviderModeAgreementTests::test_mql_accepts_every_python_trading_provider_mode`
    fails because `OPENCODE_API` is absent from `ai_provider.py`. The mission forbids both adding it
    and weakening the test.
11. **Environment, not code:** `websocket-client` was declared in
    `python/bybit_spot/requirements.txt` but was not installed in this interpreter; it was installed
    to restore the declared environment. No other dependency gap remains — the full suite runs.

---

## 5b. Test results

Full Python suite, `python -m pytest -q -p no:randomly` from `python/`:

```
1 failed, 1053 passed, 11 skipped, 584 subtests passed in 57.30s
```

The single failure is finding 10 above — the pre-existing, out-of-scope `OPENCODE_API` provider-mode
contract test. It was neither fixed nor skipped, as the mission requires. Every other test in the
repository passes, including all five originally-failing Bybit files and the fifteen regression tests
written in this run.

MQL compile (FxPro MetaEditor, isolated scratch tree): **0 errors, 0 warnings, 192,815 ms**.
No `.mqh` changed after that compile — the dust fix was Python-only — so the build is current.

---

## 6. Evidence index

| Artifact | What it proves |
|---|---|
| `evidence/WP2_probe_evidence.json` / `.txt` | Which native protection shapes Bybit Spot actually accepts for held inventory. |
| `evidence/WP7_demo_e2e_evidence.json` / `.txt` | The whole chain on live demo, with every payload as sent and every row as Bybit reported it. |
| MQL compile | 0 errors, 0 warnings, isolated scratch tree, FxPro MetaEditor. The FxPro terminal directory was never written to. |

---

## 7. Safety attestation

* No authenticated call was made to `https://api.bybit.com`. The only mainnet traffic was
  unauthenticated public market data (`/v5/market/*`, `wss://stream.bybit.com/v5/public/spot`),
  which is required because Bybit Demo publishes no public stream.
* Every mutating call passed a hard assertion that the resolved REST base URL is
  `https://api-demo.bybit.com` or `https://api-testnet.bybit.com`, immediately before the call.
  The recorded ledger shows 4 mutations, all on the demo host.
* `python/.env` was never opened, read, printed or summarized. No secret value appears in any
  artifact; request bodies are persisted as sent and carry no credentials.
* Every demo mutation was cleaned up: orders cancelled, only the probe's own inventory sold back.
  Final state: no native protection rows, no open protection obligations.
* No file under the FxPro terminal directory was modified.
* No validation was bypassed, no fail-closed branch weakened, no TODO or placeholder left.
