# SUPERVISOR REPORT — run 20260912T233722Z-ca076524

- **Run:** `20260912T233722Z-ca076524`
- **Front-end:** Claude (architect / final judge; owns live runtime verification)
- **Tier / mode:** Deep / **ExchangeMode Offline**
- **Targets:** 180 min wall clock, ≤12 material model invocations
- **Verdict:** **COMPLETE_WITH_EXPLICIT_UNVERIFIED_ITEM**

## 1. Baseline

- Commit `a61feec2a46571213b5f9961d90d656c6a4eca19`, branch `main`.
- Working tree dirty at start (124 entries in `BASELINE_STATUS.txt`): deleted `MT5_PO3_Codex*` folders, many pre-existing Part-2 Python modifications, untracked `CRYPTO_PO3_Codex Include/Experts`, `.crypto-orchestrator/`, `tools/`. Only mission files were touched; unrelated changes preserved.

## 2. Models actually used, by role

| Role | Model |
|---|---|
| Deep supervisor | `opencode-go/deepseek-v4.1-flash` |
| WP1 MQL worker | `opencode-go/qwen3.8-flash` |
| WP2 Python worker | `opencode-go/qwen3.8-flash` |
| WP4 test/debug worker | `opencode-go/qwen3.8-flash` |
| WP1b repair worker | `opencode-go/qwen3.8-flash` |
| Logic reviewer | `opencode-go/minimax-m3` |
| Adversarial reviewer | `opencode-go/deepseek-v4.1-flash` |

Material invocations: **7** (≤12). One bounded repair loop after review; no repeated same-approach failures.

## 3. Requirement status

### R1 — manifest reads are top-level only (DONE_VERIFIED)

`BybitBridge.mqh`:
- `_ReadManifest` reads `schema_version`/`venue`/`category`/`service_instance_id` with `JsonGetStringStrict`, `generated_at_ms`/`generation` with `JsonGetNumberStrict`, and requires `JsonTopLevelKeyCount(json,"symbols")==1` (new reason `bybit_manifest_symbols_missing`). The manifest-reuse/age path is unchanged.
- `_IndexManifestItems` uses `JsonGetArrayStrict(m_manifest,"symbols",rows)` then `JsonArrayObjects`.
- `_EnsurePairIndex` uses `JsonGetObjectStrict(m_manifest,"correlation",…)` + `JsonGetArrayStrict(corr,"pairs",…)`.
- `CorrelationPolicy` reads `enabled`/`threshold`/`min_samples` strictly and the matrix `schema_version`/`fault` strictly.
- Audit: the live file's only nested object is `bar` and no top-level key collides with a `bar` key; `execution_venue.json` is flat; manifest row objects are flat. No further shadowing exists, so no other reader was changed for shadowing reasons.
- Python `sort_keys=True` was **not** changed. The shadowing is reproduced permanently by `test_bybit_spot_io.py::test_sort_keys_writes_nested_duplicate_keys_before_the_top_level_ones`.

### R2 — minute-rollover kline accepted (DONE_VERIFIED)

`market_data.py::on_kline`: an equal `event_ms` is accepted **only** when `prior is not None and prior.confirmed and bar.start_ms == prior.start_ms + 60_000`; exact duplicates stay `duplicate_kline`; older bars and all other equal-ts cases stay `out_of_order_kline`. Reproduces the two same-`ts` Bybit messages (closing bar + new bar) without admitting replayed/out-of-order data. Tests in `test_bybit_spot_universe_market.py`.

### R3 — kline clock gets its own documented bound (DONE_VERIFIED)

- Python: `kline_stale_after_sec` (`BYBIT_KLINE_STALE_AFTER_SEC`, default 75, minimum 60) in `config.py`, passed by `service.py` to `MarketDataBridge`; `_healthy` checks `last_event_ms` against `kline_stale_after_ms` and ticker/quote against the unchanged `stale_after_ms` (15 s). Banner line `bybit_market_clock_bounds …`; env example updated.
- EA: `InpBybitKlineMaxAgeSec = 75` in `Config.mqh`; `_ApplyLive` uses it for `event_ms` (`live_market_kline_stale_or_clock_invalid`) and keeps `InpBybitManifestMaxAgeSec` for ticker/quote (`live_market_data_stale_or_clock_invalid`). The 120 s live-bar boundary and the out-of-order cache guard are unchanged.
- Price freshness is **not** relaxed: pinned by `test_ticker_and_quote_keep_the_unrelaxed_fifteen_second_bound` (16 s ticker/quote fails while a 50 s kline passes).

### R4 — bootstrap failures diagnosable (DONE_VERIFIED)

`service.py::_bootstrap_symbol`: `insufficient_history:*` → fault `history_bootstrap_excluded:<msg>` + **WARNING** `history_bootstrap_excluded symbol=… reason=…`; any other exception → fault `history_bootstrap_failed:<Type>:<message>` + **ERROR** carrying the message. The 180000-bar requirement, the exclusion semantics and the `ServiceStopping` path are unchanged; no consumer parsed the old fault literal.

### R5 — acknowledgement loss (DONE_VERIFIED, read-only)

**Finding (file:line).** The only `DELETE` on `acknowledged_orphans` anywhere is `python/bybit_spot/state.py:328` inside `BybitStateStore.forget_orphan` (`state.py:324-333`). Its only production caller is `python/bybit_spot/orphans.py:247` in `cmd_forget` (`orphans.py:242-251`), exposed only through the operator CLI `python -m bybit_spot.orphans forget` (`orphans.py:282-299`). `main()` resolves the **deployed** state DB through `BybitConfig.from_env()` (`orphans.py:289`) → `po3_env.load_dotenv` reading `python/.env` (`config.py:502`, `po3_env.py:189-212`).

**Can a test/probe reach it?** No test constructs a non-temp `BybitStateStore` (all use `tmp_path`) and no test calls a bare `BybitConfig.from_env()`. The mission-b probes that call `from_env()` (`penalty_demo_e2e.py:186-215`, `wpf_demo_e2e.py:200-215`) override `COMMON_FILES_DIR`/`BYBIT_STATE_DB` to probe-local dirs and guard with `_inside_run_dir`; `retry_identity_probe.py` is REST-only. `write_penalty_reports.py:89-91` records that deployed acknowledgement rows were written by earlier probes and names `forget` as the undo.

**Isolation fix applied.** `python/tests/conftest.py` now neutralizes `bybit_spot.config.load_dotenv`, pins `COMMON_FILES_DIR`/`BYBIT_STATE_DB` to a per-test temp dir, and refuses any `BybitStateStore` path outside the system temp root. `test_orphan_acknowledgement.py` adds AST guards pinning the single DELETE site, the single caller, and that no test module reaches the forget entry point.

**Not determinable.** The exact invoker of the historical deployed-DB `forget` (00:12–00:41) is not recoverable from repo evidence; the evidence is consistent with an operator CLI act, but the actor is unknown.

### R6 — build/deploy integrity (DONE_VERIFIED)

- Repo↔deployed SHA256 equal for `BybitBridge.mqh` (`A8189AE0…`), `JsonLite.mqh` (`A98BE232…`), `Config.mqh` (`E7AC956B…`).
- Deployed EA compiled with `C:\Program Files\FxPro - MetaTrader 5\metaeditor64.exe`: **`Result: 0 errors, 0 warnings`** (`WP1b_compile.log`).
- `.ex5` mtime `2026-09-13 04:31:22`; **0** deployed `.mqh` newer.
- Deployed `Bybit_Spot_Demo.set` gained `InpBybitKlineMaxAgeSec=75`. `C:\Program Files\MetaTrader 5\` was never used.

### R7 — tests (DONE_VERIFIED)

Full suite from `python/` with `python\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`:

| Stage | Result |
|---|---|
| pre-WP4 (5 deliberate pins) | 1485 passed / **5 failed** / 12 skipped |
| after WP4 | 1510 passed / 12 skipped / 604 subtests / 0 failed |
| after WP1b repair (final, supervisor-reproduced) | **1511 passed / 12 skipped / 604 subtests / 0 failed** |

New coverage: serialized-manifest nested-duplicate ordering; MQL strict/encoded source contracts; `on_kline` rollover accept/duplicate/older/no-shape; per-clock health (50 s kline healthy, 80 s unhealthy, 16 s ticker/quote unhealthy); bootstrap WARNING-vs-ERROR and message; R5 isolation. Falsification matrix in `WP4_TESTS_EVIDENCE.md`.

### R8 — discovered blocker, supervisor-authorized (DONE_VERIFIED)

The deployed `active_universe.json`/`<SYM>.live.json` encode every Decimal as a JSON string (`"tick_size":"0.01"`, `"bid":"125.45"`, `"exit_slippage_multiplier":"1.5"`), while `JsonGetNumber`/`JsonGetNumberStrict` accept only literal JSON numbers. `_EnsureCustomSymbol`, `_ApplyLive`, `CostModel` and `VolumeContext` therefore fail closed on **valid** artifacts, so the EA would still scan 0 symbols after R1. Fix (consumer side, producer contract unchanged): `JsonDecodeNumberText` + `JsonGetNumberEncoded`/`JsonGetNumberEncodedStrict`, used only for Python file-bus Decimals. `JsonGetNumber`/`JsonGetNumberStrict` are byte-unchanged, so provider/AI documents still reject a quoted number. Review F1 (malformed exponent tokens accepted) was fixed and re-verified.

## 4. Work-package ledger

| WP | Owner | Result | Evidence |
|---|---|---|---|
| WP1 | qwen3.8-flash | MQL R1 + R3-EA + R8, deploy/compile/hash | `WP1_MQL_EVIDENCE.md` |
| WP2 | qwen3.8-flash | Python R2 + R3-Py + R4 + isolation | `WP2_PYTHON_EVIDENCE.md` |
| WP3 | supervisor (read-only) | R5 finding + isolation | §3 R5 |
| WP4 | qwen3.8-flash test/debug | pins + 20 new tests + falsification + suite | `WP4_TESTS_EVIDENCE.md` |
| WP1b | qwen3.8-flash | reviewer F1 fix + state-DB isolation + re-deploy | `WP1b_REPAIR_EVIDENCE.md` |
| WP5 | minimax-m3 + deepseek-v4.1-flash | two independent reviews | §6 |

## 5. Changed files and rationale

- `CRYPTO_PO3_Codex Include/JsonLite.mqh` — encoded number readers; exponent requires a digit. Provider readers untouched.
- `CRYPTO_PO3_Codex Include/BybitBridge.mqh` — strict top-level manifest reads; encoded readers for Python Decimals; per-clock `_ApplyLive`.
- `CRYPTO_PO3_Codex Include/Config.mqh` — `InpBybitKlineMaxAgeSec = 75`.
- `python/bybit_spot/market_data.py`, `config.py`, `service.py`, `bybit_spot_env.example` — R2/R3-Py/R4.
- `python/tests/conftest.py` + 7 test files — R7/R5.
- Deployed terminal: the three `.mqh`, the compiled `.ex5`, and `Bybit_Spot_Demo.set`.

Production-hash restoration proof: `market_data.py 77BBDEA3…`, `service.py 491A94F4…`, `io.py D40211FA…` unchanged after all temporary falsification reverts; final suite is the end-to-end restoration proof.

## 6. Independent reviewer findings and closure

**Logic (MiniMax M3) — `PASS_WITH_FINDINGS`.**
- F1 LOW: `JsonDecodeNumberText` accepted `"1e"`/`"1.0e"`/`"1e+"` (StringToDouble partial parse). **FIXED** in WP1b (digit required after the exponent), source pin added, JsonLite re-deployed, EA recompiled 0/0.
- F2 MEDIUM (out of R2 scope): MQL `_ApplyLive` imports a bar only when `event_ms` strictly increases, so the Python-accepted equal-ts rollover successor is not written into MT5 rates until the next push. Pre-existing guard; R2 forbade other ordering changes. Recorded as residual.

**Adversarial (DeepSeek V4.1 Flash) — `ACCEPT_WITH_CAVEATS`.**
- A1 HIGH: the deployed manifest has `allow_new_entries=false` on **29/29** rows (`block_reason=orphan_orders`), so `LoadScanSnapshot` still yields 0 symbols regardless of the code fix. Out of code scope (operator authority). This is the gating item for the front-end acceptance.
- A2 HIGH: manifest stale at review / no evident publisher; no post-fix EA runtime evidence — expected, front-end owns live verification.
- A3 MEDIUM: Python/MQL rollover alignment gap (same as F2).
- A4 MEDIUM: no behavioral MQL test (Offline); static contracts + compile only.
- A5 LOW: same-ts chains of ≥3 confirmed +60 s bars are admissible under the literal R2 rule.
- A6 LOW: `.5`/`"+.5"` still accepted (valid for StringToDouble); malformed exponents fixed.
- A7 LOW: the ordering test is a producer test (R7-mandated).
- A8 LOW: three pre-existing tests resolve the deployed BUS path read-only; the state DB is now guarded and cannot be opened by tests.

Adversarial independently confirmed: deploy hashes, `.ex5` freshness, the `0 errors, 0 warnings` log line, the byte-identity of `JsonGetNumber`/`JsonGetNumberStrict` vs the HEAD lineage, that all encoded-helper call sites are in `BybitBridge.mqh`, and the full-suite counts.

## 7. Budget / time

- Wall clock ≈ 115 min (target 180).
- Material invocations: 7 (target ≤12).
- One bounded repair loop after review.

## 8. Live / demo action audit

ExchangeMode **Offline**. No authenticated exchange call; no order/cancel/amend; no Demo/Testnet/mainnet mutation. No `bybit_spot.service` / `ai_gate.py` / MT5 terminal start/stop/restart; no EA attach/detach. No orphan `acknowledge|acknowledge-current|forget`; the deployed state DB was never opened for writing. Only read-only inspection of deployed artifacts/logs and a `metaeditor64` compile. No secret value read or printed.

## 9. Unresolved uncertainty

1. Live acceptance (`symbols>0`, no errors) is the front-end's runtime verification; not executed here.
2. The deployed manifest currently blocks new entries (`orphan_orders`, `allow_new_entries=false` 29/29) — an operator act outside scope.
3. The manifest was stale at review; the service must be republishing for a meaningful runtime check.
4. MQL `_ApplyLive` skips the rollover minute's bar until the next push (pre-existing strict `>` guard).
5. MQL reader behavior is proven by static contracts + clean compile, not by running the EA (Offline).
6. The historical `forget` invoker is not determinable from repo evidence.
7. `JsonDecodeNumberText` still accepts `.5`/`+.5`; malformed exponent tokens are now rejected.

## 10. Verdict

**COMPLETE_WITH_EXPLICIT_UNVERIFIED_ITEM.** R1–R7 and the supervisor-authorized R8 are implemented, independently reviewed, deployed and hash/compile-verified; the full Python suite is 1511 passed / 0 failed. The single explicit unverified item is the mission's live acceptance (EA scan `symbols>0`), which the mission assigns to the front-end and which is additionally gated by the deployed operator orphan block outside this run's authorized scope.
