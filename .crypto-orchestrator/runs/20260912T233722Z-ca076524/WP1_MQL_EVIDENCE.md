# WP1 MQL evidence — run 20260912T233722Z-ca076524 (ExchangeMode Offline)

Worker: WP1 (Implementation, opencode-go/qwen3.8-flash). No exchange calls, no
terminal start, no git commit/push. Python tests untouched (owned by another
worker). Baseline before editing: repo and deployed copies of all three MQL
files were SHA256-identical, and the deployed EA `.mq5` remains identical to
the repo copy (unchanged, verified below).

## Deliverable 1 — `CRYPTO_PO3_Codex Include/JsonLite.mqh`

Inserted verbatim (spec whitespace preserved) immediately after the closing
brace of `JsonGetNumberStrict` (was line 495) and before `JsonGetObjectStrict`:

- `bool JsonDecodeNumberText(const string token, double &out)` — validates a
  numeric text token (optional sign, digits, single dot before any exponent,
  optional `e/E[+-]`), then `StringToDouble` + `MathIsValidNumber`.
- `bool JsonGetNumberEncoded(const string json, const string key, double &out)` —
  first match at ANY depth via `_JsonLocateKeyValue`, accepts quoted or literal
  number. Added per spec; not yet called from `BybitBridge.mqh` (reserved for
  row objects). MQL5 emits no warning for unused free functions; full-tree
  compile is clean.
- `bool JsonGetNumberEncodedStrict(const string json, const string key, double &out)` —
  top-level, exactly-once via `_JsonLocateTopLevelKeyValue`, accepts quoted or
  literal number, enforces `,`/`}`/`]` terminator after the value.

`JsonGetNumber` and `JsonGetNumberStrict` are byte-unchanged: the provider/AI
path keeps its fail-closed literal-number requirement.

## Deliverable 2 — `CRYPTO_PO3_Codex Include/BybitBridge.mqh`

### 2a `_ReadManifest`
- Contract block replaced with `JsonGetStringStrict` reads of `schema_version`,
  `venue`, `category` (same `bybit_manifest_contract_mismatch` reason), fixing
  the correlation-shadowing bug: with Python `sort_keys=True` the nested
  `correlation.schema_version` serialized first and beat the top-level key.
- `generated_at_ms`: `JsonGetNumberStrict` into `double generated_value`,
  `long generated = 0` on failure → the existing `_FreshTimestamp` check then
  fails with `bybit_manifest_stale_or_clock_invalid`.
- New gate `if(JsonTopLevelKeyCount(json, "symbols") != 1)` →
  `bybit_manifest_symbols_missing` (fails on absent AND duplicated top-level
  keys before any indexing).
- `service_instance_id`: `JsonGetStringStrict(...)` + non-empty check, same
  `bybit_service_instance_missing` reason.
- `m_generation = JsonGetNumberStrict(json, "generation", generation_value) ? (long)generation_value : 0;`
- `m_generated_at_ms = generated;` and the reuse condition at the top of the
  method (`m_manifest_loaded && InpBybitManifestReuseMs > 0 && ...
  _FreshTimestamp(m_generated_at_ms, InpBybitManifestMaxAgeSec)`) are untouched
  (test-pinned; `test_bybit_scan_schedule.py:423-424` still matches).

### 2b `_IndexManifestItems`
`string rows = "[]"; if(!JsonGetArrayStrict(m_manifest, "symbols", rows)) rows = "[]";
int count = JsonArrayObjects(rows, m_manifest_items);` — the manifest's own
`generated_at_ms`/`symbols` gate (2a) means the fallback `"[]"` only occurs for
a well-formed single top-level `symbols` key. Per-row `JsonGetString(...,
"mt5_symbol", ...)` left as-is (flat row objects, no shadowing).

### 2c `_EnsurePairIndex`
`correlation` now via `JsonGetObjectStrict(m_manifest, "correlation", ...)`;
inner `pairs` via `JsonGetArrayStrict(corr_matrix, "pairs", rows)`; row `a`/`b`
reads unchanged.

### 2d `CorrelationPolicy`
Replaced the non-strict enabled/matrix/fault/threshold/min_samples chain with
the spec block: `JsonGetBoolStrict(policy, "enabled", ...)` (defaults to false
when the key is contract-invalid → disabled verdict), `JsonGetObjectStrict` on
the matrix, `JsonGetStringStrict` for the matrix `schema_version`, fault read
with `allow_empty=true`, and strict `threshold` (string) + `min_samples`
(literal number) reads whose absence yields
`bybit_correlation_policy_values_invalid` before the unchanged range check.
The existing `correlation_policy` object read (already strict) and the
`enabled = true; return true;` tail are unchanged. The pre-existing
"Past this point the operator has asked..." comment was kept and moved to head
the matrix validation; four short R8 rationale comments were added at call
sites (comment-only additions outside the verbatim blocks).

### 2e R8 encoded-reader call sites (Python string-encoded Decimals)
- `_EnsureCustomSymbol`: `tick_size`, `qty_step`, `min_qty`, `max_limit_qty`,
  `min_notional` → `JsonGetNumberEncodedStrict(item, ...)` accumulated in
  `meta_ok`; decode failure joins the existing
  `bybit_symbol_metadata_incomplete` verdict (all `&&` operands kept ordered
  so every read executes — no short-circuit skips).
- `_ApplyLive`: `bid`, `ask`, `last` → `JsonGetNumberEncodedStrict(json, ...)`,
  failure joins `live_market_prices_or_boundary_invalid`; bar
  `open/high/low/close/volume` and `item.qty_step` →
  `JsonGetNumberEncodedStrict`, failure joins `live_market_bar_invalid`.
  Intentional strictness note: previously an ABSENT `volume` decoded to 0.0 and
  published a zero-volume bar; now it is refused. Quoted (the real artifact
  case) now decodes correctly.
- `CostModel`: `taker_fee_rate` (item), `exit_slippage_multiplier`,
  `max_total_cost_r` (manifest) → `JsonGetNumberEncodedStrict` inside the
  existing fields chain; `estimated_slippage_rate` →
  `if(!JsonGetNumberEncodedStrict(item, "estimated_slippage_rate", slip)) slip = -1.0;`
  preserving the historical sentinel → `bybit_cost_model_values_out_of_range`.
- `VolumeContext`: `relative_volume`, `volume_acceleration`,
  `abnormal_volume_score`, `turnover_24h` → `JsonGetNumberEncodedStrict(item,
  ...)`, all executed, and `return false` with outputs zeroed unless ALL
  succeed (state stays `UNAVAILABLE`; never publish a missing number as a
  measured zero).
- Left unchanged (genuine literal JSON numbers / strings, per mission):
  `last_event_ms`, `last_ticker_ms`, `last_quote_ms`, `bar.start_ms`,
  `history_generation`, `samples`, `generated_at_ms`/`generation` in
  `execution_venue.json` (`ValidateVenueSelection`), the row-object
  `JsonGetString` reads, `strategy_managed_qty`, `correlation`
  (string+StringToDouble), `state`.

### 2f R3-EA clock split (`_ApplyLive`)
`long freshest_safe = MathMin(...)` removed; the spec block installed:
`event_ms` bounded by `InpBybitKlineMaxAgeSec` (reason
`live_market_kline_stale_or_clock_invalid`), `ticker_ms`/`quote_ms` each
bounded by `InpBybitManifestMaxAgeSec` (reason
`live_market_data_stale_or_clock_invalid` kept). The out-of-order guard, the
`now_ms - start_ms > 120000` live-bar boundary check and skew checks are
unchanged.

## Deliverable 3 — `CRYPTO_PO3_Codex Include/Config.mqh`
Added in the Bybit inputs block directly after `InpBybitManifestMaxAgeSec`
(line 205), verbatim per spec including the two comment lines:
`input int   InpBybitKlineMaxAgeSec = 75;`

### `.set` / preset parity finding
- Repo search for Bybit demo presets enumerating Bybit inputs: NONE in the
  repository (all repo `.set`/`.ini` hits are MT5/GOLD/scalp artifacts or
  validation copies; none contain `InpBybit*`).
- Deployed terminal preset FOUND: `MQL5\Profiles\Presets\Bybit_Spot_Demo.set`
  (terminal `0148BD5691B65B0F2157627A4231F3DE`), which enumerates 9
  `InpBybit*` inputs. Per mission instruction, inserted
  `InpBybitKlineMaxAgeSec=75` directly after `InpBybitManifestMaxAgeSec=10`
  (file is ANSI with CRLF; both preserved — verified post-edit).
- Python test search for preset/Config parity assertions: none. Tests read
  Config.mqh inputs by regex for existence/default
  (`test_bybit_scan_schedule.py::_config_int`,
  `test_bybit_mql_part2_contract.py:53-64`) but nothing enumerates `.set`
  presets against Config.
- Test-integrity note for the supervisor (tests NOT touched here):
  `python/tests/test_bybit_mql_contract.py:64` pins the now-intentionally-
  removed `long freshest_safe = MathMin(...)` line and will fail until the
  test-owner worker updates it for the R3 split; line 63's
  `last_quote_ms`/`JsonGetNumber` pin still matches.

## Deliverable 4 — deploy, compile, integrity

Deployment: copied the three changed files byte-identically to
`...\Terminal\0148BD5691B65B0F2157627A4231F3DE\MQL5\Include\CRYPTO_PO3_Codex\`.
`PO3_AIGate_ScannerEA.mq5` unchanged → not copied (hash-equal anyway).

Compile (FxPro metaeditor64, deployed EA):
- Command: `& "C:\Program Files\FxPro - MetaTrader 5\metaeditor64.exe" /compile:"...\MQL5\Experts\CRYPTO_PO3_Codex\PO3_AIGate_ScannerEA.mq5" /log:"...\WP1_compile_PO3_AIGate_ScannerEA.log"` (Start-Process -Wait; process exit captured; exit code 1 is MetaEditor's usual "compiled with output" convention — the result line is authoritative).
- Log: `.crypto-orchestrator\runs\20260912T233722Z-ca076524\WP1_compile_PO3_AIGate_ScannerEA.log`
  (UTF-16, read with FileShare ReadWrite).
- Result line: `Result: 0 errors, 0 warnings, 130175 ms elapsed, cpu='X64 Regular'`
- The compile pulled in the full include tree (Config, BybitBridge, JsonLite,
  TradeEngine, AIGateBridge, StateStore, PenaltyWatcher, ...) → whole-tree
  clean, 0/0.

### SHA256 repo vs deployed (post-deploy)
| file | SHA256 (both sides) | equal |
|---|---|---|
| `BybitBridge.mqh` | `A8189AE02524708E48F2D4FB7E3B327BFB77FE532799C74A479E75D099856D7D` | True |
| `JsonLite.mqh` | `A76C79B20804B6C848ED4140AE439367D08552CE545A12F9A0203A2DC4B8AC60` | True |
| `Config.mqh` | `E7AC956B22E61E3BD1B1964806AEEF4A4AF7D00FD9B7852E1434DDE71243BE81` | True |
| `Experts\PO3_AIGate_ScannerEA.mq5` (unchanged) | `64E4CEA6F7C1298126DA5F6EA7FD0E5D2743E6A2CB8A6420520DC3A7C37D0AC6` | True |

### `.ex5` mtime vs deployed `.mqh` mtimes
`PO3_AIGate_ScannerEA.ex5` — 2026-09-13T03:01:48.43+03:00.
Newer than ALL 16 deployed `.mqh` in `Include\CRYPTO_PO3_Codex\`
(count of `.mqh` newer than `.ex5`: 0). Closest three (the files changed here):
BybitBridge.mqh 02:58:06, Config.mqh 02:53:33, JsonLite.mqh 02:50:29 —
all older than the freshly built `.ex5`.

## Uncertainties / deviations
1. Runtime behavior was NOT exercised (Offline; no terminal start). The
   string-encoded-artifact decode path is proven by static contract only; the
   compile is clean and the helpers accept literal numbers too, so valid
   literal-number artifacts remain readable.
2. The string-encoded-Decimal claim for deployed
   `active_universe.json`/`<SYM>.live.json` is taken from the supervisor's
   verified finding (re-reading live artifacts was out of scope).
3. Small intentional strictness deviation in `_ApplyLive` bar handling: an
   absent (not merely quoted) `volume`/`qty_step`/OHLC now fails closed with
   `live_market_bar_invalid` where the old code published a zero-volume bar.
   Direction is fail-closed, never more permissive.
4. Comment-only additions beyond the verbatim spec blocks: four short
   R8-rationale comments plus relocation of the existing "Past this point..."
   comment inside `CorrelationPolicy`. No code outside the spec's listed
   functions/inputs changed.
5. `test_bybit_mql_contract.py:64` pins the removed `freshest_safe` line —
   expected red until the test-owning worker applies the R3 update (called out
   above, not fixed here).
