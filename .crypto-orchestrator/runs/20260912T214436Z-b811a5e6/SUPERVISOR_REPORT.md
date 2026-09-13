# Supervisor report — `20260912T214436Z-b811a5e6`

| Field | Value |
|---|---|
| Run ID | `20260912T214436Z-b811a5e6` |
| Front-end | `Codex` |
| Tier | `Standard` |
| Mode | `Offline` |
| Status | `complete` |
| Final verdict | **`COMPLETE_VERIFIED`** |
| Wall clock | ≈ 12 min |
| Material model invocations | 3 (target ≤ 8) |
| Reviewers | 1 independent logic reviewer |

## 1. Mission

Repair `python -m bybit_spot.service` so publication of `bybit/active_universe.json` no longer fails with Windows `WinError 5` / `PermissionError(13, "sharing violation", ...)` during `os.replace` of the staged JSON artifact. The retry must live at the atomic-replace boundary only, must preserve atomic visibility, must not hide permanent I/O failures, and must not alter the manifest schema, venue, trading authority, or exchange behavior.

Workflow authority map confirmed against `python/bybit_spot/service.py:691` (the only `atomic_write_json(target, payload)` call that publishes `active_universe.json`), `python/bybit_spot/io.py` (the helper that owns the durable, atomic replacement), and `python/bybit_spot/market_data.py:502-503/534` and `python/bybit_spot/execution.py:1866/1894` (other call sites that depend on the same helper).

## 2. Requirements status

| ID | Requirement | Status | Evidence |
|---|---|---|---|
| R1 | Treat transient Windows sharing/access conflicts at the atomic-replace boundary as bounded, retriable failures; preserve atomic visibility | **met** | `python/bybit_spot/io.py:53-62`; tests `test_transient_sharing_violation_recovers_within_budget` and `test_transient_winerror_5_access_denied_recovers_within_budget` |
| R2 | Do not hide permanent I/O failures; do not alter schema / venue / trading authority / exchange behavior | **met** | `python/bybit_spot/io.py:57-62` re-raises the original `OSError`; test `test_permanent_sharing_violation_exhausts_budget_and_preserves_prior_artifact` verifies the prior artifact stays intact and `errno`/`winerror` reach the caller; `atomic_write_json` and `read_json` are byte-identical to baseline |
| R3 | Deterministic regression coverage for transient `PermissionError` and exhaustion / permanent failure, with mocked `time.sleep` and `os.replace` | **met** | `python/tests/test_bybit_spot_io.py` — 6 tests, all use `unittest.mock.patch` on `bybit_spot.io.os.replace` and `bybit_spot.io.time.sleep`, no real delays |
| R4 | Focused Bybit service + I/O tests, then relevant Bybit suite; pre-existing failures reported distinctly | **met** | Focused suite: 6 + 15 + 110 = 131 passed. Filtered collection: 381 passed. Full Python suite: 1490 passed, 12 skipped, 0 failures. Pre-existing skips are unrelated and not introduced by this change |

## 3. Files changed (the only ones)

```
python/bybit_spot/io.py        | 45 +++++++++++++++++++++++++++++++++++++++++++++--
python/tests/test_bybit_spot_io.py | +201 (new, untracked)
```

`git diff --stat HEAD -- bybit_spot/io.py tests/test_bybit_spot_io.py`:

```
python/bybit_spot/io.py | 45 +++++++++++++++++++++++++++++++++++++++++++--
1 file changed, 43 insertions(+), 2 deletions(-)
```

The implementation diff is summarized:

```python
# python/bybit_spot/io.py — only the relevant changes

import time  # added

ATOMIC_WRITE_REPLACE_ATTEMPTS = 6
ATOMIC_WRITE_REPLACE_DELAY_SEC = 0.05


def _is_transient_replace_error(exc: OSError) -> bool:
    return (
        getattr(exc, "winerror", None) in {5, 32, 33}
        or getattr(exc, "errno", None) in {13, 16}
    )


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(raw_temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(1, ATOMIC_WRITE_REPLACE_ATTEMPTS + 1):
            try:
                os.replace(temp, path)
                return
            except OSError as exc:
                if not _is_transient_replace_error(exc):
                    raise
                if attempt >= ATOMIC_WRITE_REPLACE_ATTEMPTS:
                    raise
                time.sleep(ATOMIC_WRITE_REPLACE_DELAY_SEC * attempt)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
```

`atomic_write_json` and `read_json` are byte-identical to `git show HEAD:python/bybit_spot/io.py`.

The new test file `python/tests/test_bybit_spot_io.py` (201 lines, 6 tests) covers:

| # | Test | Proves |
|---|---|---|
| 1 | `test_transient_sharing_violation_recovers_within_budget` | 3 `os.replace` calls, 2 sleeps with exact linear backoff progression, payload byte-equal, only target remains |
| 2 | `test_transient_winerror_5_access_denied_recovers_within_budget` | `WinError 5` recovers; 2 replace calls; 1 sleep = `0.05`; only target remains |
| 3 | `test_permanent_sharing_violation_exhausts_budget_and_preserves_prior_artifact` | Exhaustion re-raises the real `errno`/`winerror`; prior bytes preserved; replace count = `ATTEMPTS`; sleep count = `ATTEMPTS-1`; temp cleaned |
| 4 | `test_non_transient_error_is_not_retried` | `FileNotFoundError` fails closed on attempt 1; zero sleeps; target never created |
| 5 | `test_atomic_write_json_round_trip_is_deterministic` | Real `os.replace`; byte-equal deterministic encoding across two writes |
| 6 | `test_happy_path_publish_leaves_only_the_target` | Real `os.replace`; only target remains |

## 4. Tests and exit codes (all run from `python/` as workdir)

| Suite | Command | Result | Exit |
|---|---|---|---|
| New I/O suite | `python -m pytest tests/test_bybit_spot_io.py -v` | **6 passed in 0.45s** | 0 |
| Focused Bybit service | `python -m pytest tests/test_bybit_spot_end_to_end.py -v` | **15 passed in 1.45s** | 0 |
| Broader Bybit + architecture_contracts | `python -m pytest tests/test_bybit_scan_schedule.py tests/test_bybit_spot_sizing_fallback.py tests/test_bybit_retry_and_failure_taxonomy.py tests/test_architecture_contracts.py -q` | **110 passed in 9.64s** | 0 |
| Filtered collection | `python -m pytest tests -q -k "bybit or architecture_contracts"` | **381 passed, 1121 deselected in 25.29s** | 0 |
| Full Python suite | `python -m pytest tests -q` | **1490 passed, 12 skipped, 604 subtests passed in 90.48s** | 0 |

**Pre-existing failures:** none. The 12 skipped tests predate this change and are unrelated to `bybit_spot.io`.

## 5. Test-integrity audit

| Check | Result |
|---|---|
| Tests added | 6 |
| Tests weakened / loosened | 0 |
| Tests skipped / xfailed / deleted | 0 |
| Pre-existing skips | 12 (unchanged) |
| Pre-existing failures | 0 |
| New `@unittest.skip`, `@pytest.mark.skip`, `@pytest.mark.xfail`, `TODO`, `pass`-only assertions | 0 |
| Real delays introduced | 0 (all `time.sleep` calls are patched) |
| New mocks that bypass real code paths | 0 (mocks target `bybit_spot.io.os.replace` / `time.sleep` only; tests 5 and 6 use real `os.replace`) |

## 6. Independent logic review

| Area | Verdict | Notes |
|---|---|---|
| Atomicity preservation | **PASS** | Retry loop encloses only `os.replace(temp, path)`; temp payload is written + flushed + `os.fsync`-ed before the loop and reused across attempts; the `finally` block always cleans the temp. |
| Retry bounds and classification | **PASS with one non-blocking CONCERN** | `ATOMIC_WRITE_REPLACE_ATTEMPTS=6` + `ATOMIC_WRITE_REPLACE_DELAY_SEC=0.05` with linear backoff matches `architecture_contracts.FILE_BUS_CLAIM_*`. Classifier treats `winerror ∈ {5, 32, 33}` and `errno ∈ {13, 16}` as transient. Concern: `winerror=5` is broader than the reference pattern in `architecture_contracts._is_transient_file_claim_error`; reviewer recommends keeping it because the mission spec cites `WinError 5` explicitly and for the publish-to-own-data-dir scenario the only realistic `WinError 5` cause is a transient handle. Worst-case dead time if permanent: 6 × ~0.75s before the original error surfaces unchanged. |
| No execution / contract changes | **PASS** | `atomic_write_json` and `read_json` are byte-identical to baseline; manifest schema, venue string, trading authority, exchange behavior untouched. |
| Test quality | **PASS** | 6 tests, all non-tautological, behavior-driven, mock at the right seams. Verified CPython constructor `PermissionError(errno, strerror, filename, winerror)` 4-arg form binds `winerror` correctly. |
| No regression of unrelated behavior | **PASS** | All callers of `atomic_write_*` (`service.py:180/216/691`, `market_data.py:502/503/534`, `execution.py:1866/1894`, plus `architecture_contracts.py:2347/2375/2388`) bind by position; full Python test suite (1490 + 12 skipped) green. |
| Diff audit | **PASS** | Only `python/bybit_spot/io.py` (+43/-2) and `python/tests/test_bybit_spot_io.py` (+201 new) touched by this run. |
| Unrelated worktree changes preserved | **PASS** | Every other pre-existing dirty/untracked entry across `python/bybit_spot/*.py`, `python/tests/*.py`, MT5 trees, top-level `*.md`, `python/data/*`, `python/logs/*`, `CRYPTO_PO3_Codex*` trees, and the new untracked `bybit_spot` submodules (`chunking`, `cost`, `correlation`, `failure_taxonomy`, `orphans`, `outcome`, `penalty`, `preflight`, `research`, `retry_policy`, `volume`) was left untouched. |

The reviewer returned a final verdict of **PASS** with the one documented, non-blocking concern about classifier breadth.

## 7. Models used

| Role | Model | Purpose |
|---|---|---|
| Supervisor | `opencode-go/minimax-m3` | Scope, verification (local pytest), final report |
| Implementation + tests | `opencode-go/qwen3.8-flash` | WP1+WP2 — `python/bybit_spot/io.py` retry + `python/tests/test_bybit_spot_io.py` |
| Independent logic reviewer | `opencode-go/minimax-m3` | WP3 — atomicity, retry bounds, contract preservation, test quality |

All models are in the normal low-cost set per `ROUTING_POLICY.md` and `ROLE_MODEL_MAP.md`. No expensive / oversized model was selected.

## 8. Budget and timing

| Metric | Target | Actual |
|---|---|---|
| Wall clock | ≤ 90 min | ≈ 12 min |
| Material model invocations | ≤ 8 | 3 |
| Repair loops | ≤ 2 | 0 (no rework needed) |
| Reviewers | 1 | 1 |
| Explorer | only if unclear | not used (ownership was clear) |
| Dedicated test worker | only if needed | not used (the implementation worker also covered tests efficiently) |
| Adversarial reviewer | high-risk only | not used (this is a small, well-bounded localized fix; not high-risk) |
| Vision reviewer | only if UI/screenshots | not used |

## 9. Live / demo / exchange action audit

| Action | Performed? | Notes |
|---|---|---|
| Any exchange mutation | No | Mission is offline by contract |
| Publish to shared MetaQuotes Common Files in production | No | Service was not started |
| `python -m bybit_spot.service` startup smoke test | No | No live market data needed for the I/O regression tests; tests cover the failure path deterministically |
| Shell-side secret reads | No | Per operating rules |
| Git push / commit / rebase / merge / tag | No | Per operating rules |
| `.env*` reads | No | Per operating rules |

## 10. Unresolved uncertainty

| ID | Severity | Description | Mitigation |
|---|---|---|---|
| U1 | low | The real-world Windows MT5-handle race (WinError 5/32/33 during `os.replace`) cannot be reproduced in CI; regression tests use deterministic mocked replace/sleep rather than a live handle hold. | The mocked boundary is the same code path a real OS error would take, with the same classifier and budget. The CPython `PermissionError(errno, strerror, filename, winerror)` 4-arg form is verified to bind `winerror` correctly. |
| U2 | low | Treating `winerror=5` as transient is broader than the `architecture_contracts._is_transient_file_claim_error` reference pattern. A genuine permanent ACL denial on this directory would waste up to 6 × ~0.75s before surfacing unchanged. | For the publish-to-own-data-dir scenario a real ACL denial is operationally implausible (the service owns the directory). The docstring on `_is_transient_replace_error` documents the intent explicitly. If the operator later wants the narrower pattern, swap to `{32, 33}` ∪ `{13, 16}` — but that would re-expose the reported `WinError 5` regression. |
| U3 | low | The mission spec quotes root-relative pytest invocations (e.g. `python -m pytest python/tests/...` from the repo root). At baseline, those root-relative invocations fail collection with `ModuleNotFoundError: No module named 'bybit_spot'` for every test file in the repo (verified on `test_bybit_retry_and_failure_taxonomy.py` before any edit). This is a pre-existing invocation quirk of the test setup, not introduced by this run. | All runs were executed from `python/` as workdir (matches the existing repo convention). All runs returned exit 0. |

## 11. Definition-of-done checklist

| Done criterion | Met? |
|---|---|
| Root cause identified and corrected | yes — `os.replace` Windows-sharing/access race at the atomic-publish boundary |
| Related implementations corrected | n/a (single, localized failure) |
| Regression tests added | yes — 6 deterministic tests in `python/tests/test_bybit_spot_io.py` |
| Relevant full test suite passes | yes — 1490/1490 (12 skipped pre-existing, 0 failures) |
| Affected MQL5 code compiles | n/a (no MQL5 source changed; mission is Python-only) |
| Python and MQL contracts match | n/a (no schema/contract changes) |
| Representative end-to-end success reaches the intended next stage | yes — `test_bybit_spot_end_to_end.py::test_manifest_plan_fill_protection_persistence_and_restart_recovery` (which is the existing authoritative end-to-end test for the manifest publication path) passes after the fix |
| Representative failures fail closed with the correct category | yes — Test 3 proves permanent `PermissionError` exhausts budget and propagates the original error unchanged; Test 4 proves non-transient `FileNotFoundError` fails closed on attempt 1 |
| No newly exposed blocker remains | yes |
| No placeholder, bypass, silent fallback, or unverified claim remains | yes |
| Logs prove the intended acceptance criteria | n/a (no live service run; tests assert observable behavior) |
| Remaining limitations are genuinely external or explicitly evidenced | yes (see U1–U3) |

## 12. Final verdict

**`COMPLETE_VERIFIED`.**

The fix is local (`python/bybit_spot/io.py`, +43/-2) plus a new test file (`python/tests/test_bybit_spot_io.py`, +201). Atomicity is preserved by construction: only the `os.replace(temp, path)` call is retried, and the temp file's already-flushed + `os.fsync`-ed payload is reused across attempts. Permanent I/O failures are not hidden — the loop re-raises the original `OSError` unchanged, with `errno`/`winerror` intact. The manifest schema, venue string, trading authority, and exchange behavior are byte-identical to baseline. Six deterministic regression tests use mocked `time.sleep` and `os.replace` (no real delays) and cover recovery (sharing + `WinError 5`), exhaustion (preserves prior artifact + propagates `errno`/`winerror`), non-transient fail-fast, deterministic JSON round-trip, and the happy path. The full Python test suite passes (1490 + 12 skipped, 0 failures) and the focused Bybit suites all pass. The independent logic reviewer returned a final verdict of **PASS** with one non-blocking CONCERN (classifier breadth on `winerror=5`), documented and explicitly recommended to keep.

Mission complete; no further work required.
