# Mission: validated kline cache is rejected on every service start

## Symptom (front-end evidence, 2026-09-13 — do not rediscover)

`python -m bybit_spot.service` starts, then for EVERY active symbol logs
`kline_cache_invalid symbol=<SYM> reason=cache_overlap_mismatch cached_bars=180000 action=full_fetch`
(20 of 20 at the 00:59 start, 3 of 3 so far at the 04:42 start) and re-downloads
180000 M1 bars per symbol (`history_bootstrap_complete ... origin=rest_full rest_pages=180
elapsed_ms=213186`). With 29 symbols at concurrency 4 this keeps `history_ready=false` for
~25 minutes after every restart and produces storms of
`[kline_page_retry] ... BybitDeadlineExceeded` / `[execution_failure] ... TRANSPORT_TIMEOUT`.
The EA cannot scan a symbol until its history is ready.

The cache is `PO3_AI_BUS\bybit\market\<SYM>.history.csv`
(`C:\Users\amroe\AppData\Roaming\MetaQuotes\Terminal\Common\Files\PO3_AI_BUS\bybit\market\`).
Sample rows (AAVEUSDT, written 02:26:01 local):
```
1778455560,102.11,102.2,102.11,102.18,2071025,207.1025,21151.959949
1789255500,125.4,125.49,125.4,125.49,66984,6.6984,840.514306
```
The check that fires is `python/bybit_spot/market_data.py::fetch_m1_delta`
(lines ~181-245): `cached_by_start.get(start) != bar` over the REST overlap, or a traded
cached minute missing from REST. A cache that always fails this check is never used, so
the delta path is dead code in production.

## Requirements

- **R1 — root cause, with proof.** Determine exactly which field(s)/minute(s) differ
  between the cached `Kline` (as loaded from the CSV by the cache loader) and the REST
  `Kline` (`parse_rest_kline`) in the overlap. Suggested method: load the deployed
  `AAVEUSDT.history.csv` READ-ONLY (copy it to a temp dir first), fetch the matching
  overlap from Bybit PUBLIC `GET https://api.bybit.com/v5/market/kline?category=spot&symbol=AAVEUSDT&interval=1&limit=1000`
  (unauthenticated, read-only; Offline mode permits public market data), parse both
  through the production functions and diff them field by field. Candidates to test,
  not assume: `confirmed` flag, volume/turnover scaling or precision in the CSV writer
  vs reader, the forming-minute handling (only the newest cached bar is dropped — a
  bar written by the live WebSocket path before its minute closed may sit deeper in the
  tail), Bybit revising the last minutes, timestamp units. Record the exact diff in the
  evidence file.
- **R2 — fix the root cause, not the check.** The overlap must still prove identity:
  a genuinely different cached bar must still raise `HistoryCacheInvalid` and force a
  full fetch. Do not loosen equality to "close enough" unless the evidence proves a
  lossless representation difference (then compare the canonical representation), and
  do not skip the overlap. If unconfirmed/forming bars can reach the cache, fix where
  they are written or trimmed, not by ignoring mismatches.
- **R3 — regression tests** in `python/tests/` reproducing the production mismatch shape
  from R1 (fails before the fix, passes after), plus: a real content mismatch still
  invalidates; a cache written by the production writer and re-read by the production
  reader round-trips equal to the REST-parsed bars. Falsify against the pre-fix code.
  Run the FULL suite from `python/` (`.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`);
  baseline is 1511 passed / 12 skipped / 0 failed.
- **R4 — no semantic drift.** 180000-bar requirement, contiguity normalization, history
  CSV schema consumed by the EA (`BybitBridge.mqh` imports these CSVs — if the CSV
  format must change, STOP and escalate; MQL is out of scope this run), kline ordering
  and health rules from the previous run all unchanged.

## Work packages

1. **WP1 reproduce (R1)** — worker produces the field-level diff with evidence.
2. **WP2 fix + tests (R2, R3)**.
3. **WP3 review (R2, R4)** — one logic reviewer: identity proof preserved, no CSV
   contract change, test integrity.

## Constraints

- ExchangeMode Offline. Only unauthenticated public GET market-data requests; no
  authenticated call, no demo mutation, no secrets read or printed.
- Do NOT start/stop/restart `bybit_spot.service`, `ai_gate.py`, the MT5 terminal or the
  Strategy Tester; do not edit, copy or compile any MQL file (a user backtest is running).
- Never write to anything under `PO3_AI_BUS` (history CSVs, state DB, manifests); work on
  temp copies only. Never run `bybit_spot.orphans` write commands.
- Working tree is heavily dirty with unrelated changes; touch only files this mission
  needs; never revert others.
- Supervisor report must satisfy `.crypto-orchestrator/policy/supervisor-report.schema.json`
  (the previous run's report failed validation for missing `diff_audit`, `reviews`,
  `budget`, `live_action_audit` (must be empty for Offline), `uncertainties`, and a
  non-empty `requirements` array with valid statuses). Validate it with
  `tools/crypto-orchestrator/validate-report.py` before finishing.
