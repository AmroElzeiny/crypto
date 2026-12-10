# Bybit Spot authority service

See [Bybit PO3 volume and historical replay](../docs/bybit_po3_volume_research.md)
for the executed-volume stage settings, public candle import, offline Python
backtesting and performance PDFs.

This package implements the Part 1 boundary without porting PO3, FVG, setup,
indicator, or AI strategy logic out of MT5.

Runtime flow:

1. Python selects active, quote-matched `Trading` Spot instruments from the
   deduplicated 24-hour gainer, loser, and quote-turnover rankings.
2. Public REST history and public WebSocket ticker/M1 kline events are written
   atomically to the MT5 Common Files bus.
3. `BybitBridge.mqh` creates `BYBIT_<symbol>` custom symbols, imports M1 rates,
   publishes executable ticks, and rejects stale, invalid, duplicate, or
   out-of-order state.
4. The existing MT5 strategy and AI pipeline operate on normal custom-symbol
   `CopyRates` history. A final approved long plan is written to
   `bybit/execution_requests`; MT5 never submits a broker order in Bybit mode.
5. Python validates identity, reconciled account state, metadata, balances,
   risk, and native protection before submitting a Spot limit BUY.
6. Private order/execution WebSocket events are live authority. SQLite stores
   identity-bound requests, orders, executions, fees, inventory, and protection;
   REST is used for startup and reconnect reconciliation.

Run from the `python` directory after copying the Bybit block from
`bybit_spot_env.example` into `.env` and setting credentials outside version
control:

```powershell
python -m pip install -r bybit_spot/requirements.txt
python -m bybit_spot.service
```

`EXECUTION_VENUE=MT5` leaves the existing execution path unchanged.
`EXECUTION_VENUE=BYBIT` is Spot-only, long-only, and requires the EA input
`InpExecutionVenue=PO3_EXECUTION_BYBIT`; the fresh cross-process venue contract
causes startup to fail if the two selections disagree.

Market BUY is deliberately rejected before exposure. The current documented
Spot create-order contract supports attached native TP/SL on limit entries but
does not document a safe post-fill native OCO creation flow for a market BUY.
