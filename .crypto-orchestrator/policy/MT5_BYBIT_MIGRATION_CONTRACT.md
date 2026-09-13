# MT5 -> Bybit migration contract

Before migration-sensitive edits, establish executable runtime authority.

Classify relevant paths:
- ACTIVE_AUTHORITY
- ACTIVE_ADAPTER
- TRANSITIONAL_DUAL_PATH
- LEGACY_REFERENCE
- TEST_ONLY
- PLANNED
- UNREACHABLE
- UNKNOWN

For each behavior changed, classify:
- PRESERVE_INTENT
- PROVIDER_ADAPTATION
- INTENTIONAL_STRATEGY_CHANGE
- BUG_FIX
- UNKNOWN_REQUIRES_DECISION

Do not preserve an MT5 implementation accident merely because it is old.
Do not bury Bybit transport mechanics inside strategy logic unless the existing architecture deliberately requires it.

Risk-per-trade, exposure caps, stop/target meaning, sizing, leverage assumptions, hedge/netting behavior and partial-close semantics must not drift silently.
