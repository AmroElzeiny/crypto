# WP4 tests evidence — run 20260912T233722Z-ca076524 (ExchangeMode Offline)

Worker: WP4 (test/debug, opencode-go/qwen3.8-flash). No exchange calls, no service/
terminal start, no git mutations. Production code was NOT changed: every temporary
falsification revert was restored byte-exactly (SHA256 verified, see "Restoration
proof"). Test files are the only edits.

## Full-suite result (mission command)

`python\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` from `python/`:

- **1510 passed, 12 skipped, 604 subtests passed, 0 failed** — 103.68 s.
- Pre-WP4 baseline: 1485 passed, **5 failed**, 12 skipped, 604 subtests.
- Delta: +20 collected tests (1510 + 12 = 1522 vs 1485 + 5 + 12 = 1502), exactly the
  20 new tests below; the 5 deliberate pins now pass; **no new failure** and **no
  fallout from the conftest isolation strengthening**.
- Full output: `WP4_full_suite_after.txt` (this run directory).

## Test files changed (exact sites)

1. `python/tests/test_bybit_scan_schedule.py`
   - L402 `test_manifest_rows_and_correlation_pairs_are_indexed_once_per_read` (A1):
     replaced the pinned `JsonArrayObjects(JsonGetArray(m_manifest,"symbols","[]"), …)`
     with `_IndexManifestItems()` pins `'string rows = "[]";'`,
     `'if(!JsonGetArrayStrict(m_manifest, "symbols", rows)) rows = "[]";'`,
     `"JsonArrayObjects(rows, m_manifest_items)"`, plus `_EnsurePairIndex()` pins for
     `JsonGetObjectStrict(… "correlation" …)` / `JsonGetArrayStrict(… "pairs" …)`.
     Intent (index once per read; no positional re-walk) preserved and strengthened.
2. `python/tests/test_bybit_mql_contract.py`
   - L48–72 `test_quote_has_its_own_clock_across_the_bridge_contract` (A2): dropped the
     pin of the intentionally-removed `long freshest_safe = MathMin(...)` line; now
     asserts in `apply_live`: `_FreshTimestamp(event_ms, InpBybitKlineMaxAgeSec)`,
     `reason = "live_market_kline_stale_or_clock_invalid";`,
     `_FreshTimestamp(ticker_ms, InpBybitManifestMaxAgeSec)`,
     `_FreshTimestamp(quote_ms, InpBybitManifestMaxAgeSec)`, and
     `"freshest_safe" not in apply_live`. The `last_quote_ms`/`JsonGetNumber` pin stays.
3. `python/tests/test_bybit_mql_part2_contract.py`
   - L152 `test_volume_context_publishes_numbers_only_for_state_ok` (A3): pinned reader
     updated to the R8 form. NOTE: the brief's literal
     `'relative_volume = JsonGetNumberEncodedStrict'` does not exist in the WP1-fixed
     code (WP1 wrote `bool vol_ok = JsonGetNumberEncodedStrict(item, "relative_volume",
     relative_volume);` — see WP1 evidence §2e), so the test pins the real text
     `'JsonGetNumberEncodedStrict(item, "relative_volume"'` + absence of the old
     `'relative_volume = JsonGetNumber('` + the unchanged guard-precedes-first-number
     order. Intent preserved, not weakened.
   - L273 `test_disabled_correlation_policy_is_reported_as_disabled_not_as_a_fault` (A4):
     `body.index('JsonGetBoolStrict(policy, "enabled", policy_enabled)')` and
     `body.index('JsonGetStringStrict(corr_matrix, "fault", fault, true)')`; the
     `enabled_check < fault_check` order assertion and both reason assertions kept.
   - L641–750 NEW (B2): `test_read_manifest_reads_every_manifest_key_strictly`,
     `test_manifest_symbols_and_correlation_indexing_are_strict`,
     `test_correlation_policy_reads_are_strict_and_top_level`,
     `test_python_encoded_decimal_artifact_fields_use_the_encoded_reader`,
     `test_provider_number_reader_still_refuses_a_quoted_value`,
     `test_kline_clock_gets_its_own_ea_bound`.
4. `python/tests/test_bybit_spot_end_to_end.py`
   - L456–461 (A5): fault pin updated to
     `state.fault.startswith("history_bootstrap_failed:TimeoutError:")` +
     `"kline page deadline" in state.fault` (R4 now carries the message).
   - Top imports: `logging` + `HistorySource, instrument, raw_bar` (no import cycle:
     `test_bybit_spot_universe_market` imports nothing from this file).
   - L474–545 NEW (B5): `test_an_insufficient_history_bootstrap_is_a_warning_exclusion_not_an_error`,
     `test_a_transport_history_bootstrap_failure_logs_an_error_that_carries_its_message`,
     `test_the_180000_bar_history_requirement_is_untouched`.
5. `python/tests/test_bybit_spot_universe_market.py`
   - L461–649 NEW (B3/B4): `test_equal_timestamp_rollover_successor_after_confirmed_prior_is_accepted`,
     `test_exact_duplicate_bar_at_the_same_timestamp_is_still_duplicate`,
     `test_older_bars_are_rejected_as_out_of_order`,
     `test_equal_timestamp_without_the_rollover_shape_is_out_of_order`,
     `test_a_kline_clock_fifty_seconds_old_is_healthy_against_its_own_bound`,
     `test_ticker_and_quote_keep_the_unrelaxed_fifteen_second_bound`.
6. `python/tests/test_bybit_spot_io.py`
   - Imports: `re`, `CORRELATION_SCHEMA_VERSION`, `BybitSpotService`.
   - L207–299 NEW (B1): `test_sort_keys_writes_nested_duplicate_keys_before_the_top_level_ones`.
7. `python/tests/test_orphan_acknowledgement.py`
   - Imports: `ast`, `os`, `bybit_spot`.
   - L485–653 NEW (B6): helpers `acknowledged_orphan_deletes`, `forget_orphan_callers`,
     `forget_entry_point_offenders` (AST-based, parameterized by directory) and tests
     `test_the_only_delete_on_acknowledged_orphans_is_forget_orphan` (L609),
     `test_the_only_production_caller_of_forget_orphan_is_the_operator_cli` (L624),
     `test_no_test_module_reaches_the_forget_entry_point` (L632),
     `test_a_bare_from_env_cannot_name_the_deployed_bus_or_state_db` (L637).
8. `python/tests/conftest.py`
   - L14–42 (B6): `isolate_tests_from_private_dotenv` strengthened — keeps the
     `load_dotenv` no-op AND `monkeypatch.setenv("COMMON_FILES_DIR", <tmp>)` +
     `monkeypatch.setenv("BYBIT_STATE_DB", <tmp>/bybit/state/bybit_spot.sqlite3)`
     (tmp_path_factory). This closes the hole that a bare `BybitConfig.from_env()`
     resolves `%APPDATA%\MetaQuotes\Terminal\Common\Files` by default
     (`config.py::_default_common_files`) — i.e. the deployed bus/DB.

Production files touched by WP4: **none**.

## Falsification matrix

MQL rows: the full `CRYPTO_PO3_Codex Include` tree was copied to a scratch dir under
the temp area, ONLY the tested WP1 hunks reverted there (string-level pre-fix
equivalents; each reverted pre-fix string was verified present in the scratch: the
original pinned `JsonArrayObjects(JsonGetArray(m_manifest, "symbols", "[]"), …)`,
`long freshest_safe = MathMin(MathMin(event_ms, ticker_ms), quote_ms);`,
`JsonGetBool(policy, "enabled", false)`, `JsonGetString(corr_matrix, "fault", "")`),
then the real pytest node was run with `PO3_MQL_INCLUDE_ROOT=<scratch>` (supported by
`tests/mql_sources.py`). Python rows: temporary edit-and-restore of exactly ONE
production hunk (test-side hunk for conftest), then exact restoration. The scratch
tree and all reverted files were discarded/restored before this document was written.

| test file::test | pre-fix result | post-fix result |
|---|---|---|
| test_bybit_scan_schedule.py::test_manifest_rows_and_correlation_pairs_are_indexed_once_per_read (A1, updated pin) | FAILED (scratch MQL revert; 9-fail run) | PASSED |
| test_bybit_mql_contract.py::test_quote_has_its_own_clock_across_the_bridge_contract (A2, updated pin) | FAILED (script replay of the 5 new assertions against the scratch bridge: all 5 fail; old pin passes on the same scratch — the test file hard-codes repo ROOT so env-redirect is unavailable) | PASSED |
| test_bybit_mql_part2_contract.py::test_volume_context_publishes_numbers_only_for_state_ok (A3, updated pin) | FAILED (scratch) | PASSED |
| test_bybit_mql_part2_contract.py::test_disabled_correlation_policy_is_reported_as_disabled_not_as_a_fault (A4, updated pin) | FAILED (scratch) | PASSED |
| test_bybit_spot_end_to_end.py::test_a_failed_history_bootstrap_faults_the_symbol_and_never_escapes (A5, updated pin) | FAILED (service.py R4 hunk reverted) | PASSED |
| test_bybit_mql_part2_contract.py::test_read_manifest_reads_every_manifest_key_strictly (B2 NEW) | FAILED (scratch) | PASSED |
| test_bybit_mql_part2_contract.py::test_manifest_symbols_and_correlation_indexing_are_strict (B2 NEW) | FAILED (scratch) | PASSED |
| test_bybit_mql_part2_contract.py::test_correlation_policy_reads_are_strict_and_top_level (B2 NEW) | FAILED (scratch) | PASSED |
| test_bybit_mql_part2_contract.py::test_python_encoded_decimal_artifact_fields_use_the_encoded_reader (B2 NEW) | FAILED (scratch) | PASSED |
| test_bybit_mql_part2_contract.py::test_provider_number_reader_still_refuses_a_quoted_value (B2 NEW) | FAILED (scratch — the encoded-helper existence assertion fails; the JsonGetNumberStrict invariance checks themselves hold pre-fix, by design: R8 left that reader byte-unchanged) | PASSED |
| test_bybit_mql_part2_contract.py::test_kline_clock_gets_its_own_ea_bound (B2 NEW) | FAILED (scratch — Config input removed) | PASSED |
| test_bybit_spot_io.py::test_sort_keys_writes_nested_duplicate_keys_before_the_top_level_ones (B1 NEW) | NOT pre-fixable by revert — the serializer was deliberately NOT changed by this mission (R1 forbids it). Sensitivity shown by mutation: `sort_keys=False` → FAILED (proves the test binds the ordering property) | PASSED |
| test_bybit_spot_universe_market.py::test_equal_timestamp_rollover_successor_after_confirmed_prior_is_accepted (B3 NEW) | FAILED (on_kline hunk reverted) | PASSED |
| test_bybit_spot_universe_market.py::test_exact_duplicate_bar_at_the_same_timestamp_is_still_duplicate (B3 NEW) | FAILED pre-fix (setup requires the rollover acceptance; the duplicate assertion itself pins unchanged behavior) | PASSED |
| test_bybit_spot_universe_market.py::test_older_bars_are_rejected_as_out_of_order (B3 NEW) | PASSED pre-fix — deliberately pins the UNCHANGED rejection rule (R2 says duplicate/older rules must NOT change); not falsifiable by revert without weakening its intent | PASSED |
| test_bybit_spot_universe_market.py::test_equal_timestamp_without_the_rollover_shape_is_out_of_order (B3 NEW) | PASSED pre-fix — same reason (equal-ts cases that are not the proven rollover must stay rejected) | PASSED |
| test_bybit_spot_universe_market.py::test_a_kline_clock_fifty_seconds_old_is_healthy_against_its_own_bound (B4 NEW) | FAILED (`_healthy` min-of-three hunk reverted) | PASSED |
| test_bybit_spot_universe_market.py::test_ticker_and_quote_keep_the_unrelaxed_fifteen_second_bound (B4 NEW) | PASSED pre-fix — deliberately proves price freshness was NOT relaxed (must hold both before and after) | PASSED |
| test_bybit_spot_end_to_end.py::test_an_insufficient_history_bootstrap_is_a_warning_exclusion_not_an_error (B5 NEW) | FAILED (service.py R4 hunk reverted) | PASSED |
| test_bybit_spot_end_to_end.py::test_a_transport_history_bootstrap_failure_logs_an_error_that_carries_its_message (B5 NEW) | FAILED (service.py R4 hunk reverted) | PASSED |
| test_bybit_spot_end_to_end.py::test_the_180000_bar_history_requirement_is_untouched (B5 NEW) | PASSED pre-fix — pins an explicitly UNCHANGED requirement | PASSED |
| test_orphan_acknowledgement.py::test_the_only_delete_on_acknowledged_orphans_is_forget_orphan (B6 NEW) | PASSED pre-fix — R5 changed no code; the row loss was an operator/CLI act, not a code diff, so no pre-fix state exists. Scanner sensitivity proven: injected `def purge(db): db.execute("DELETE FROM acknowledged_orphans")` into a scratch package copy → detected as `('rogue.py','purge')` | PASSED |
| test_orphan_acknowledgement.py::test_the_only_production_caller_of_forget_orphan_is_the_operator_cli (B6 NEW) | PASSED pre-fix — same reason; injected extra caller detected as `('rogue.py','sneaky')` | PASSED |
| test_orphan_acknowledgement.py::test_no_test_module_reaches_the_forget_entry_point (B6 NEW) | PASSED pre-fix — same reason; injected `from bybit_spot.orphans import cmd_forget` in a scratch tests dir detected | PASSED |
| test_orphan_acknowledgement.py::test_a_bare_from_env_cannot_name_the_deployed_bus_or_state_db (B6 NEW) | FAILED with the two conftest `setenv` lines disabled (KeyError / APPDATA→MetaQuotes fallback) | PASSED |

Pre-fix falsification mechanism per row: scratch `PO3_MQL_INCLUDE_ROOT` (MQL source
tests), script replay (A2 — file resolves ROOT statically), single-hunk
edit-and-restore (B3/B4/B5/A5), mutation (B1), fixture disable (B6 isolation test),
injected scratch copies (B6 AST guards, sensitivity only).

## Restoration proof

- `bybit_spot/io.py` SHA256 `D40211FA…0473`, `bybit_spot/market_data.py`
  `77BBDEA3…BCAE`, `bybit_spot/service.py` `491A94F4…4393` — each equals the hash
  captured BEFORE the first temporary revert (measured again after the full suite:
  unchanged).
- Scratch include tree and all scratch copies/discs under
  `%TEMP%\opencode\wp4_falsify` deleted (scripts remain in temp only; nothing in the
  repo).
- The final FULL-suite pass (above) is the end-to-end proof that no revert survived.
- Deployed MQL untouched; `CRYPTO_PO3_Codex Include\BybitBridge.mqh/Config.mqh/JsonLite.mqh`
  hashes still equal WP1's recorded values (A8189AE0…, E7AC956B…, A76C79B2…).
- `.crypto-orchestrator/runs/20260912T233722Z-ca076524/` untouched except the two
  WP4 deliverables (`WP4_full_suite_after.txt`, this file). `SUPERVISOR_STDOUT*` not
  touched.

## Deviations from the WP4 brief (integrity notes)

1. A3: the literal pinned string given in the brief does not exist in the WP1-fixed
   code; the test was written against the real fixed text with the same intent and the
   same failure power (verified FAILED on the scratch revert). Not a weakening: the
   assertion is strictly stronger than the old one (exact reader name + negative pin).
2. A2's pytest file cannot consume `PO3_MQL_INCLUDE_ROOT` (module-level `ROOT`); it
   was falsified by replaying its exact assertion expressions against the same scratch
   source via a throwaway script rather than by running the node itself.
3. B1 is a producer-documentation test (the mission forbade the Python-side "fix"),
   so it cannot have a pre-fix failure against this mission's baseline; mutation
   sensitivity was substituted and is labeled as such above.
4. Same for the R5 static guards and every "unchanged-behaviour" guard: passing both
   pre- and post-fix is the POINT (they pin non-regression), and their sensitivity was
   demonstrated by injection/mutation instead.

## Uncertainties

- The pre-fix scratch trees are string-level reconstructions (the CRYPTO MQL tree is
  untracked in git; `MT5_PO3_Codex Include` in HEAD is a different lineage). The
  reverted strings match the pre-WP1 pins recorded in MISSION.md evidence 2 and the
  pre-WP4 test file, and the old pins were verified to PASS on the scratch (sanity
  above), but they are not byte-exact historical files.
- R5 root cause (what invoked `orphans forget` against the deployed DB on 2026-09-13
  00:12–00:41) remains what WP3's investigation concluded; the tests here make a
  test-driven recurrence impossible, they do not attribute the historical act.
- `test_the_180000_bar_history_requirement_is_untouched` and the from_env isolation
  test read the ambient OS environment only through the isolation layers (no secrets
  read; values never printed).
