# Bybit PO3 volume and historical replay

## Import coins and run a report

Run from the repository's `python` directory. History import uses public Bybit market endpoints. Replay runs in Python and can read a saved import without network or account credentials.

```powershell
python -m pip install -r bybit_spot/backtesting/requirements.txt
python -m bybit_spot.backtest prepare --symbols DOGE PEPE --market spot --quote USDT --start 2025-09-15 --end 2025-11-15 --output .\research\coins
python -m bybit_spot.backtest run --history .\research\coins --period M15 --train-days 28 --test-days 14 --fee-bps 10 --slippage-bps 5 --output .\research\study
```

The end date is exclusive and all dates are UTC. The importer adds 14 days of warmup by default. Configure a longer warmup when the timeframe, multi-candle windows or relative-volume lookback require it. The import manifest records the requested and observed minutes, gaps, unavailable instruments, symbol metadata, product and volume unit, and a digest of each imported series.

Use `--theme meme --category-source coingecko` to enumerate the latest available meme category and intersect it with Bybit Spot by exchange coin ID. Use `--theme meme --catalog dated-categories.json` for a historical category universe defined in your dated snapshot. Plain `--theme meme` uses the supplied starter set. The resolver matches the requested quote and records unavailable, unidentified or ambiguous pairs. Historical delistings and past membership can differ from today's exchange inventory.

```json
{
  "categories": {
    "meme": {
      "as_of": "2025-09-15",
      "source": "Dated category export",
      "symbols": ["DOGE", "PEPE"]
    }
  }
}
```

The historical importer supports Spot, linear and inverse candle data. Spot replay opens longs. On a linear USDT perpetual import, replay opens longs and shorts, with one simulated position per symbol. Select `--side long` or `--side short` to test one direction. `--side both` is the perpetual default. Pass the venue's exact contract symbol. For example, Bybit's USDT perpetual for PEPE is `1000PEPEUSDT`. Re-import older linear snapshots to record the contract type and settlement coin.

```powershell
python -m bybit_spot.backtest prepare --market linear --symbols ETHUSDT --start 2026-10-01 --end 2026-12-10 --output .\research\eth_perpetual_history
python -m bybit_spot.backtest run --history .\research\eth_perpetual_history --period M15 --side both --fee-bps 0 --slippage-bps 0 --output .\research\eth_perpetual_replay
```

Short signals mirror the long PO3 sequence with a buy-side sweep and bearish reaction, displacement, structure break and FVG. The same volume rules apply to both. Short entries sell and exits buy back. Stops are above the short entry and targets are below it. The report shows trade counts and net P&L by direction. The perpetual research model caps entry notional at available simulated capital and omits funding and exchange liquidation mechanics. Inverse contract volume uses the quote coin. Spot and linear use base coin volume. Streams remain independent.

## Price and volume settings

The eight default profiles compare the volume-disabled baseline, isolated sweep, reaction and displacement requirements, combined hard and soft filters, percentile filters, and strong displacement after a quiet sweep. Add `--variants custom --parameters parameters.json` for an explicitly configured study or `--grid grid.json` to append independent parameter combinations. Price inputs include `lookback`, `swing_span`, `minimum_displacement_atr`, `minimum_displacement_body`, `max_setup_bars`, `max_fvg_age`, `stop_buffer_bps`, `target_rr`, `risk_fraction` and `score_floor`.

```json
{
  "target_rr": 1.75,
  "risk_fraction": 0.005,
  "InpPO3VolumeLookback": 48,
  "InpPO3SweepVolumeMode": 3,
  "InpPO3ReactionVolumeMode": 1,
  "InpPO3DisplacementVolumeMode": 3,
  "InpPO3DisplacementMinRVOL": 1.5
}
```

The same input names select the four baseline methods. Use 0 for SMA, 1 for EMA, 2 for median and 3 for trimmed mean. Grid keys accept lists. Supported requested lookbacks include 20, 30, 48, 72, 96, 144 and 200. A 20-observation experiment needs an explicit minimum of 20 or fewer. The strict preset starts with at least 30 valid observations.

```json
{
  "InpPO3VolumeLookback": [20, 30, 48, 72, 96, 144, 200],
  "InpPO3VolumeMinSamples": [20, 30],
  "InpPO3VolumeBaseline": [0, 1, 2, 3]
}
```

Use the `InpPO3<Stage>VolumeMode` inputs for `Accumulation`, `Sweep`, `Reaction`, `Displacement`, `Retracement` and `Entry`. Mode values are 0 disabled, 1 observation only, 2 soft filter and 3 hard filter. Accumulation and retracement use a maximum. The other stages use a minimum. Set a relative or percentile threshold to `-1` to leave it inactive. A stage can use both cutoffs. The positive `InpPO3VolumeReward` and `InpPO3VolumePenalty` magnitudes apply at most once to a candidate, even when stages share candles.

| Stage | Window | Experimental RVOL |
|---|---|---|
| Accumulation | Closed dealing-range bars preceding the sweep | Maximum 1.0 |
| Liquidity sweep | Confirmed sweep candle | Minimum 1.2 |
| Reaction | First directional response between sweep and displacement confirmation | Minimum 1.3 |
| Displacement | Confirmed impulse including its closed follow-through when present | Minimum 1.5 |
| Retracement | FVG formation close through first completed zone touch | Maximum 1.0 |
| Entry confirmation | Closed confirming price candle following FVG formation | Minimum 1.2 |

Baseline observations are same-duration cumulative windows ending before the event starts. The rolling lookback counts preceding window starts, one completed timeframe bar apart. A two-bar event uses corresponding two-bar sums. A missing minute invalidates every observation that crosses it. Missing historical windows are counted, confirmed zero is retained, and fewer than the required valid observations fails closed in hard mode. A zero denominator has no RVOL. Median and trimmed mean offer explicit robust alternatives to SMA and EMA. Nonfinite values, a missing or stale feed and unconfirmed events cannot pass hard mode.

## Evidence and execution boundary

The Bybit service writes unquantized executed M1 trade volume in a versioned binary series and a confirmed WebSocket tail. Backfilled price-only minutes are marked missing for volume. Live PO3 stage checks use the original volume stream ahead of the AI request and recheck at execution. The payload includes the measured volume, baseline, relative volume, percentile, sample count, data quality, acceleration, anomaly and explicit per-stage decisions. The gate rejects a hard-failed payload before contacting its AI provider. The supplied `po3_strict_volume.set` enables hard validation for sweep, reaction and displacement. The existing strategy defaults leave the new stages disabled for compatibility. Live diagnostic lines use the `[PO3_STAGE_VOLUME]` prefix followed by JSON.

Python replay uses the repository's price-sequence validator helpers and matches the live stage-volume calculation contract. The production scanner still supplies the live strategy events in this checkout. Its other setup families, order models and AI approvals are outside this report's replay coverage. Replay never starts a terminal, imports execution credentials or starts the Bybit order service. The existing authenticated Bybit execution adapter remains the owner of Demo Spot submissions and wallet reconciliation.

Report files include `performance.pdf`, machine-readable `performance.json`, the run manifest, fill and opportunity ledgers, and per-candidate volume diagnostics. Trade fills use the first eligible M1 open after a closed signal. If the stop and target are both crossed in the same M1 bar, the stop gets priority. The PDF reports cost-adjusted profits, profit factor, expectancy, realized drawdown, daily Sharpe and Sortino, opportunity rejections, matched profitable baseline setups, market regimes and train-only walk-forward configuration selection. Fee and slippage defaults are simulation assumptions. Actual trading fills and account balances are unmeasured.

Project OpenCode resolves DeepSeek V4.1 Flash Free as `opencode/deepseek-v4.1-flash-free`. The workspace's OpenCode Go routing is separate. Its DeepSeek V4.1 Flash model has the ID `opencode-go/deepseek-v4.1-flash`. The current Go credential returned an expiration error. The trading gate's active provider credentials were not edited.

## Verification on Bybit history

The sample used public DOGEUSDT and PEPEUSDT candles from 15 September 2025 to 15 November 2025 UTC, with the end excluded. Both imports contained 108,000 observed M1 candles including 14 warmup days, with zero missing minutes. The M15 comparison completed 80 symbol, configuration and date-window runs. At 10 basis points of fees and 5 of slippage per side, the volume-disabled baseline closed 32 trades for -355.66 USDT. The experimental combined hard profile closed eight for +59.68 USDT on the full window. The train-only ranking selected the original profile in both held-out windows, where it recorded -30.85 and -102.28 USDT. These two selected assets and five date windows provide implementation evidence. They are an insufficient sample to establish reliable outperformance.

The full Python suite passed 1,535 tests and 604 subtests, with 12 skips. The focused run including the current category resolver and Bybit Spot integration passed 75 tests. Independent digest and numeric checks matched all 216,000 source volume observations to their binary counterparts. The production Demo adapter was exercised by mocked tests. No private funding, order submission or unattended account action was used for this study.

The supplied meme catalog resolved all 21 of its symbols against current Bybit Spot USDT instruments. The public CoinGecko category and exchange ticker endpoints returned valid samples. The end-to-end attempt to enumerate the entire remote category was stopped after its extended runtime. The reported performance study covers the two named symbols.

Primary references. [Bybit kline API](https://bybit-exchange.github.io/docs/v5/market/kline) · [Bybit instruments](https://bybit-exchange.github.io/docs/v5/market/instrument) · [Bybit Demo](https://bybit-exchange.github.io/docs/v5/demo) · [CoinGecko category filter](https://docs.coingecko.com/reference/coins-markets) · [CoinGecko exchange ticker identities](https://docs.coingecko.com/reference/exchanges-id-tickers) · [OpenCode Console models](https://opencode.ai/docs/console/models/) · [OpenCode Go models](https://dev.opencode.ai/docs/go/).
