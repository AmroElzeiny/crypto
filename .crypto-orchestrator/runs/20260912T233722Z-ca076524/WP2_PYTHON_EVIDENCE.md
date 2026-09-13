# WP2 Python Evidence — run 20260912T233722Z-ca076524 (Offline)

Worker: implementation (opencode-go/qwen3.8-flash). No exchange calls, no service
start/stop, no git mutations. Only the five authorized files were edited; MQL
untouched; test files untouched (WP4 owns R7 test updates).

## Exact edits

### 1. `python/bybit_spot/market_data.py`

**1a (R2) `MarketDataBridge.on_kline` ordering block.** Replaced

```
prior = state.last_kline
if event_ms <= state.last_event_ms or (prior and bar.start_ms < prior.start_ms):
    if prior == bar and event_ms == state.last_event_ms:
```

with the rollover rule (plus a rationale comment):

```
prior = state.last_kline
same_event_ms = event_ms == state.last_event_ms
rollover = (
    prior is not None
    and same_event_ms
    and prior.confirmed
    and bar.start_ms == prior.start_ms + 60_000
)
if (
    event_ms < state.last_event_ms
    or (prior and bar.start_ms < prior.start_ms)
    or (same_event_ms and not rollover)
):
    if prior == bar and same_event_ms:
```

Equal `event_ms` is now accepted ONLY for a confirmed-prior → next-minute bar
(Bybit rollover double-message with shared `ts`). Exact duplicates stay
`duplicate_kline`; every other equal-ts case and older bars stay
`out_of_order_kline`. No other rule changed (future-skew, start boundary,
`stale_kline_boundary`, `live_kline_gap` gap check, and the fault-clear set all
untouched; acceptance of the rollover bar clears a latched
`out_of_order_kline`/`duplicate_kline` fault exactly as before).

**1b (R3-Py) per-clock health.** Constructor gained `kline_stale_after_sec: int
= 75` after `stale_after_sec` and sets
`self.kline_stale_after_ms = max(60_000, kline_stale_after_sec * 1000)` (with a
comment naming the 1–60 s provider cadence; `stale_after_ms` semantics
unchanged). `_healthy` replaced

```
and now_ms - min(state.last_event_ms, state.last_ticker_ms, state.last_quote_ms)
<= self.stale_after_ms
```

with three per-clock comparisons:

```
and now_ms - state.last_event_ms <= self.kline_stale_after_ms
and now_ms - state.last_ticker_ms <= self.stale_after_ms
and now_ms - state.last_quote_ms <= self.stale_after_ms
```

All other conjuncts (`public_connected`, `history_ready`, `not state.fault`,
the three `> 0` checks, `bid > 0`, `ask >= bid`) unchanged.

### 2. `python/bybit_spot/config.py`

- Dataclass: inserted `kline_stale_after_sec: int = 75` immediately after
  `kline_rest_timeout_sec: int = 8` (with comment); no existing field reordered.
- `BybitConfig.from_env`: added
  `kline_stale_after_sec=_integer(env, "BYBIT_KLINE_STALE_AFTER_SEC", 75, 60),`
  directly after the `stale_after_sec=` line.
- `startup_banner`: appended the exact mandated
  `bybit_market_clock_bounds ticker_quote_stale_after_sec=%d kline_stale_after_sec=%d basis=bybit_kline_push_cadence_1_60s`
  line right after the `bybit_kline_bootstrap ...` append.

### 3. `python/bybit_spot/service.py`

- Bridge construction now passes
  `kline_stale_after_sec=config.kline_stale_after_sec`.
- (R4) `_bootstrap_symbol` `except Exception` branch rewritten:
  `message = str(exc) or type(exc).__name__`;
  `insufficient_history:`-prefixed → fault
  `history_bootstrap_excluded:{message}` + `LOGGER.warning("history_bootstrap_excluded symbol=%s reason=%s", ...)`;
  otherwise → fault `history_bootstrap_failed:{type(exc).__name__}:{message}` +
  `LOGGER.error("history_bootstrap_failed symbol=%s error=%s message=%s", ...)`.
  `ServiceStopping` path, the 180000-bar requirement (`bars_required` unchanged,
  still from `config.history_m1_bars`) and the symbol exclusion mechanism
  (`set_fault` + `history_ready=False`; verified no consumer pattern-matches the
  old literal — grep across `python/bybit_spot`, `python/tests`, and MQL found
  only the WP4-owned test pin) are unchanged.

### 4. `python/bybit_spot_env.example`

Added `BYBIT_KLINE_STALE_AFTER_SEC=75` with the exact mandated comment block
directly after `BYBIT_STALE_AFTER_SEC=15`.

### 5. `python/tests/conftest.py`

Added the exact autouse `isolate_tests_from_private_dotenv` fixture
(`monkeypatch.setattr(bybit_config, "load_dotenv", lambda *a, **k: None)`).
Verified every `BybitConfig.from_env` call site in `tests/` passes an explicit
mapping with `load_file=False`, so the fixture is purely defensive and no test
depended on loading `python/.env`.

## Focused verification (mission command)

```
python\.venv\Scripts\python.exe -m pytest tests/test_bybit_spot_universe_market.py \
  tests/test_bybit_scan_schedule.py tests/test_bybit_config_rest.py \
  tests/test_orphan_acknowledgement.py tests/test_bybit_spot_end_to_end.py -q
```

(run from `python/`; the venv resolves to `.venv\Scripts\python.exe` there)

- Baseline before edits: **106 passed**.
- After edits: **104 passed, 2 failed** (2.5–6 s):
  1. `tests/test_bybit_spot_end_to_end.py::test_a_failed_history_bootstrap_faults_the_symbol_and_never_escapes`
     line 455 pins the OLD R4 string exactly: asserts
     `history_bootstrap_failed:TimeoutError`, now
     `history_bootstrap_failed:TimeoutError:kline page deadline` — i.e. the
     exact string MISSION R4 mandates. NOT edited here (out of WP2 file scope;
     MISSION R7 assigns deliberate test updates to WP4).
  2. `tests/test_bybit_scan_schedule.py::test_manifest_rows_and_correlation_pairs_are_indexed_once_per_read`
     line 408 reads `CRYPTO_PO3_Codex Include/BybitBridge.mqh` (MQL file,
     another worker) and pins the pre-R1 call
     `JsonGetArray(m_manifest, "symbols", ...)`. WP1 landed
     `JsonGetArrayStrict` in that file at 02:52 (after my 106-passed baseline,
     before this run). MISSION R7 explicitly lists this line as a deliberate
     WP4 update. Unrelated to WP2's Python edits.

## Broader bybit subset (conftest regression check)

All 12 Python-side bybit test files + orphan test: **339 passed, 2 failed** —
the same two failures above; nothing else broke.
The two MQL-source contract test files were excluded: they contain no reference
to `stale_after`, `market_clock`, `startup_banner`, `on_kline`, or `_healthy`
(verified by grep) and are MQL/WP1-coupled.

## Config checks (temporary script, repo untouched)

```
OK default kline_stale_after_sec == 75
OK banner: bybit_market_clock_bounds ticker_quote_stale_after_sec=15 kline_stale_after_sec=75 basis=bybit_kline_push_cadence_1_60s
OK BYBIT_KLINE_STALE_AFTER_SEC=59 raises: BYBIT_KLINE_STALE_AFTER_SEC=below_minimum:60
OK override 90 accepted
OK bridge defaults: kline_stale_after_ms=75000, clamp-at-60000 works
```

(`BybitConfig.from_env({"EXECUTION_VENUE":"MT5"}, load_file=False).kline_stale_after_sec == 75`;
`BYBIT_KLINE_STALE_AFTER_SEC=59` → `ValueError ... below_minimum:60`; banner
contains both required fragments.)

## Behavior proofs (temporary scripts against live repo code, tmp dirs only)

R2/R3 (`wp2_behavior_check.py`, fake clock, offline bridge):

```
OK R2: equal-ts rollover (confirmed prior -> successor) accepted, fault cleared
OK R2: equal ts with unconfirmed prior rejected as out_of_order_kline
OK R2: exact duplicate still duplicate_kline
OK R2: older bar still out_of_order_kline
OK R3: kline ~50 s old with fresh ticker/quote is healthy
OK R3: kline 80 s old is unhealthy
OK R3: ticker 16 s old is unhealthy (price bound unchanged)
```

(The "equal ts without confirmed prior" case must use a same-minute re-publish:
a future-minute bar under the same ts is caught earlier by the pre-existing
`invalid_kline_timestamp` boundary, which was left unchanged.)

R4 (`wp2_r4_check.py`, real `_bootstrap_symbol`):

```
OK R4: insufficient_history -> WARNING + history_bootstrap_excluded:insufficient_history:3<180000
OK R4: transport failure -> ERROR + history_bootstrap_failed:TimeoutError:kline page deadline
OK R4: empty message stays informative -> history_bootstrap_failed:RuntimeError:RuntimeError
```

## Uncertainties / notes for supervisor

- The two focused-suite failures are the WP1-concurrent MQL pin and the
  intentional R4 format change; WP4 (R7) must update
  `test_bybit_scan_schedule.py:408` and `test_bybit_spot_end_to_end.py:455`
  (and re-falsify against pre-fix code).
- MISSION R7 should also add the formal pytest versions of the behavior proofs
  above (rollover acceptance, per-clock bounds, bootstrap log classification);
  the scripts here validate the fix but were deliberately not committed to
  `tests/` (file scope).
- `git diff --stat` on the five files shows ~1.9k insertions because the
  working tree was already heavily dirty from earlier missions; the edits above
  are the only WP2 changes and each edit site was re-read post-edit to confirm.
- Timing: whole verification well under budget; no service or network touched.
