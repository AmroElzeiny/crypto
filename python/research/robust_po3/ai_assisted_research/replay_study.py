"""Independent portfolio replays for the PO3 shadow research. Run from python/."""

import csv
import gzip
import hashlib
import inspect
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from bybit_spot.backtesting.robust_asymmetric import COSTS, FULL, bootstrap, epoch
from bybit_spot.backtesting.robust_asymmetric_ai import dynamic_universe, monthly_boundaries, outcomes
from bybit_spot.backtesting.robust_config import ResearchConfig, code_identity, file_hash, fingerprint, read_compressed_json
from bybit_spot.backtesting.robust_portfolio import replay_portfolio
from bybit_spot.backtesting.robust_research import load_assets
from bybit_spot.backtesting.robust_signals import select_universe
from bybit_spot.backtesting.robust_validation import SPLITS
from bybit_spot.io import atomic_write_json

_LOCATION = Path(__file__).resolve().parent
ROOT = Path('\\\\?\\'+str(_LOCATION)) if os.name == 'nt' else _LOCATION
PRIOR = ROOT.parent / 'm15_asymmetric_rr_optimization'
HISTORY = ROOT.parents[1] / 'year2026_39_perpetual_rvol1'
BASELINES = {'A': ('T08', 'A', .0025), 'B': ('T11', 'F', .0025), 'C': ('T11', 'F', .005)}
MODES = ('AI_OFF', 'AI_MARKET_REGIME', 'AI_PO3_QUALITY', 'AI_VOLUME_ANALYSIS',
         'AI_MARKET_STRUCTURE', 'AI_TRADE_QUALITY_SCORE', 'AI_RISK_ANALYSIS', 'AI_COMBINED_ANALYSIS')


def load_inputs():
    selected = select_universe(json.loads((HISTORY/'resume_status.json').read_text()), 'A', 'M15', 'BOTH')
    assets, audit = load_assets(HISTORY, ROOT.parent/'source_audit', selected, allow_current_tiers=True)
    if len(assets) != 37:
        raise ValueError('37 validated assets required')
    return assets, audit, selected


def original_baselines():
    with (PRIOR/'comparisons.csv').open(newline='', encoding='utf-8-sig') as stream:
        rows = list(csv.DictReader(stream))
    originals = {}
    for name, (test, universe, risk) in BASELINES.items():
        matches = [r for r in rows if (r['test'], r['universe'], float(r['risk'])) == (test, universe, risk)
                   and (r['mode'], r['phase'], r['cost']) == ('OFF', 'full', 'baseline')]
        row, = matches
        path = PRIOR/row['path']
        manifest = json.loads((path/'manifest.json').read_text())
        if manifest['parameters']['ai_filter'] != 'OFF':
            raise ValueError('Shadow study only accepts deterministic portfolio baselines')
        originals[name] = (ResearchConfig(**manifest['parameters']), path, manifest)
    return originals


def verified_signals(selected, config):
    old = original_baselines()['A'][2]['code']
    current = code_identity()
    def detector_sources(identity):
        return {key: value for key, value in identity['source_hashes'].items()
                if Path(key).name != 'robust_portfolio.py'}
    if detector_sources(old) != detector_sources(current) or any(old[k] != current[k] for k in ('python', 'numpy')):
        raise ValueError('Original opportunity caches require detector source and runtime equivalence')
    rows = []
    for _, details, period, _ in selected:
        symbol = details['contract']
        identity = {'schema': 1, 'code': old, 'dataset': details['history']['history_sha256'],
                    'strategy': config.strategy_inputs(), 'period': period, 'symbol': symbol}
        key = fingerprint(identity)
        payload = read_compressed_json(PRIOR/'signal_cache'/key/'signals.json.gz')
        if payload['identity'] != identity or payload['fingerprint'] != key or payload['rows_hash'] != fingerprint(payload['signals']):
            raise ValueError(f'Signal cache mismatch for {symbol}')
        rows.extend(payload['signals'])
    return sorted(rows, key=lambda s: (s['time'], s['symbol'], s['id']))


def schedule_for(labels, assets, start, end, phase):
    cutoffs = [start] if phase in ('validation', 'test') else monthly_boundaries(start, end)
    return {t: [s for s, r in dynamic_universe(labels, t, assets).items() if r['selected']] for t in cutoffs}


def result_signature(folder):
    identity = {}
    for filename in ('trades', 'rejections'):
        rows = read_compressed_json(folder/(filename+'.json.gz'))
        identity[filename] = fingerprint([{k: v for k, v in row.items() if k != 'experiment'} for row in rows])
    with gzip.open(folder/'equity.csv.gz', 'rb') as stream:
        identity['minute_equity'] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return identity


def replay(name, label, assets, signals, config, span=FULL, phase='full', labels=None,
           predicate=None, rule_identity=None, risk_policy=None):
    start, end = map(epoch, span)
    window = [s for s in signals if start <= s['time'] < end]
    if predicate is not None:
        window = [{**s, 'rejection': 'frozen_deterministic_rule'}
                  if not s['rejection'] and not predicate(s) else s for s in window]
    schedule = None if name == 'A' else schedule_for(labels, assets, start, end, phase)
    folder = ROOT/'portfolios'/name/label
    options = {} if risk_policy is None else {'risk_policy': risk_policy}
    split = {'baseline': name, 'label': label, 'phase': phase, 'span': span, 'rule': rule_identity,
             'study_replay_source_sha256': fingerprint(inspect.getsource(replay)), 'previously_examined_2026': True}
    result = replay_portfolio(assets, window, config, start, end, folder, split, True,
                              universe_schedule=schedule, **options)
    mc_path = folder/'bootstrap.json'
    if not mc_path.exists():
        daily = json.loads((folder/'daily_equity.json').read_text())
        atomic_write_json(mc_path, bootstrap(list(daily.values()), config.capital))
    keys = ('trades', 'net_return', 'max_equity_drawdown', 'profit_factor', 'commissions', 'slippage_cost',
            'funding_cost', 'liquidations', 'exchange_risk_limit_violation_minutes', 'maximum_open_risk_fraction')
    print(name, label, *(result.get(k) for k in keys[:4]), flush=True)
    return {'baseline': name, 'label': label, 'phase': phase, 'span': span,
            'path': folder.relative_to(ROOT).as_posix(), **{k: result.get(k) for k in keys}}


def run_baselines():
    originals = original_baselines()
    assets, audit, selected = load_inputs()
    atomic_write_json(ROOT/'data_provenance.json', audit)
    signals = verified_signals(selected, originals['A'][0])
    labels = outcomes(assets, signals, originals['B'][0])
    report = {}

    def reproduce(name):
        config, original, manifest = originals[name]
        baseline_path = ROOT/'portfolios'/name/'AI_OFF'
        if (baseline_path/'summary.json').exists():
            summary = json.loads((baseline_path/'summary.json').read_text())
            for filename, expected in summary['artifact_hashes'].items():
                if file_hash(baseline_path/filename) != expected:
                    raise ValueError(f'Existing baseline artifact failed integrity checks: {filename}')
            reproduction_path = ROOT/'baseline_reproduction.json'
            if reproduction_path.exists():
                row = json.loads(reproduction_path.read_text())[name]
            else:
                row = {**summary, 'baseline': name, 'label': 'AI_OFF', 'phase': 'full', 'span': FULL,
                       'path': baseline_path.relative_to(ROOT).as_posix()}
        else:
            row = replay(name, 'AI_OFF', assets, signals, config, labels=labels)
        actual, expected = result_signature(ROOT/row['path']), result_signature(original)
        if actual != expected:
            raise AssertionError(f'{name} failed baseline reproduction: {actual} != {expected}')
        return name, {**row, 'original_experiment': manifest['fingerprint'],
                      'original_path': original.relative_to(PRIOR).as_posix(), 'signature': actual,
                      'matched': True, 'parameters': manifest['parameters']}

    with ThreadPoolExecutor(max_workers=3) as pool:
        for key, row in pool.map(reproduce, BASELINES):
            report[key] = row
    atomic_write_json(ROOT/'baseline_reproduction.json', report)


if __name__ == '__main__':
    if sys.argv[1:] != ['baseline']:
        raise SystemExit('Expected the baseline stage')
    run_baselines()
