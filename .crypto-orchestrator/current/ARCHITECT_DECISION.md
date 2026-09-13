# Architect decision — Part 2 sequencing and plan

Recorded 2026-09-10 by Claude (architect). Part 1 run in flight:
`20260910T054511Z-9aff94fe`.

## Decision 1 — Part 2 is queued, not run concurrently

The operator's Part 2 request states "on top of the completed Part 1
implementation" and "Before editing, inspect the completed Part 1 tree". Part 2
also edits the same files Part 1 is editing right now (`execution.py`,
`account.py`, `state.py`, `service.py`, `TradeEngine.mqh`, the Bybit tests).
Running both concurrently would produce interleaved edits to a live tree and make
the Part 1 diff audit meaningless.

Sequence: Part 1 completes -> Claude independently verifies its evidence ->
Part 2 mission is finalized against the *actual* Part 1 tree -> Part 2 delegated.

## Decision 2 — the schema/identity hazard is the top Part 2 risk

Part 2 section 6 adds AI evidence fields. CLAUDE.md sections 4y, 4z and 4ab
record what that costs when done carelessly:

- `AI_FAMILY_PROFILE_VERSION` drifting between `Config.mqh` and Python made
  8 of 8 requests die at `contract_manifest_incompatible` before any provider
  call (section 4ab);
- a decision-identity change made an entire recorded cohort unaddressable, and
  **a cohort is not re-keyable** because `DecisionHash()` is mixed into every
  `candidate_hash` at `TradeEngine.mqh:2760` (section 4y);
- the only sound recovery is `TESTER_AI_RECORD_ONLY` -> export ->
  `TESTER_AI_CACHE_ONLY`, which costs provider calls (section 4z).

So Part 2 must treat the contract bump as a planned, single, deliberate event:
bump MQL and Python together, prove
`test_mql_and_python_manifest_material_are_synchronized` green, and state
explicitly in the report that existing replay cohorts are invalidated. Do not
attempt a re-key. Do not spread the bump across work packages.

## Decision 3 — deterministic ownership is non-negotiable

Every new volume, correlation and cost value is code-owned. The model may
interpret them and must never produce them. Enforce through the existing
`evidence_catalog.py` whitelists and `authority=` classification, exactly as
`internal_identity` fields are already withheld from `provider_rows()`.

## Decision 4 — correlation filter placement

Run it after candidate construction but **before** request identity is frozen
and before any provider call, so rejected candidates cost nothing. It must not
mutate a scan already in progress, and it must not reorder surviving candidates,
because canonical order feeds `_GroupSignature` and the cache signature.

## Part 2 work packages (8, consolidated from the operator's 12 sections)

1. **Volume as a decision feature** — deterministic features (recent bar volume,
   rolling mean/median, relative volume, 24h volume, 24h quote turnover,
   universe volume rank, universe turnover rank, acceleration, abnormal-volume
   score where history allows), compact and normalized, threaded into candidate
   state, request serialization, AI evidence, logs and research records. No raw
   arrays to the model. Order-book size only if reliably available.
2. **Correlation / duplicated-exposure filter** — returns-based, never raw
   prices. `BYBIT_CORRELATION_ENABLED/_TF/_LOOKBACK/_THRESHOLD`. Evaluates a new
   candidate against managed Spot exposure, active entry orders, watchlisted
   approved exposure and same-scan candidates. Synchronized observations,
   minimum valid sample threshold, explicit `unavailable` rather than a
   fabricated number. Deterministic cluster winner by existing setup ranking plus
   liquidity/volume quality — never symbol order. Full pair/cluster logging.
3. **Total trade cost replaces legacy spread authority** — one round-trip Spot
   cost model from actual fetched maker/taker rates, entry slippage, exit/stop
   slippage, and impact where reliable. Expressed in quote, percent, bps and R.
   Legacy MT5 spread loses independent approval authority in Bybit mode only.
   No double counting.
4. **Cost-aware sizing and realized-cost capture** —
   `worst-case planned loss = price-risk loss + expected total execution cost`,
   inside configured limits, respecting balance, stop distance, step, min/max
   quantity and min notional. After exit, compute realized cost from actual
   fills and actual Bybit fees; persist expected, realized, error, realized
   slippage and realized commission as research/calibration data that never
   silently mutates trading authority.
5. **AI contract extension + full schema synchronization** — minimum new fields
   only, per Decision 2 and 3. Synchronize Python, MQL, cache/replay,
   fixtures, validators and compatibility manifests in one deliberate bump.
   Preserve candidate identity, request identity, canonical order, strict
   structured output, critic/adjudicator, target arbitration, repeatability,
   trade memory and every fail-closed validation.
6. **Spot lifecycle, session semantics and failure taxonomy** — complete the
   managed-exposure model (base asset, acquired quantity, remaining quantity,
   weighted average entry, fills, fees, TP/SL orders, trade identity); no
   auto-management of unrelated holdings; no oversell; no cross-trade inventory
   consumption; identity-preserving restart. Sessions stay analytical only —
   remove any remaining exchange-closed, session-flatten or day-rollover cancel
   behaviour in Bybit mode, and document the distinction. Add the precise failure
   categories the operator listed, never collapsing infrastructure failures into
   AI rejections.
7. **Test matrix** — the operator's full section 10 list.
8. **End-to-end proof, reviews and report** — the section 11 pipeline plus the
   nine explicit negative proofs, two independent reviews, and the report.

## Appendix — the operator's Part 2 request, recorded verbatim

Stored so the delegated supervisor receives the exact requirements rather than a
paraphrase. See `MISSION.md` once Part 2 is delegated; the appendix is reproduced
there in full.
