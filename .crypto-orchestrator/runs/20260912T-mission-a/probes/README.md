# Bybit exchange probes

One-off tools that settle an exchange fact from **live demo request/response
bodies**. They are not shipped runtime: they were moved out of
`python/bybit_spot/` on 2026-09-12 so that the service's dependency preflight
(`bybit_spot.service.check_runtime_dependencies`) and
`tests/test_dependency_declarations.py` cover only genuine runtime imports.

All four live together because they share `probe_wp2`'s safety helpers
(`_assert_non_mainnet`, `_mutate`, `_preflight_cleanup`, the flatten/teardown
sequence). Each one bootstraps `python/` and this directory onto `sys.path`
itself, so they run from anywhere:

```
python\.venv\Scripts\python.exe .crypto-orchestrator\runs\20260912T-mission-a\probes\probe_wp2_limit.py
```

| Probe | Run id it writes evidence into | What it settles |
|---|---|---|
| `probe_wp2.py` | `20260911T-direct-part1` | Which native protection shapes Spot accepts for **held** inventory (P1…P3M, CONTROL). |
| `wp7_demo_e2e.py` | `20260911T-direct-part1` | The whole Part 1 chain on demo, universe → order → fill → protection → exit. |
| `probe_wp2_limit.py` | `20260912T-mission-a` | L1/L1X, L2/L2X, L3, L4 and A1 — the **entry-attached** protection shape. |
| `probe_wp2_attach_shape.py` | `20260912T-mission-a` | The complete raw key set of the `BidirectionalTpslOrder` row, for attribution. |

## Safety rules these probes obey

* the resolved REST base URL is asserted to be `api-demo` or `api-testnet`
  immediately before **every** mutating call;
* one symbol (`BTCUSDT`), at most `QUOTE_NOTIONAL` per order, well under the
  20 USDT per-order ceiling;
* inventory the probe did not itself acquire is never sold;
* each phase flattens back to its own baseline before the next one starts;
* no credential value is read, printed or stored; bodies are persisted as sent.

Never run these against `BYBIT_ENV=mainnet`. They assert their way out, but the
rule is the operator's, not the assertion's.
