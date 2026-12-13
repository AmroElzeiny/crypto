"""Create causal, anonymizable signal snapshots from verified exchange data."""

from bisect import bisect_left
from collections import defaultdict
from functools import lru_cache
import json
import numpy as np

from bybit_spot.backtesting.robust_asymmetric import FULL, epoch
from bybit_spot.backtesting.robust_asymmetric_ai import decision_key
from bybit_spot.backtesting.robust_config import fingerprint, write_compressed_json
from bybit_spot.backtesting.robust_signals import select_universe
from bybit_spot.io import atomic_write_json

from replay_study import HISTORY, ROOT, original_baselines, verified_signals

STAGES = ('accumulation', 'liquidity_sweep', 'reaction', 'displacement', 'retracement')
STEP = 900


def rounded(value):
    return round(float(value), 7) if value is not None and np.isfinite(value) else None


@lru_cache(maxsize=None)
def market(symbol, native):
    path = HISTORY/'history'/symbol/(native+'.history.csv')
    with path.open() as stream:
        width = len(stream.readline().split(','))
    candles = np.loadtxt(path, delimiter=',', usecols=(0, 1, 2, 3, 4, width-2))
    start = int(candles[0, 0])//STEP*STEP
    end = int(candles[-1, 0])//STEP*STEP+STEP
    idx = ((candles[:, 0]-start)//60).astype(int)
    minutes = np.full(((end-start)//60, 5), np.nan)
    minutes[idx] = candles[:, 1:]
    m = minutes.reshape(-1, 15, 5)
    bars = np.column_stack((m[:, 0, 0], m[:, :, 1].max(axis=1), m[:, :, 2].min(axis=1),
                            m[:, -1, 3], m[:, :, 4].sum(axis=1)))
    valid = np.isfinite(m).all(axis=(1, 2))
    bars[~valid] = np.nan
    funding_path = ROOT.parent/'source_audit'/symbol/'funding.json'
    funding = sorted((int(r['fundingRateTimestamp'])//1000, float(r['fundingRate']))
                     for r in json.loads(funding_path.read_text()))
    return start, bars, tuple(t for t, _ in funding), tuple(r for _, r in funding)


def values_before(bars, end, count):
    if end < count:
        return None
    result = bars[end-count:end]
    return result if np.isfinite(result).all() else None


def momentum(bars, end, count):
    x = values_before(bars, end, count+1)
    return rounded(x[-1, 3]/x[0, 3]-1) if x is not None else None


def stage_evidence(name, stage, bars, start, index, atr, sign):
    if stage['start'] is None or stage['last_start'] is None:
        return None
    lo = (stage['start']-start)//STEP
    hi = (stage['last_start']-start)//STEP+1
    if not 0 <= lo < hi <= index:
        raise ValueError('stage used unavailable candle')
    event = values_before(bars, hi, hi-lo)
    if event is None:
        return None
    history = values_before(bars, lo, 48)
    volume = event[:, 4]
    volume_ref = None if history is None or not history[:, 4].mean() else history[:, 4]
    measure = np.max if stage['maximum'] else np.mean
    observed = float(measure(volume))
    span = float(event[:, 1].max()-event[:, 2].min())
    first, last = event[0], event[-1]
    result = {
        'bars': hi-lo, 'bars_since_end': index-hi,
        'range_atr': rounded(span/atr) if atr else None,
        'net_move_atr': rounded(sign*(last[3]-first[0])/atr) if atr else None,
        'body_fraction': rounded(np.mean(abs(event[:, 3]-event[:, 0])/np.maximum(event[:, 1]-event[:, 2], 1e-30))),
        'close_rejection_fraction': rounded((last[3]-last[2] if sign > 0 else last[1]-last[3])/(last[1]-last[2])) if last[1]>last[2] else None,
        'rvol': rounded(stage['rvol'] if stage['rvol'] is not None else observed/volume_ref.mean() if volume_ref is not None else None),
        'volume_percentile': rounded(stage['historical_percentile'] if stage['historical_percentile'] is not None else 100*np.mean(volume_ref <= observed) if volume_ref is not None else None),
        'volume_acceleration': rounded(stage['volume_acceleration']),
        'volume_anomaly': rounded(stage['anomaly_score']),
        'volume_mean_ratio': rounded(volume.mean()/volume_ref.mean()) if volume_ref is not None else None,
    }
    if name == 'liquidity_sweep':
        prior = values_before(bars, lo, 20)
        if prior is not None and atr:
            extreme = float(prior[:, 2].min() if sign > 0 else prior[:, 1].max())
            swept = float(event[:, 2].min() if sign > 0 else event[:, 1].max())
            result['sweep_depth_20bar_atr'] = rounded(sign*(extreme-swept)/atr)
    return result


def snapshot(signal, own, btc, peers, config):
    start, bars, times, rates = own
    stamp = signal['time']
    index, remainder = divmod(stamp-start, STEP)
    if remainder or index <= 0 or not np.isfinite(bars[index-1]).all():
        raise ValueError('invalid signal-time candle alignment')
    close = float(bars[index-1, 3])
    atr = signal['atr']
    sign = 1 if signal['side'] == 'long' else -1
    stages = {name: stage_evidence(name, signal['stage_metrics']['stages'][name], bars, start, index, atr, sign)
              for name in STAGES}
    lookback = values_before(bars, index, 49)
    trend_window = values_before(bars, index, 16)
    btc_index = (stamp-btc[0])//STEP
    btc_window = values_before(btc[1], btc_index, 97)
    funding_idx = bisect_left(times, stamp)
    stop_frac = sign*(close-signal['stop'])/close
    past_range = values_before(bars, index, 97)
    corr = None
    if btc_window is not None and past_range is not None:
        x, y = (np.diff(np.log(w[:, 3])) for w in (past_range, btc_window))
        if x.std() and y.std():
            corr = float(np.corrcoef(x, y)[0, 1])
    correlation_peers = []
    daily_boundary = stamp//86400*86400
    daily_closes = []
    for symbol, (first, series, _, _) in peers.items():
        pos = (daily_boundary-first)//STEP
        if pos < 31*96:
            continue
        sample = series[pos-30*96-1:pos:96, 3]
        if len(sample) == 31 and np.isfinite(sample).all():
            daily_closes.append((symbol, np.diff(np.log(sample))))
    own_daily = next((r for symbol, r in daily_closes if symbol == signal['symbol']), None)
    if own_daily is not None and own_daily.std():
        correlation_peers = [float(np.corrcoef(own_daily, other)[0, 1]) for symbol, other in daily_closes
                             if symbol != signal['symbol'] and other.std()]
    displacement, retracement = stages['displacement'], stages['retracement']
    liquidity = rounded((max(trend_window[:, 1])-close if sign > 0 else close-min(trend_window[:, 2]))/atr) if trend_window is not None and atr else None
    data = {
        'direction': signal['side'], 'coin_adx': rounded(signal['adx']), 'atr_fraction': rounded(signal['volatility']),
        'higher_timeframe_bias': signal['htf_trend'], 'market_structure': signal['market_structure'],
        'coin_return_1h': momentum(bars, index, 4), 'coin_return_4h': momentum(bars, index, 16),
        'coin_return_24h': momentum(bars, index, 96), 'btc_return_4h': momentum(btc[1], btc_index, 16),
        'btc_return_24h': momentum(btc[1], btc_index, 96), 'btc_return_correlation_24h': rounded(corr),
        'peer_max_daily_return_correlation_30d': rounded(max(map(abs, correlation_peers))) if correlation_peers else None,
        'peer_daily_return_correlation_above_075_count': sum(abs(x) >= .75 for x in correlation_peers) if correlation_peers else None,
        'setup_bars': signal['setup_bars'], 'deterministic_pattern_score': rounded(signal['score']),
        'recent_liquidity_proxy_atr': liquidity,
        'fvg_width_atr': rounded((signal['fvg_upper']-signal['fvg_lower'])/atr) if atr and signal['fvg_lower'] is not None else None,
        'fvg_age_bars': (stamp-int(signal['id'].split('|')[2]))//STEP-1,
        'buffered_stop_as_fraction_of_last_close': rounded(stop_frac),
        'estimated_round_trip_cost_to_close_stop': rounded(2*(config.fee_bps+config.slippage_bps)/10000/stop_frac) if stop_frac > 0 else None,
        'prior_funding_rates': [rounded(r) for r in rates[max(0, funding_idx-3):funding_idx]],
        'reaction_to_sweep_rvol': rounded(signal['stage_metrics']['reaction_to_sweep_rvol']),
        'retracement_to_displacement_rvol': rounded(retracement['rvol']/displacement['rvol'])
        if retracement and displacement and retracement['rvol'] is not None and displacement['rvol'] else None,
        'stages': stages,
    }
    if lookback is not None:
        moves, volumes = np.diff(np.log(lookback[:, 3])), lookback[1:, 4]
        data['realized_volatility_4h_to_12h'] = rounded(moves[-16:].std()/moves.std()) if moves.std() else None
        data['volume_price_divergence_proxy'] = rounded(np.corrcoef(abs(moves), volumes)[0, 1]) if moves.std() and abs(moves).std() and volumes.std() else None
        data['recent_normalized_returns_and_volumes'] = [[rounded(m), rounded(v/volumes.mean())] for m, v in zip(moves[-8:], volumes[-8:])] if volumes.mean() else None
    return data


def generate():
    original = original_baselines()['A'][0]
    selected = select_universe(json.loads((HISTORY/'resume_status.json').read_text()), 'A', 'M15', 'BOTH')
    all_signals = verified_signals(selected, original)
    left, right = map(epoch, FULL)
    unique = {decision_key(s): s for s in all_signals if left <= s['time'] < right and not s['rejection']}
    groups = defaultdict(list)
    for s in unique.values():
        groups[s['symbol']].append(s)
    markets = {row['contract']: market(row['contract'], row['history']['native_symbol']) for _, row, _, _ in selected}
    records = []
    for symbol, group in groups.items():
        for s in group:
            key = decision_key(s)
            payload = snapshot(s, markets[symbol], markets['BTCUSDT'], markets, original)
            records.append({'signal_id': key, 'decision_timestamp': s['time'], 'symbol': symbol,
                            'snapshot_sha256': fingerprint(payload), 'observables': payload})
    records.sort(key=lambda r: (r['decision_timestamp'], r['signal_id']))
    write_compressed_json(ROOT/'pretrade_snapshots.json.gz', records)
    atomic_write_json(ROOT/'snapshot_manifest.json', {'snapshots': len(records), 'sha256': fingerprint(records),
                      'first': records[0]['decision_timestamp'], 'last': records[-1]['decision_timestamp'],
                      'eligibility': 'All unique decision timestamps/PO3 IDs passing original price and hard-volume rules before portfolio admission and fill-dependent stop check.',
                      'funding_visibility': 'Settlements strictly before the signal. No subsequently settled rates.',
                      'provider_visibility': 'One normalized snapshot per request in randomized order. No instrument names, IDs, absolute times, prices, balances, or outcomes.',
                      'stop_proxy': 'Original already-buffered stop relative to last completed close. Never uses future entry fill.',
                      'funding_observations': 'Past settlements only. Upcoming prediction and order-book liquidity were unavailable.'})
    print('Snapshots:', len(records), flush=True)


if __name__ == '__main__':
    generate()
