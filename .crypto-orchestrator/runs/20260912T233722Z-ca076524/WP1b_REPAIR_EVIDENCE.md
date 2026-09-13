# WP1b repair evidence — run 20260912T233722Z-ca076524 (ExchangeMode Offline)

Date: 2026-09-13 (local). Worker: bounded repair (qwen3.8-flash). No exchange
calls, no terminal/service start, no git commit/push/stash/reset.
`.crypto-orchestrator/runs/20260912T233722Z-ca076524/SUPERVISOR_STDOUT*` untouched.

## REPAIR 1 — `CRYPTO_PO3_Codex Include/JsonLite.mqh` exponent laxness (LOW, logic review)

Exact diff applied to `JsonDecodeNumberText` (lines 516-529 in the fixed file):

```diff
       if((c == 'e' || c == 'E') && digit && !exponent){
          exponent = true;
          if(i + 1 < len){
             ushort sign = (ushort)StringGetCharacter(token, i + 1);
             if(sign == '+' || sign == '-') i++;
          }
+         // An exponent must carry at least one digit: "1e" and "1e+" are
+         // malformed, and StringToDouble would otherwise partial-parse them
+         // (as 1.0) and accept a corrupt artifact.
+         if(i + 1 >= len) return false;
+         ushort exponent_digit = (ushort)StringGetCharacter(token, i + 1);
+         if(exponent_digit < '0' || exponent_digit > '9') return false;
          continue;
       }
       return false;
```

Nothing else in the file changed: `JsonDecodeNumberText`'s leading-sign/dot/loop
structure is preserved, and `JsonGetNumber` (double, line 376),
`JsonGetNumberStrict` (line 472), `JsonGetNumberEncoded` and
`JsonGetNumberEncodedStrict` are byte-unchanged except that the post-fix file
hash reflects the one edited block (new SHA256 below; pre-repair WP1 value was
A76C79B2…). `.5`/`"+.5"` acceptance deliberately left as-is per mission scope
(valid for `StringToDouble`).

Behavior after fix (traced): `"1e"` → rejected at end-of-token guard; `"1e+"` →
rejected by end-of-token guard after sign consumption; `"1e."`/`"1ex"` →
rejected by digit guard; `"1e+5"`, `"1E2"`, `"1e-5"` → still accepted.

### Regression pin

`python/tests/test_bybit_mql_part2_contract.py`, new test directly after the
existing R8 pair (`test_provider_number_reader_still_refuses_a_quoted_value`):

`test_encoded_number_decoder_requires_a_digit_in_the_exponent` — uses the
existing `read`/`function_body` helpers to slice the `JsonDecodeNumberText`
body, asserts both guard lines are inside the exponent branch *ahead of its
`continue`* (so they cannot be dead text elsewhere), and asserts the
provider-path readers (`JsonGetNumberStrict`, `JsonGetNumber`) do not contain
`exponent_digit` (repair confined to the encoded decoder).

Falsification (reproducer before fix): the pin was run against a scratch copy
of the pre-repair `JsonLite.mqh` via the sanctioned `PO3_MQL_INCLUDE_ROOT`
override (scratch tree under %TEMP%, removed afterwards) —
**1 failed**, `assert 'if(i + 1 >= len) return false;' in branch`. Against the
repaired repo tree it passes.

## REPAIR 2 — `python/tests/conftest.py` state-DB guard (adversarial review)

The autouse fixture `refuse_non_temp_state_databases` from the mission was
added verbatim. Verified against the real signature
`python/bybit_spot/state.py:85`:
`def __init__(self, path: Path, *, clock_ms=lambda: int(time.time() * 1000))`
— the wrapper `guarded(self, path, *args, **kwargs)` binds `path`
(positionally or by keyword) and passes `clock_ms` and any future kwargs
through to the original, unchanged.

**The guard was KEPT.** No test needed deletion/skip/xfail; the full suite is
green with the guard active.

Non-vacuity proof (throwaway probe test, executed and deleted):
- `BybitStateStore(Path("wp1b_guard_probe.sqlite3"))` (cwd-resolved, outside
  temp) → raised `AssertionError: test_opened_non_temp_state_db:...`;
- `BybitStateStore(tmp_path / "ok.sqlite3", clock_ms=...)` → constructed
  normally;
- probe DB and scratch test file confirmed absent afterwards.

All 34 `BybitStateStore(...)` constructions in `python/tests` resolve under
`tmp_path`/temp, so none is affected. The three pre-existing read-only
deployed-BUS-JSON readers noted by the reviewer (`test_bus_cohort_and_parity.py:133-140`,
`test_evidence_catalog_contract.py:25-27`, `test_infra_rejection_fixes.py:26-28`)
open no state DB and were not touched; the new guard now makes opening the
deployed STATE DB from any test impossible, which is what R5 required for the
state DB.

## R6 re-deploy + recompile

- Copied repaired `JsonLite.mqh` to
  `...\Terminal\0148BD5691B65B0F2157627A4231F3DE\MQL5\Include\CRYPTO_PO3_Codex\`.
- `metaeditor64.exe /compile:...PO3_AIGate_ScannerEA.mq5 /log:...\WP1b_compile.log`
  (Start-Process -Wait). Log read as UTF-16 with FileShare ReadWrite; a UTF-8
  transcription saved as `WP1b_compile_utf8.log`.
- Result line: `Result: 0 errors, 0 warnings, 239448 ms elapsed, cpu='X64 Regular'`
  → **0 errors, 0 warnings**. (Process exit code 1 is MetaEditor's
  compile-run convention; the log's Result line is authoritative.)

### Hash / freshness proof (SHA256, repo vs deployed)

| file | repo | deployed | verdict |
|---|---|---|---|
| JsonLite.mqh | `A98BE23271A961EE139E44615A6A16150F661AD158E0E9DF616C7DB9196C1AFE` | same | repo==deployed (changed as intended; supersedes WP1 A76C79B2…) |
| BybitBridge.mqh | `A8189AE02524708E48F2D4FB7E3B327BFB77FE532799C74A479E75D099856D7D` | same | unchanged from WP1 pin A8189AE0… |
| Config.mqh | `E7AC956B22E61E3BD1B1964806AEEF4A4AF7D00FD9B7852E1434DDE71243BE81` | same | unchanged from WP1 pin E7AC956B… |

`PO3_AIGate_ScannerEA.ex5` mtime `2026-09-13T04:31:22.689+03:00` (2,367,692 B)
is newer than **every** deployed `.mqh` (newest: JsonLite.mqh
`04:23:46.514+03:00` — the copy just before compile). Proof predicate
"any .mqh newer than .ex5" evaluated false (count 0).

## Full suite

`python\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` from
`python\`, 2026-09-13:

```
1511 passed, 12 skipped, 604 subtests passed in 111.69s (0:01:51)
```

exit 0, 0 failed — meets the expected 1511+ / 0 / 12.
Full output: `WP1b_full_suite_after.txt` (this directory).

## Files changed

- `CRYPTO_PO3_Codex Include/JsonLite.mqh` (guard block only; re-deployed).
- `python/tests/test_bybit_mql_part2_contract.py` (+1 pin test).
- `python/tests/conftest.py` (+1 autouse guard fixture; existing fixtures untouched).
- Evidence artifacts in this run directory: `WP1b_compile.log`,
  `WP1b_compile_utf8.log`, `WP1b_full_suite_after.txt`, this file.

## Uncertainties

- The 239 s compile time suggests a loaded machine; a second compile would be
  deterministic but was not run (budget).
- The conftest guard trusts `tempfile.gettempdir()` == pytest's base-temp
  resolution on this host; both resolve() to the same root here (proven by the
  suite passing all tmp_path stores). A relocated pytest `--basetemp` outside
  the system temp would intentionally trip the guard.
- MQL behavior for `"1e"` etc. is inferred from the decoder's grammar + the
  documented `StringToDouble` partial-parse defect class; no Strategy Tester
  run was in scope (Offline, no terminal start). The source pin plus the
  clean compile are the available evidence.
