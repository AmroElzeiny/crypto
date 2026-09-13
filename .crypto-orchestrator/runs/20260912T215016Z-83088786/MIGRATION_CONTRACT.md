# Bybit manifest publication migration contract

## Active path established from code

- **Active runtime entrypoint:** `python -m bybit_spot.service`, whose `main()`
  builds `BybitConfig` and calls `BybitSpotService.run()` when the selected venue
  is BYBIT.
- **Strategy/decision owner:** the existing MT5/EA strategy remains the producer
  and consumer of the shared Bybit manifest; this Python service publishes
  deterministic venue and market-readiness facts only.
- **Market-data owner:** `BybitSpotService` via `MarketDataBridge` and Bybit REST/
  public WebSocket inputs.
- **Execution owner:** `BybitSpotExecutionAdapter`, reached only for execution
  request artifacts; this mission does not enter that path.
- **Risk/sizing owner:** the established strategy/execution-request contract;
  not touched by this mission.
- **Durable state owner:** `BybitStateStore` at the configured Bybit state DB;
  not touched by this mission.
- **Bybit status:** active local service path, with configured environment
  selection; no live or demo mutation authorized for this offline repair.
- **MT5 status:** the shared Common Files consumer path is transitional/active as
  a manifest reader; no MT5 source or compiled artifact changes are needed.

## Boundary under repair

The writer stages JSON in the shared directory and atomically replaces
`bybit/active_universe.json`. Windows can temporarily deny the replacement while
the MT5-side reader or another scanner has the target open. The repair must retain
the atomic handoff and surface persistent failures.
