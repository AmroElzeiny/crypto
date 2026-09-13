# Bybit exchange safety

## Supported modes

### Offline
Default.
No authenticated exchange mutation.

Use:
- unit tests;
- mocked provider responses;
- deterministic fixtures;
- public/read-only market metadata when needed.

### Demo
Allowed only when:
- the user explicitly requests Demo verification;
- the mission contains `Demo authorization: YES`;
- delegation uses `-ExchangeMode Demo`;
- the worker proves the configured REST mutation host is `https://api-demo.bybit.com`.

Bybit Demo is not Testnet.

### Real money
Automated real-money/mainnet mutation is not supported by this orchestrator.

Agents must not automatically place/amend/cancel real orders, change live leverage/margin/position mode, transfer/withdraw assets, or rotate permissions.

## Secrets
Never read or print secret values.
A mission may check key names or set/unset state only through a safe redacted mechanism.

## Order evidence
A successful create-order acknowledgement is not proof of final execution.
Where relevant verify the asynchronous lifecycle through order/execution/position state.

## Boundary invariants
Inspect as applicable:
- `category`;
- symbol normalization/status;
- `tickSize`;
- quantity step/min/max/min notional;
- decimal rounding direction;
- Spot base/quote quantity semantics;
- derivatives quantity;
- one-way vs hedge mode and `positionIdx`;
- open/close side;
- `reduceOnly`;
- TP/SL/trigger semantics;
- unique `orderLinkId`;
- acknowledgement vs order state vs fills;
- partial/multiple fills;
- retry/idempotency/deduplication;
- rate limits/backoff;
- REST/WebSocket reconciliation;
- reconnect/resubscribe/stale state;
- server/UTC time;
- fees/funding/realized PnL;
- wallet/equity/margin semantics.

Do not silently change strategy intent while adapting provider mechanics.
