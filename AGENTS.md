# BEGIN DUAL-OCG-ORCHESTRATION

## Codex front-end orchestration

When Codex is the active front-end, Codex is the architect and final judge. OpenCode Go is the default implementation/test/review workforce.

Codex must read `CLAUDE.md` as product context even though `AGENTS.md` is its native project instruction file.


### Personal low-cost dual orchestration

This block controls the personal engineering workflow only. Existing repository product rules remain authoritative for product behavior.

#### Default ownership

1. The active front-end is the architect, scope owner, risk classifier and final judge.
2. OpenCode Go is the default implementation/test/review workforce.
3. The front-end MUST NOT implement product-file changes before delegation unless Direct mode or a valid file-scoped takeover is active.
4. The front-end MAY read/search, inspect diffs/history, run read-only diagnostics, create `.crypto-orchestrator/current/MISSION.md`, `.crypto-orchestrator/current/VISUAL_CONTRACT.md`, `.crypto-orchestrator/current/MIGRATION_CONTRACT.md`, and review final evidence.
5. Do not silently fall back to front-end implementation when OpenCode is unavailable.
6. Do not use native Claude/Codex subagents as a second hidden implementation workforce unless the user explicitly requests it.

#### Required workflow

Before delegation:
1. Read repository instructions and relevant tests/contracts.
2. Refresh live OpenCode Go models if snapshot is older than 24h.
3. Read:
   - `.crypto-orchestrator/policy/ROUTING_POLICY.md`
   - `.crypto-orchestrator/policy/BUDGET_POLICY.md`
   - `.crypto-orchestrator/models/ROLE_MODEL_MAP.md`
   - `.crypto-orchestrator/models/LIVE_MODELS.md` when present
4. Create `.crypto-orchestrator/current/MISSION.md`.
5. Use 1-6 outcome-based work packages. Avoid unnecessary microtasks.
6. Give every user requirement a stable requirement ID.
7. Use the smallest context sufficient for each worker.

Delegate as the active front-end:
- Claude: `powershell -ExecutionPolicy Bypass -File .\tools\crypto-orchestrator\delegate.ps1 -MissionFile .\.crypto-orchestrator\current\MISSION.md -FrontEnd Claude -Tier Standard -ExchangeMode Offline`
- Codex: `powershell -ExecutionPolicy Bypass -File .\tools\crypto-orchestrator\delegate.ps1 -MissionFile .\.crypto-orchestrator\current\MISSION.md -FrontEnd Codex -Tier Standard -ExchangeMode Offline`

Use Deep only for material architecture/state/security/execution risk or repeated meaningful failure.

#### Model routing

Normal defaults:
- Standard supervisor: `opencode-go/minimax-m3`
- Deep supervisor: `opencode-go/deepseek-v4.1-flash`
- Explorer: `opencode-go/deepseek-v4.1-flash`
- Implementation: `opencode-go/qwen3.8-flash`
- Test/debug: `opencode-go/qwen3.8-flash`
- Logic review: `opencode-go/minimax-m3`
- Adversarial review: `opencode-go/deepseek-v4.1-flash`
- Vision: only when actual image/screenshot verification is required.

Do not use expensive models merely because a task is large, important, or cross-file.
Do not use the vision model for non-visual tasks.
Do not run a full repository explorer pass unless ownership is materially unclear.

#### Repair and budget discipline

- Maximum two meaningful attempts with the same model/approach.
- Standard target: <= 90 minutes and <= 8 material model invocations.
- Deep target: <= 180 minutes and <= 12 material model invocations.
- If the budget is likely to be exceeded, escalate instead of looping.
- Never repeatedly attach full transcripts or rediscover already-established repository state.

#### Direct mode

If the user wants the active front-end to code directly, Direct mode must be started by the user with `tools/crypto-orchestrator/start-direct.ps1`.
A prompt alone does not bypass hooks.

Direct mode unlocks product Edit/Write/apply_patch only. It does not unlock protected governance files, shell file mutation, destructive git, publishing, or unsafe live-trading actions.

#### Evidence

A delegated run is not complete without:
- `.crypto-orchestrator/runs/<run>/SUPERVISOR_REPORT.json`
- `.crypto-orchestrator/runs/<run>/SUPERVISOR_REPORT.md`
- final diff audit;
- requirement coverage;
- test-integrity audit;
- actual model IDs;
- independent review;
- explicit unresolved uncertainty.

Claude/Codex must independently inspect the highest-risk evidence and final diff rather than replaying the full worker transcript.

#### Escalation

If the supervisor returns `ESCALATE_TO_FRONTEND`, a file-scoped `ESCALATION.json` is required.
The active front-end may then use `grant-takeover.ps1 -Actor Claude` or `-Actor Codex`, edit only authorized files, revoke the takeover, and re-delegate verification.


### Crypto / Bybit migration authority

The repository originated from MT5 and may still contain MT5-era instructions and code. Do not assume MT5 is active and do not assume Bybit migration is complete.

Before market-data, execution, risk, position, order or persistence work, establish from executable code:
- strategy/decision owner;
- market-data owner;
- execution owner;
- risk/sizing owner;
- durable state owner;
- active runtime entrypoint;
- whether MT5 paths are active, transitional, legacy, test-only, duplicated or unreachable;
- whether Bybit paths are active, partial, demo-only, planned or unreachable.

Create `.crypto-orchestrator/current/MIGRATION_CONTRACT.md` when the distinction matters.

For Bybit:
- default delegated mode is Offline;
- Demo mutation requires `Demo authorization: YES` and `-ExchangeMode Demo`;
- use `https://api-demo.bybit.com` for Demo REST mutation;
- never perform automated real-money/mainnet mutation;
- do not use Testnet as a substitute for the requested Demo mode;
- preserve strategy intent while adapting provider mechanics;
- verify category, symbol, tick/qty rules, minimums, position mode/index, reduce-only, TP/SL, order/fill lifecycle, retries, deduplication, reconnect, server time, fees/funding and balance semantics where relevant.


# END DUAL-OCG-ORCHESTRATION

