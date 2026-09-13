# Bybit spot scan path — runtime authority contract (2026-09-13)

## Active path established from code and live evidence

- **Strategy/decision owner:** `PO3_AIGate_ScannerEA` (deployed as
  `MQL5\Experts\CRYPTO_PO3_Codex`) in the FxPro terminal
  `0148BD5691B65B0F2157627A4231F3DE`, with `InpExecutionVenue=BYBIT`
  (`[execution_venue] venue=BYBIT bybit_category=spot mt5_broker_orders_enabled=false`).
  AI approval via `python/ai_gate.py` over the `PO3_AI_BUS` file bus.
- **Market-data owner:** `python -m bybit_spot.service` (`MarketDataBridge`, Bybit REST
  history + public WebSocket kline.1 / tickers / orderbook.1). It publishes
  `PO3_AI_BUS\bybit\active_universe.json`, `bybit\market\<SYM>.live.json`,
  `<SYM>.history.csv` and `PO3_AI_BUS\config\execution_venue.json`.
- **Market-data consumer:** `CRYPTO_PO3_Codex Include/BybitBridge.mqh` — reads the
  manifest, imports history/live into custom symbols `BYBIT_<SYM>`, and
  `LoadScanSnapshot` admits a symbol only when `active_universe`, `allow_new_entries`
  and `EntryReady` (history_ready, feed_healthy, `_ApplyLive` ok, derived bars
  M1>=5000, M15>=800, H1>=800, H4>=180, D1>=60, W1>=2) all hold.
- **Execution owner:** Python `BybitSpotExecutionAdapter` via execution-request
  artifacts; MQL never sends quantity. Not touched by this mission.
- **Risk/sizing owner:** Python, from the Bybit wallet. Not touched.
- **Durable state owner:** `BybitStateStore` at
  `PO3_AI_BUS\bybit\state\bybit_spot.sqlite3` (WAL). Read-only for this mission.
- **MT5 status:** strategy host and chart runtime only; MT5 broker orders disabled.
- **Bybit status:** active, Demo environment; public market data read-only.

## Boundary under repair

Python -> file bus -> MQL JSON contract (manifest field identity, per-clock freshness)
and Python's own kline ordering/health rules. Serialization stays `sort_keys=True`;
the consumer must read top-level fields by top-level identity.

## Semantics that must not drift

Risk, sizing, stop/target meaning, order lifecycle, orphan gate, the 180000-bar history
requirement, the derived-bar minimums, ticker/quote freshness bounds, the 120 s live-bar
boundary check. The only intended semantic change is the kline clock bound (R3), which
aligns with Bybit's documented 1-60 s kline push cadence.
