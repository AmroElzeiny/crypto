# Lane WP-A - Port the OpenCode Go provider path from the MT5 sibling repository

You are a write-capable implementation worker in the crypto repository (your --dir).
The architect (Claude) supervises; your diff and every test will be re-run independently.
Read first: CLAUDE.md (sections Personal engineering orchestration and Exchange safety),
python/CLAUDE.md, and .crypto-orchestrator/current/MISSION.md rows O1, O2, O3.
Never read a large file whole (python/ai_gate.py and python/ai_provider.py are several
hundred KB): use grep and ranged reads.

## Reference (read-only)
.crypto-orchestrator/runs/20260912T-mission-b/reference/mt5/ holds byte copies of the MT5
sibling's python/opencode_routing.py, ai_provider.py, ai_gate.py, po3_env.py,
openai_usage_logger.py, tests/test_opencode_provider_contract.py and MQL Config.mqh.
Never write anywhere under ..\MT5 - the copies are your only source for the MT5 logic.

## Goal
AI_PROVIDER_SELECT=opencode must behave in this repository exactly as it does in MT5:
- a routed provider with three legs: Muse (OpenAI Responses dialect over OpenCode Go),
  Qwen (Anthropic Messages dialect over OpenCode Go), and the fallback leg = RemoteAPIProvider
  on the OpenAI key running gpt-5.6-luna with reasoning_effort=low and service_tier=flex;
- classify_importance routing: directing off -> Muse then fallback; important -> Qwen;
  critical -> fallback directly;
- at most one fallback per request, skipped when the deadline cannot start another attempt;
- a malformed or schema-invalid OpenCode answer goes to the fallback and is never re-asked of
  the same model; the fallback answer is validated too;
- the log tags [opencode_routing], [opencode_fallback], [opencode_fallback_completed] and
  [opencode_call_completed] exactly as MT5 emits them.

## Files you may change
- python/opencode_routing.py (new - copy the reference; change only what this repo requires)
- python/ai_provider.py
- python/po3_env.py
- python/ai_gate.py - ONLY provider selection, provider config fields, env parsing and
  validation, provider construction (_build_provider or equivalent), provider-mode sets and
  the active-config banner. Nothing else in this file.
- python/openai_usage_logger.py
- python/tests/test_opencode_provider_contract.py (new - port of the reference test)
Nothing else. Do NOT touch python/bybit_spot/*, any .mqh or .mq5 file (the MQL constant
AI_PROVIDER_MODE_OPENCODE = OPENCODE_API and its AiProviderModeIsTradeable branch are already
in MT5_PO3_Codex Include/Config.mqh), decision_integrity.py, decision_evidence.py,
evidence_catalog.py, compatibility_manifest.py, family_context.py, any contract version
constant, or python/.env* (you cannot read them; the architect edits .env.example).
Other workers are editing python/bybit_spot/* and the MQL files right now: never revert or
reformat their changes and never run a git command that changes the working tree or index.

## Required method
1. Diff reference/mt5/ai_provider.py against python/ai_provider.py and enumerate every
   OpenCode-related symbol MT5 has and we lack. At minimum: PROVIDER_MODE_OPENCODE and its
   membership in PROVIDER_MODES_TRADING; the schema_repair_attempts class attribute on
   RemoteAPIProvider (MT5 around line 1246) and every place MT5 consumes it instead of a
   hard-coded repair count; the _wire_responses_kwargs hook (MT5 around line 1248) and its call
   site in the Responses request path; OpenCodeTransportError; _OpenCodeMessagesClient;
   OpenCodeResponsesProvider; OpenCodeMessagesProvider; OpenCodeRoutedProvider (MT5 around
   lines 2625-3539); the from opencode_routing import line.
   Our ai_provider.py has diverged from MT5 in unrelated places (admission-retry helpers on the
   base class, resubmit_ambiguous_transport_failures, and more). Port the OpenCode additions
   ONTO OUR FILE. Never replace our file with MT5's and never regress an existing provider.
   Where an OpenCode class relies on a base hook we lack, add the hook with a default that
   leaves RemoteAPIProvider, LocalOpenAICompatibleProvider and OpenRouterProvider wire shapes
   byte-identical (the ported test test_existing_openai_and_openrouter_wire_shapes_are_unchanged
   pins this).
2. Same discipline for po3_env.py (PROVIDER_SELECT_OPENCODE = opencode, resolve and peek accept
   it, PROVIDER_SECRET_KEYS for opencode = exactly MT5's set, excluded_secret_keys consistent),
   openai_usage_logger.py (BILLED_PROVIDER_MODES and any OpenCode usage or pricing branch), and
   ai_gate.py (config fields around MT5 529-554; env parsing and validation around 580-1030,
   including OPENAI_API_KEY being required for the fallback leg and effort/tier validation;
   is_opencode_provider around 1050; opencode_routing_policy around 1054; banner around
   1190-1214; construction around 1367-1437). Our ai_gate.py is a Bybit fork that differs
   heavily from MT5: port by meaning, not by line number. Also check every place that
   enumerates provider modes or provider selects (for example a response validator using
   PROVIDER_MODES_TRADING, validate-runtime reporting, usage logging) and include opencode.
3. Port the test file. Keep every test and every assertion. Adapt only imports and
   repository-specific paths (MQL_STAGE from test_governance_contracts exists here too). If an
   assertion encodes something that genuinely differs in this repository, change it to this
   repository's equivalent and explain why in your final message. Never skip, xfail or delete
   a test.

## Defaults - must equal the MT5 production .env (all non-secret)
OPENCODE_GO_BASE_URL=https://opencode.ai/zen/go/v1
OPENCODE_MUSE_MODEL=muse-spark-1.3-contributor
OPENCODE_QWEN_MODEL=qwen3.8-flash
OPENCODE_MUSE_REASONING_EFFORT=high
OPENCODE_MUSE_REASONING_TOKEN_RESERVE=24000
OPENCODE_CALL_DIRECTING=false
OPENCODE_CRITICAL_RULE_SCORE=8.5
OPENCODE_IMPORTANT_RULE_SCORE=0.0
OPENCODE_IMPORTANCE_FORCE=(empty)
OPENCODE_FALLBACK_MODEL=gpt-5.6-luna
OPENCODE_FALLBACK_REASONING_EFFORT=low
OPENCODE_FALLBACK_SERVICE_TIER=flex
OPENCODE_TIMEOUT_SEC=900
OPENCODE_MAX_OUTPUT_TOKENS=25000
OPENCODE_CONTEXT_BUDGET_TOKENS=131072
OPENCODE_PARALLELISM=3
OPENCODE_ANTHROPIC_VERSION=2023-06-01
OPENCODE_ENABLE_THINKING=false
OPENCODE_THINKING_BUDGET_TOKENS=0
If MT5's in-code default differs from this list, keep MT5's in-code default and report the
difference (the .env overrides it at runtime).

## Acceptance - run from python\ with the venv interpreter, one pytest process at a time
1. .\.venv\Scripts\python.exe -m pytest -q -p no:randomly tests/test_opencode_provider_contract.py tests/test_openrouter_provider_contract.py
   -> 0 failures. (Right now test_openrouter_provider_contract fails only because MQL already
   accepts OPENCODE_API and Python does not yet - your port fixes it.)
2. .\.venv\Scripts\python.exe -c "import ai_gate, ai_provider, opencode_routing, po3_env"
3. The full suite once at the end: .\.venv\Scripts\python.exe -m pytest -q -p no:randomly
   Report exact counts. A failure in a file you did not touch belongs to another lane: quote
   it, do not fix it.
Do not pass --timeout to pytest (unsupported). Make no network call.

## Final message (required)
Files changed, one line each; every ported symbol; exact test counts from the command output;
any assertion you adapted and why; anything you could not port.
