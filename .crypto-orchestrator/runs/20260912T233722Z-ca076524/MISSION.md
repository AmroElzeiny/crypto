# Mission: the EA scans zero symbols — Bybit manifest read, kline health, observability

## Symptom (user report, 2026-09-13)

The Python AI gate prints no commands, the MT5 journal has no crypto history and the
Bybit spot service shows no activity: nothing is scanning the market. The user's
acceptance criterion is an EA scan with `symbols > 0` and no errors. Front-end (Claude)
performs the live runtime verification after this run; workers must not.

## Evidence already established by the front-end (do not rediscover)

1. EA journal `...\Terminal\0148BD5691B65B0F2157627A4231F3DE\MQL5\Logs\20260913.log`
   (UTF-16; open with FileShare ReadWrite):
   `00:40:47 [bybit_market_bridge] ready=false reason=bybit_manifest_contract_mismatch`
   -> `[scanner_universe] ... result=blocked` -> `scan started symbols=0`.
   The manifest on disk is valid: `schema_version=bybit_spot_active_universe_v2`,
   `venue=BYBIT`, `category=spot`, fresh `generated_at_ms`, 29 rows.
2. Root cause of (1): `python/bybit_spot/io.py::atomic_write_json` serializes with
   `sort_keys=True`, so the nested `"correlation"` object — which carries its own
   `generated_at_ms`, `schema_version`, `symbols` (array of strings), `fault`, `pairs` —
   is written BEFORE the same-named top-level keys. `JsonLite.mqh` non-strict
   `JsonGet*` return the FIRST match at ANY depth, so
   `BybitBridge.mqh::_ReadManifest` (lines ~146-174) reads the correlation block's
   schema/timestamp and fails `bybit_manifest_contract_mismatch`; and
   `_IndexManifestItems` (~493) reads `correlation.symbols` (strings) and indexes 0 items.
   `JsonLite.mqh` already has top-level-only, exactly-once readers:
   `JsonGetStringStrict(json,key,string &out,allow_empty=false)`, `JsonGetBoolStrict`,
   `JsonGetNumberStrict(json,key,double &out)`, `JsonGetObjectStrict`,
   `JsonGetArrayStrict`, `JsonTopLevelKeyCount` (via `_JsonLocateTopLevelKeyValue`).
3. Bybit kline cadence (official V5 docs): kline push frequency is "1-60s"; `ts` is the
   system generation time. Observed live: at every minute rollover Bybit sends TWO
   separate kline messages with the SAME `ts` — the closing bar (`confirm=true`) and
   then the new bar. `market_data.py::on_kline` (lines ~721-730) rejects the second as
   `out_of_order_kline` because `event_ms <= state.last_event_ms`; the fault persists
   until the next kline push (up to 60 s). Replay of captured frames confirmed it.
4. Kline clock bound contradicts the cadence: Python `_healthy` (~516-529) requires
   all three clocks within `stale_after_sec=15`; EA `_ApplyLive` (~406-416) requires
   `MathMin(event_ms, ticker_ms, quote_ms)` within `InpBybitManifestMaxAgeSec=10`.
   Measured 02:29 local: 24/29 `feed_healthy`; every unhealthy symbol had kline age
   18-49 s while ticker/quote ages were <= 4 s.
5. `history_bootstrap_failed symbol=KIIUSDT error=ValueError` repeats (9 ERROR lines
   since 00:00). `service.py::_bootstrap_symbol` logs only `type(exc).__name__`. The
   message is `insufficient_history:N<180000` (`market_data.py:146`): KIIUSDT listed
   2026-08-14 (~43k M1 bars) cannot meet `BYBIT_HISTORY_M1_BARS=180000`. The
   exclusion is correct; the reporting is not.
6. Orphan acknowledgements disappeared. Service log `00:12:15` shows
   `bybit_acknowledged_orphans_skipped count=16`; now `acknowledged_orphans` has 0 rows.
   Raw bytes of the deployed main DB still contain the acknowledged identities and
   reason text in freed pages; the WAL created at the 00:59:52 service restart
   contains none. Main DB mtime 00:41:10. So rows were committed, checkpointed and
   later DELETEd between 00:12:15 and 00:41:10 local. The only DELETE in code is
   `state.py::forget_orphan` (via `orphans.py forget`).

## Requirements

- **R1 — manifest reads are top-level only.** In `CRYPTO_PO3_Codex Include/BybitBridge.mqh`
  every manifest-level field (`schema_version`, `venue`, `category`, `generated_at_ms`,
  `service_instance_id`, `generation`, `symbols`, `correlation`, and the correlation
  block's own `schema_version`/`fault`/`pairs`) is read with the Strict readers, and
  `symbols` must occur exactly once at top level (new reason
  `bybit_manifest_symbols_missing`). Functions: `_ReadManifest`, `_IndexManifestItems`,
  `_EnsurePairIndex`, `CorrelationPolicy`. Audit every other non-strict read in the
  file against a document that has nested objects (live files, venue file) and fix any
  further shadowing; report the audit. Do NOT change Python key ordering to "fix" it.
  Prepared `_ReadManifest` head (adapt, keep reuse/ordering semantics pinned by
  `python/tests/test_bybit_scan_schedule.py` ~413-424):
  ```
  string schema = "", venue = "", category = "";
  if(!JsonGetStringStrict(json, "schema_version", schema) ||
     !JsonGetStringStrict(json, "venue", venue) ||
     !JsonGetStringStrict(json, "category", category) ||
     schema != BYBIT_UNIVERSE_MANIFEST_VERSION || venue != "BYBIT" || category != "spot"){
     reason = "bybit_manifest_contract_mismatch"; return false; }
  double generated_value = 0.0; long generated = 0;
  if(JsonGetNumberStrict(json, "generated_at_ms", generated_value)) generated = (long)generated_value;
  if(!_FreshTimestamp(generated, InpBybitManifestMaxAgeSec)){ reason = "bybit_manifest_stale_or_clock_invalid"; return false; }
  if(JsonTopLevelKeyCount(json, "symbols") != 1){ reason = "bybit_manifest_symbols_missing"; return false; }
  ```
  `_IndexManifestItems`: `string rows="[]"; if(!JsonGetArrayStrict(m_manifest,"symbols",rows)) rows="[]";`
- **R2 — minute-rollover kline accepted.** `market_data.py::on_kline` accepts an equal
  `event_ms` ONLY when the prior bar is confirmed and `bar.start_ms == prior.start_ms + 60_000`.
  Exact duplicates stay `duplicate_kline`; older bars / other equal-ts cases stay
  `out_of_order_kline`. No other ordering rule changes.
- **R3 — kline clock gets its own documented bound.** Python: new config
  `kline_stale_after_sec` (env `BYBIT_KLINE_STALE_AFTER_SEC`, default 75, minimum 60),
  passed from `service.py` to `MarketDataBridge`; `_healthy` checks `last_event_ms`
  against it and ticker/quote against `stale_after_sec` (unchanged 15). Update
  `bybit_spot_env.example` and the startup/config banner. EA: new input
  `InpBybitKlineMaxAgeSec = 75` in `Config.mqh` (Bybit inputs block ~204-221);
  `_ApplyLive` checks `event_ms` against it (new reason
  `live_market_kline_stale_or_clock_invalid`) and ticker/quote against
  `InpBybitManifestMaxAgeSec` (reason `live_market_data_stale_or_clock_invalid` kept).
  The live-bar boundary check (`now_ms - start_ms > 120000`) stays. If a Bybit demo
  `.set` preset enumerates Bybit inputs and a test asserts preset/Config parity, add the
  input there too. This corrects a bound that contradicts the provider's documented
  cadence; price freshness (ticker/quote) is NOT relaxed. Reviewers must confirm that.
- **R4 — bootstrap failures are diagnosable.** `history_bootstrap_failed` logs the
  exception message too; `insufficient_history` is logged at WARNING as a deterministic
  exclusion (e.g. `history_bootstrap_excluded ... reason=insufficient_history:N<M`), not
  ERROR. The 180000-bar requirement and the symbol's exclusion must not change. Fault
  string published to the live file may carry the reason.
- **R5 — acknowledgement loss explained (read-only) and made impossible from tests.**
  Using repo evidence only (tests, `.crypto-orchestrator/runs/*/probes/*.py`, scripts,
  transcripts dated 2026-09-12/13), determine what can call `forget_orphan` / delete
  from `acknowledged_orphans` on the DEPLOYED DB
  (`C:\Users\amroe\AppData\Roaming\MetaQuotes\Terminal\Common\Files\PO3_AI_BUS\bybit\state\bybit_spot.sqlite3`).
  If any test or probe can resolve the deployed bus/state path (e.g. by reading
  `python/.env`), fix the test isolation. Report the finding with file:line; if not
  determinable, say so.
- **R6 — build and deployment integrity.** Copy every changed MQL file to the deployed
  terminal: `C:\Users\amroe\AppData\Roaming\MetaQuotes\Terminal\0148BD5691B65B0F2157627A4231F3DE\MQL5\Include\CRYPTO_PO3_Codex\`
  (and `...\MQL5\Experts\CRYPTO_PO3_Codex\` if the .mq5 changes). Compile the deployed
  EA with `C:\Program Files\FxPro - MetaTrader 5\metaeditor64.exe`
  `/compile:"<deployed PO3_AIGate_ScannerEA.mq5>" /log:"<log>"` — 0 errors, 0 warnings
  (log is UTF-16). `.ex5` mtime newer than every deployed `.mqh`; repo and deployed
  hashes equal for every changed file. Never use `C:\Program Files\MetaTrader 5\`.
- **R7 — tests.** Update deliberately (and say why): `test_bybit_scan_schedule.py:409`
  (asserts the old `JsonArrayObjects(JsonGetArray(m_manifest, "symbols", "[]"), ...)`),
  `test_bybit_mql_contract.py:63-64` (pins the `quote_ms` / `freshest_safe` lines) if
  they change. Add: a Python test proving the serialized manifest places nested
  duplicate keys before top-level ones; MQL source assertions that the four manifest
  functions use Strict readers and never the non-strict ones on manifest keys; on_kline
  rollover tests (equal ts + confirmed prior + successor accepted; duplicate rejected;
  older rejected; equal ts without confirmed prior rejected); per-clock health tests
  (kline 50 s old + fresh quote/ticker healthy; kline 80 s old unhealthy; ticker 16 s
  old unhealthy); bootstrap log tests. Falsify each new test against the pre-fix code
  and record which fail. Run the FULL Python suite (`python/.venv/Scripts/python.exe
  -m pytest` from `python/`); report pass/skip/fail and pre-existing failures distinctly.

## Work packages

1. **WP1 (MQL, R1+R3-EA+R6)** — BybitBridge.mqh strict reads + audit; Config.mqh input;
   `_ApplyLive` split clocks; deploy copy; FxPro compile; hash/mtime proof.
2. **WP2 (Python, R2+R3-Py+R4)** — market_data.py, config.py, service.py,
   bybit_spot_env.example, logging.
3. **WP3 (R5, read-only investigation + test isolation fix if found).**
4. **WP4 (R7)** — tests, falsification, full suite.
5. **WP5 review** — logic reviewer (minimax-m3) + adversarial reviewer
   (deepseek-v4.1-flash): strict-read correctness, no fail-closed weakening beyond the
   documented kline cadence, rollover rule cannot admit out-of-order data, test
   integrity, Python/MQL/test synchronization.

## Constraints

- ExchangeMode Offline. No authenticated exchange call, no order/cancel, no Demo mutation.
- Do NOT start, stop or restart `bybit_spot.service`, `ai_gate.py` or the MT5 terminal,
  and do not attach/detach the EA. Front-end does runtime verification.
- Do NOT open the deployed state DB for writing; never run
  `bybit_spot.orphans acknowledge|acknowledge-current|forget`. Orphan acknowledgement is
  an operator-authority act.
- Never read or print secret values (`python/.env` keys: set/unset checks only).
- No trade forcing; no weakening of fail-closed behaviour other than R3's documented
  kline-cadence bound; no placeholders; no silent fallbacks.
- The working tree is heavily dirty with unrelated changes (including deleted
  `MT5_PO3_Codex*` folders). Touch only files this mission needs; never revert others.
- Product edits via edit tools, not shell redirection.
