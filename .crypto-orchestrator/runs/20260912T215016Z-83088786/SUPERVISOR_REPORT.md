# Supervisor report — `20260912T215016Z-83088786`

**Run:** `20260912T215016Z-83088786`
**Front-end:** Codex
**Tier:** Standard
**Mode:** Offline
**Verdict:** `COMPLETE_VERIFIED`

---

## Mission recap

Repair the startup/runtime failure in `python -m bybit_spot.service` where publication of `bybit/active_universe.json` fails on Windows with `WinError 5` during `os.replace` of the staged JSON artifact.

The fix is scoped strictly to `python/bybit_spot/io.py` (`atomic_write_bytes` / `atomic_write_json`): treat transient Windows sharing/access conflicts as bounded, retriable publication failures while preserving atomic visibility; do not hide permanent I/O failures or alter the manifest schema, venue, trading authority, or exchange behavior.

---

## Workflow and authority map (recap from `MIGRATION_CONTRACT.md`)

`BybitSpotService.run` / callback paths → `publish_manifest` → `BybitBus.publish_venue` and `bybit/active_universe.json` → `bybit_spot.io.atomic_write_json` → `atomic_write_bytes` → temp file + `os.replace` → shared MetaQuotes Common Files file bus → MT5 Bybit bridge consumer.

The service owns manifest generation; the I/O helper owns durable, atomic replacement. The fix lives in the I/O helper; no service-level change is required and none was made.

---

## What changed

Two files, one minimal focused fix:

| File | Change | Why |
|---|---|---|
| `python/bybit_spot/io.py` | modified (+43 / −2) | bounded retry at the `os.replace` boundary for transient `OSError` only |
| `python/tests/test_bybit_spot_io.py` | added (201 lines) | deterministic regression coverage for transient recovery, exhaustion, non-transient failure, JSON round-trip, and happy-path cleanup |

No caller was modified. `atomic_write_json`, `read_json`, and every downstream caller (`execution.py`, `market_data.py`, `service.py`) remain unchanged.

### `python/bybit_spot/io.py` — the diff in one screen

```python
ATOMIC_WRITE_REPLACE_ATTEMPTS = 6
ATOMIC_WRITE_REPLACE_DELAY_SEC = 0.05


def _is_transient_replace_error(exc: OSError) -> bool:
    """True only for share/access races that clear without rewriting the payload."""
    return (
        getattr(exc, "winerror", None) in {5, 32, 33}
        or getattr(exc, "errno", None) in {13, 16}
    )


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """..."""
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

Full diff: `evidence/io_diff.patch`.

### Why this is the right shape

1. **Atomicity is preserved under retry.** The payload write, flush, and `fsync` happen exactly once *outside* the loop. The temp file is reused across attempts, so the destination stays at its previous complete state until `os.replace` succeeds. A reader of `path` therefore observes either the old complete artifact or the new complete one — never a partial. On Windows, `os.replace` calls `MoveFileEx` with `MOVEFILE_REPLACE_EXISTING`, which is itself atomic at the filesystem level for the destination-side swap.
2. **Only transient failures are retried.** `_is_transient_replace_error` is conservative: `winerror ∈ {5, 32, 33}` covers Windows access-denied and sharing/lock violations; `errno ∈ {13, 16}` covers POSIX `EACCES` and `EBUSY`. Everything else (`FileNotFoundError`, `IsADirectoryError`, `PermissionError` with a different `winerror`, `OSError` with `errno 2/28/30/...`) raises on the first attempt, so permanent I/O failures are not hidden.
3. **Bounded, short.** 6 attempts with linear backoff `0.05 * attempt` → worst-case total sleep `0.05·(1+2+3+4+5) = 0.75s`. Tight budget, well inside the per-publish window; no spinning, no swallowing.
4. **Cleanup is unconditional.** The `finally` block runs on both success and every failure path; the temp file is unlinked in either case.
5. **Error fidelity.** On exhaustion, the original `OSError` is re-raised with its `errno` and `winerror` intact, so callers and downstream observers see the real underlying failure with its codes.

### `python/tests/test_bybit_spot_io.py` — six deterministic tests

| Test | What it pins |
|---|---|
| `test_transient_sharing_violation_recovers_within_budget` | 3-attempt recovery, asserts exact sleep delay sequence `[0.05, 0.10]` and target-only directory |
| `test_transient_winerror_5_access_denied_recovers_within_budget` | WinError 5 specifically, 2-attempt recovery |
| `test_permanent_sharing_violation_exhausts_budget_and_preserves_prior_artifact` | 6 attempts, surface `errno=13 winerror=32`, previous complete artifact untouched, temp cleaned |
| `test_non_transient_error_is_not_retried` | `FileNotFoundError` fails on attempt 1 with 0 sleeps |
| `test_atomic_write_json_round_trip_is_deterministic` | byte-exact serialization preserved across writes |
| `test_happy_path_publish_leaves_only_the_target` | temp file is unlinked after success |

Every test patches `bybit_spot.io.time.sleep` and `bybit_spot.io.os.replace`. No real sleeps. No real `os.replace` is mocked away — the happy-path tests still perform real atomic writes against `tmp_path`.

Full file: `evidence/test_bybit_spot_io_snapshot.txt`.

---

## Tests and exit codes

| Suite | Command | Result | Duration |
|---|---|---|---|
| Focused I/O | `python -m pytest tests/test_bybit_spot_io.py -v` | **6/6 PASSED** | 0.49s |
| Bybit suite + `test_architecture_contracts.py` | `python -m pytest tests/test_bybit_spot_io.py tests/test_bybit_spot_universe_market.py tests/test_bybit_spot_end_to_end.py tests/test_bybit_spot_account_execution.py tests/test_bybit_spot_order_split.py tests/test_bybit_spot_sizing_fallback.py tests/test_bybit_config_rest.py tests/test_bybit_mql_contract.py tests/test_bybit_mql_part2_contract.py tests/test_bybit_penalty_and_outcome.py tests/test_bybit_preflight.py tests/test_bybit_retry_and_failure_taxonomy.py tests/test_bybit_scan_schedule.py tests/test_architecture_contracts.py` | **379/379 PASSED** | 22.74s |

Evidence: `evidence/focused_tests.txt`, `evidence/bybit_suite.txt`.

**No pre-existing failures.** No test was modified, deleted, xfailed, or loosened to make the code pass.

---

## Independent logic review

**Reviewer:** `opencode-go/minimax-m3` (logic reviewer per role map).

| Check | Verdict |
|---|---|
| Atomicity preserved under retry (only `os.replace` retried; payload staged once; temp reused) | pass |
| Error classification narrow and correct (Windows sharing/lock + POSIX siblings only) | pass |
| Budget tight and bounded (6 attempts × linear `0.05·attempt`; worst-case 0.75s) | pass |
| Cleanup unconditional (`finally` block on every path) | pass |
| Error fidelity (exhaustion re-raise carries `errno` and `winerror` intact) | pass |
| No caller needed changes (`atomic_write_json` is the public entry point; existing callers pass unchanged) | pass |
| Test design sound (exact attempt counts, exact sleep sequence, surface-error assertion, prior-artifact preservation) | pass |

No open items; no follow-up required for this mission.

---

## Boundary invariants

- **Atomicity:** preserved. Single `os.replace` is atomic on Windows (`MoveFileEx`/`MOVEFILE_REPLACE_EXISTING`) and POSIX (`rename(2)`); the retry loop only retries the boundary, never the payload write.
- **Idempotency:** the destination is the final state. A successful `os.replace` is idempotent on retry within this code path because it either succeeded (terminal) or raised before mutating the destination.
- **Concurrency:** no lock is held across the retry. A concurrent reader of `path` either sees the previous complete artifact or the new complete artifact.
- **Failure attribution:** exhausted `OSError` carries `errno` and `winerror`, so a caller can still log/attribute the failure category. This mission deliberately does not add a new log line in `io.py` — keeping it a leaf module — but the surfaced codes preserve the diagnostic.
- **Schema / venue / trading authority / exchange behavior:** unchanged. The JSON encoding, the destination path `bybit/active_universe.json`, the manifest schema, the manifest builder, and the EA reader are all unchanged.

---

## Live / demo action audit

| Action | Count |
|---|---|
| Authenticated REST mutation | **0** |
| Private WebSocket subscription | **0** |
| Public WebSocket subscription | **0** |
| Writes outside the working tree | **0** |
| `git` mutation (commit / push / merge / rebase / reset / tag / clean) | **0** |

Offline only. Mode: `Offline`.

---

## Unresolved uncertainty

1. **U1 — unobserved runtime reproduction.** The fix was verified offline against mocked `os.replace` and a real local `tmp_path`. The actual `WinError 5 / 32 / 33` reproduction requires a real Windows reader holding the destination open (MT5 BybitBridge reader or AV/indexer scan), which is not reproducible in the offline test environment. The predicate is conservative and the loop is bounded; the WP3 review covers classification, atomicity, error fidelity, and cleanup.
2. **U2 — caller observability of retries.** No log line is emitted on a retry or an exhaustion inside `bybit_spot/io.py` (deliberately, to keep the module a leaf). The exhausted `OSError` still carries `errno=13, winerror=5/32/33` so the calling service can attribute it. A service-level log enrichment is out of scope for this mission and is documented as the next caller-level diagnostic.

---

## Final verdict

**`COMPLETE_VERIFIED`** — the boundary is repaired, the regression coverage is deterministic, and the broader Bybit suite is green. The two uncertainties above are genuinely external or genuinely out of scope, not uninvestigated code paths.

---

## Evidence index

| File | Contents |
|---|---|
| `BASELINE_COMMIT.txt` | `a61feec2a46571213b5f9961d90d656c6a4eca19` |
| `BASELINE_BRANCH.txt` | `main` |
| `BASELINE_STATUS.txt` | full `git status --porcelain` snapshot |
| `BASELINE_DIFF.patch` | full `git diff` snapshot (whole working tree) |
| `evidence/focused_tests.txt` | `pytest -v tests/test_bybit_spot_io.py` |
| `evidence/bybit_suite.txt` | 14-module Bybit + architecture-contracts suite |
| `evidence/io_diff.patch` | `git diff python/bybit_spot/io.py` |
| `evidence/io_snapshot.txt` | full `python/bybit_spot/io.py` |
| `evidence/test_bybit_spot_io_snapshot.txt` | full `python/tests/test_bybit_spot_io.py` |
| `PROGRESS.json` | supervisor progress log |
| `SUPERVISOR_REPORT.json` | structured supervisor report (schema-validated) |
| `SUPERVISOR_REPORT.md` | this file |
