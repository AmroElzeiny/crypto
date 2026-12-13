"""Forward-from-study-boundary, read-only Bybit data pickup and fixed-rule test."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from dataclasses import replace
import json
import math

import numpy as np

from bybit_spot.backtesting.robust_asymmetric import epoch
from bybit_spot.backtesting.robust_asymmetric_ai import decision_key, outcomes
from bybit_spot.backtesting.robust_config import file_hash, write_compressed_json
from bybit_spot.backtesting.robust_data import PublicData, load_marks
from bybit_spot.backtesting.robust_signals import prepare_signals, select_universe
from bybit_spot.io import atomic_write_json

from deterministic_rules import rule_passes
from replay_study import HISTORY, ROOT, load_inputs, original_baselines, replay, verified_signals
from snapshots import snapshot

START = '2026-12-10'
END = '2026-12-13'
DESTINATION = ROOT/'additional_2026'


def collect_one(details, start, end):
    symbol, metadata = details['contract'], details['history']
    folder = DESTINATION/'history'/symbol
    folder.mkdir(parents=True, exist_ok=True)
    api = PublicData(DESTINATION/'marks')
    trades = []
    for left in range(start, end, 60000):
        right = min(left+60000, end)
        page = folder/f'trades_{left}.json'
        if not page.exists():
            body = api.get('/v5/market/kline', category='linear', symbol=symbol, interval='1',
                           start=left*1000, end=right*1000-1, limit=1000)
            atomic_write_json(page, body)
        else:
            body = json.loads(page.read_text())
        rows = sorted(body['list'], key=lambda row: int(row[0]))
        if body.get('symbol') != symbol or body.get('category') != 'linear' or [int(r[0]) for r in rows] != [t*1000 for t in range(left, right, 60)]:
            raise ValueError(f'{symbol}: invalid or incomplete continuation kline page')
        for t, o, h, l, c, volume, turnover in rows:
            numbers = tuple(map(float, (o, h, l, c, volume, turnover)))
            opening, high, low, close, qty, value = numbers
            if not all(map(math.isfinite, numbers)) or not 0 < low <= min(opening, close) <= max(opening, close) <= high or min(qty, value) < 0:
                raise ValueError(f'{symbol}: invalid continuation OHLCV')
            trades.append((int(t)//1000, o, h, l, c, volume, turnover))
    mark = DESTINATION/'marks'/symbol/'marks.npy'
    if not mark.exists():
        mark = api.marks(symbol, start, end)
    load_marks(mark, start, end)
    funding_path = folder/'funding.json'
    if not funding_path.exists():
        funding = api.get('/v5/market/funding/history', category='linear', symbol=symbol,
                          startTime=start*1000, endTime=end*1000-1, limit=200)
        atomic_write_json(funding_path, {'list': funding['list']})
    validate_funding(folder, symbol, start, end)
    warmup = start-32*86400
    original = HISTORY/'history'/symbol/(metadata['native_symbol']+'.history.csv')
    if file_hash(original) != metadata['history_sha256']:
        raise ValueError('warm-up source hash mismatch')
    raw = folder/(metadata['native_symbol']+'.history.csv')
    with original.open(newline='') as source, raw.open('w', newline='') as output:
        writer = csv.writer(output)
        writer.writerows(row for row in csv.reader(source) if warmup <= int(row[0]) < start)
        writer.writerows(trades)
    digest = file_hash(raw)
    atomic_write_json(folder/'history.json', {'product': 'linear', 'symbols': {symbol: {
        **metadata, 'history_sha256': digest, 'warmup_source_sha256': metadata['history_sha256']}}})
    return {'symbol': symbol, 'bars': len(trades), 'mark_sha256': file_hash(mark), 'trade_with_warmup_sha256': digest,
            'funding_sha256': file_hash(funding_path), 'start': start, 'end_exclusive': end}


def validate_funding(folder, symbol, start, end):
    funding = {}
    for row in json.loads((folder/'funding.json').read_text())['list']:
        t = int(row['fundingRateTimestamp'])
        rate = float(row['fundingRate'])
        if row['symbol'] != symbol or t % 60000 or not start <= t//1000 < end or t//1000 in funding or not math.isfinite(rate):
            raise ValueError('invalid continuation funding rate')
        funding[t//1000] = rate
    if not funding or max(np.diff(sorted([start, *funding, end]))) > 86400:
        raise ValueError('continuation funding coverage gap')
    return funding


def collect():
    selected = select_universe(json.loads((HISTORY/'resume_status.json').read_text()), 'A', 'M15', 'BOTH')
    start, end = map(epoch, (START, END))
    recorded, failed = {}, {}
    with ThreadPoolExecutor(max_workers=8) as workers:
        futures = {workers.submit(collect_one, row, start, end): row['contract'] for _, row, _, _ in selected}
        for n, future in enumerate(as_completed(futures), 1):
            symbol = futures[future]
            try:
                recorded[symbol] = future.result()
            except (ValueError, RuntimeError, OSError) as error:
                failed[symbol] = str(error)
            if n % 5 == 0 or failed:
                print('Continuation:', n, 'verified', len(recorded), 'failed', len(failed), flush=True)
    atomic_write_json(DESTINATION/'market_manifest.json', {'verified': recorded, 'errors': failed,
                      'period_utc': [START, END], 'source': 'https://api.bybit.com',
                      'purpose': 'First completed days after the original dataset boundary, no threshold calibration on these dates.'})
    if failed:
        raise ValueError('Continuation portfolio needs complete contracts')


def backtest():
    config = {k: v[0] for k, v in original_baselines().items()}
    rules = json.loads((ROOT/'frozen_rules.json').read_text())
    rule = rules['fold3']['selected']
    recorded = json.loads((DESTINATION/'market_manifest.json').read_text())['verified']
    prior_assets, _, selected = load_inputs()
    start, end = map(epoch, (START, END))
    prior_signals = verified_signals(selected, config['B'])
    labels = outcomes(prior_assets, prior_signals, config['B'])
    results, signals, assets, markets = [], [], {}, {}
    for symbol in sorted(prior_assets):
        source = DESTINATION/'history'/symbol
        historical = prior_assets[symbol]
        manifest = recorded[symbol]
        metadata = json.loads((source/'history.json').read_text())['symbols'][symbol]
        source_csv = source/(metadata['native_symbol']+'.history.csv')
        if manifest['trade_with_warmup_sha256'] != file_hash(source_csv) or manifest['funding_sha256'] != file_hash(source/'funding.json'):
            raise ValueError('Continuation source integrity failure')
        built = prepare_signals(source, symbol, 'M15', config['A'], DESTINATION/'signal_cache')['signals']
        signals.extend(r for r in built if start <= r['time'] < end)
        raw = np.loadtxt(source_csv, delimiter=',')
        stamps = raw[:, 0].astype(int)
        prices = raw[stamps >= start, 1:5]
        marks, info = load_marks(DESTINATION/'marks'/symbol/'marks.npy', start, end)
        if info['sha256'] != manifest['mark_sha256']:
            raise ValueError('Continuation mark integrity failure')
        funding = {**historical.funding, **validate_funding(source, symbol, start, end)}
        # Retain 32 days of actual prices for the original 30-day exposure model.
        lead = 32*1440
        assets[symbol] = replace(historical, start=start-lead*60, trade=np.vstack([historical.trade[-lead:], prices]),
                                 mark=np.vstack([historical.mark[-lead:], marks]), funding=funding,
                                 provenance={**historical.provenance, 'continuation': manifest})
        units = raw[:, 1:6].reshape(-1, 15, 5)
        bars = np.column_stack((units[:, 0, 0], units[:, :, 1].max(axis=1), units[:, :, 2].min(axis=1),
                                units[:, -1, 3], units[:, :, 4].sum(axis=1)))
        ordered = sorted(funding)
        markets[symbol] = (int(stamps[0]), bars, ordered, [funding[t] for t in ordered])
    del prior_assets
    views = {decision_key(s): snapshot(s, markets[s['symbol']], markets['BTCUSDT'], markets, config['A'])
             for s in signals if not s['rejection']}
    write_compressed_json(DESTINATION/'pretrade_snapshots.json.gz', views)
    for name, settings in config.items():
        results.append(replay(name, 'supplemental_control', assets, signals, settings, (START, END), 'test', labels))
        if rule:
            results.append(replay(name, 'supplemental_frozen', assets, signals, settings, (START, END), 'test', labels,
                                  lambda s: rule_passes(rule, views[decision_key(s)]), rule))
    atomic_write_json(ROOT/'supplemental_results.json', {'period': [START, END], 'rule': rule, 'results': results,
                      'frozen_rules_sha256': file_hash(ROOT/'frozen_rules.json'), 'additional_pretrade_opportunities': len(views),
                      'designation': 'Short newly downloaded chronological extension, retrospective simulation. Not prospective paper trading or statistical confirmation.'})


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=('collect', 'test'))
    args = parser.parse_args()
    (collect if args.stage == 'collect' else backtest)()
