# R1 evidence — kline cache rejected on every service start (run 20260913T014753Z-80ccc16c)

## Reproducer

Read-only, never touched `PO3_AI_BUS`:
- deployed cache copied to a temp dir, loaded through the production
  `MarketDataBridge.load_history_cache`;
- public unauthenticated `GET https://api.bybit.com/v5/market/kline?category=spot&symbol=AAVEUSDT&interval=1&limit=1000`;
- parsed through the production `parse_rest_kline`;
- same window math as `fetch_m1_delta`;
- script: `.crypto-orchestrator/runs/20260913T014753Z-80ccc16c/repro_r1.py`

Result (2026-09-13):
```
cached bars: 180000  first=1778464200000 last=1789264140000
rest rows: 1000  anchor last_kept=1789264080000  window_start=1789204260000
rest_overlap count: 998
MISMATCH 1789263720000 | low: cached=Decimal('126.29') rest=Decimal('126.25');
                          close: cached=Decimal('126.29') rest=Decimal('126.25');
                          volume: cached=Decimal('6.0435') rest=Decimal('10.6737');
                          turnover: cached=Decimal('763.297388') rest=Decimal('1347.906372')
MISMATCH 1789264020000 | high: cached=Decimal('126.29') rest=Decimal('126.33');
                          close: cached=Decimal('126.29') rest=Decimal('126.32');
                          volume: cached=Decimal('0.119') rest=Decimal('6.3186');
                          turnover: cached=Decimal('15.027915') rest=Decimal('798.151538')
mismatch_count= 2  missing_in_cache= 0  cache_only_traded= 0
fetch_m1_delta raised: HistoryCacheInvalid cache_overlap_mismatch
```

Differing minutes (UTC): `1789263720000` = 01:42:00, `1789264020000` = 01:47:00.
Fields that differ: `low`, `close`, `volume`, `turnover` (and `high` at 01:47).
`open`, `high` (at 01:42) and `confirmed` are identical. The cached values are
*lower-volume, narrower-range snapshots* of the minute — not a representation
difference: `volume`/`turnover` are strictly smaller and the close is a price
the minute had not yet reached. Decimal equality is by value, so `str`/precision
round-tripping in the CSV reader/writer is NOT the cause (a round-trip test is
still required by R3 and passes).

## Root cause (proven, not assumed)

The deployed cache was written three times; `AAVEUSDT.live.json` shows
`history_generation: 3` (bootstrap + 2 resyncs), and the meta was written at
`1789264148421` (= 01:49:08). The three persisted tails were minutes
01:42, 01:47 and 01:49, which are exactly the two mismatching minutes plus the
newest (dropped by `fetch_m1_delta`).

Mechanism:
1. Bybit's `/v5/market/kline` newest row is the **in-progress minute**.
   `parse_rest_kline` unconditionally sets `confirmed=True`, so the forming
   minute is indistinguishable from a closed one.
2. `fetch_m1_history` (bootstrap) persists that forming minute as the newest
   cache bar. For AAVEUSDT the bootstrap's first page was fetched at 01:42:xx,
   so its newest bar is 01:42 holding only trades up to 01:42:xx; the write
   happened later (213 s of pagination), but the bar value was frozen.
3. `MarketDataBridge.resync` sets `after_ms = state.history[-1].start_ms` and
   `fetch_m1_since` returns only `bar.start_ms > after_ms` (market_data.py
   lines 458-465, 178). So a resync **appends strictly newer bars and never
   refetches the previous newest**. The 01:42 partial snapshot therefore became
   an interior bar, permanently stale; resync at 01:47 froze 01:47 the same
   way; resync at 01:49 produced the current last bar.
4. `fetch_m1_delta` drops only the single newest bar (`cached[:-1]`), so the
   interior stale snapshots (01:42, 01:47) still trip the overlap identity
   check and the cache is rejected on every start.

Note: the WebSocket path (`on_kline`) never writes history — it only updates
`state.last_kline`/`live.json`. The mission's "written by the live WebSocket
path" hypothesis is **falsified**; the producer is `resync`'s one-sided append
of REST forming minutes.

Pre-fix simulation of the exact 3-write timeline with production functions
(`sim_pre_fix.py`), output:
```
after bootstrap: [(120000, 1), (180000, 1)]
after resync   : [(180000, 1), (240000, 1)]        <- 180000 frozen at partial 1
WARNING kline_cache_invalid ... reason=cache_overlap_mismatch ... action=full_fetch
after restart  : rest_full
```
(all volumes `Decimal`)
