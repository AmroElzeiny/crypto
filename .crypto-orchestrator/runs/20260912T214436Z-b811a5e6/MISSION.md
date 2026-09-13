# Mission: resilient Bybit manifest publication on Windows

## Scope

Repair the startup/runtime failure in `python -m bybit_spot.service` where
publication of `bybit/active_universe.json` fails with Windows `WinError 5` during
`os.replace` of the staged JSON artifact.

## Requirements

- **R1**: Treat transient Windows sharing/access conflicts during atomic artifact
  replacement as bounded, retriable publication failures while retaining atomic
  visibility (no direct/truncated writes).
- **R2**: Do not hide permanent I/O failures or alter the manifest schema, venue,
  trading authority, or exchange behavior.
- **R3**: Add deterministic regression coverage for a transient `PermissionError`
  and for exhaustion/permanent failure, using mocked sleep/replace rather than
  real delays.
- **R4**: Verify the focused Bybit service and I/O tests, then the relevant Bybit
  suite; report any pre-existing failures distinctly.

## Workflow and authority map

`BybitSpotService.run` / callback paths -> `publish_manifest` -> `BybitBus.publish_venue`
and `bybit/active_universe.json` -> `bybit_spot.io.atomic_write_json` ->
`atomic_write_bytes` -> temporary file + `os.replace` -> shared MetaQuotes Common
Files file bus -> MT5 Bybit bridge consumer. The service owns manifest generation;
the I/O helper owns durable, atomic replacement. No exchange mutation is required.

## Work packages

1. Inspect the Bybit I/O helper and all callers; implement a bounded
   Windows-safe retry policy only at the atomic-replace boundary, with precise
   error classification and cleanup preservation. (R1, R2)
2. Add and run deterministic regression tests covering recovery and fail-closed
   exhaustion, then run the relevant Bybit tests. (R3, R4)
3. Independently review the diff and evidence for atomicity, retry bounds, and
   accidental changes to execution behavior. (R1-R4)

## Constraints

- Offline only. No Demo/Testnet/Mainnet exchange mutation.
- Preserve atomic publication: readers must see either the old complete JSON or
  the new complete JSON.
- Keep retries short and bounded; do not spin indefinitely or swallow errors.
- Do not modify unrelated dirty worktree changes.
