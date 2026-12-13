"""Independent no-AI portfolio comparisons on the original stored opportunity stream."""

import argparse
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import replace

import numpy as np

from bybit_spot.backtesting.robust_asymmetric import COSTS, FULL
from bybit_spot.backtesting.robust_asymmetric_ai import decision_key, outcomes
from bybit_spot.backtesting.robust_config import read_compressed_json
from bybit_spot.backtesting.robust_portfolio import Asset
from bybit_spot.backtesting.robust_validation import SPLITS
from bybit_spot.io import atomic_write_json

from replay_study import BASELINES, MODES, PRIOR, ROOT, load_inputs, original_baselines, replay, result_signature, verified_signals

POLICIES = ('entry_reserved', 'soft_emergency', 'partial', 'headroom')
RUN_INPUTS = None


def asset_mappings(assets):
    directories = list((PRIOR/'worker_data').glob('assets-*'))
    trade_folder, = directories
    result = []
    for symbol, asset in assets.items():
        path = trade_folder/(symbol+'-'+asset.provenance['trade_sha256']+'.npy')
        if not np.array_equal(np.load(path, mmap_mode='r'), asset.trade):
            raise ValueError(f'Unverified worker trade array for {symbol}')
        mark_path = ROOT.parent/'source_audit'/symbol/'marks.npy'
        offset = (asset.start-asset.provenance['mark']['start'])//60
        values = {k: v for k, v in vars(asset).items() if k not in ('trade', 'mark')}
        result.append((symbol, values, path, mark_path, offset, len(asset.trade)))
    return result


def initialize(mappings, selected):
    global RUN_INPUTS
    assets = {s: Asset(**v, trade=np.load(path, mmap_mode='r'), mark=np.load(mark, mmap_mode='r')[offset:offset+size])
              for s, v, path, mark, offset, size in mappings}
    configs = {s: v[0] for s, v in original_baselines().items()}
    signals = verified_signals(selected, configs['A'])
    labels = outcomes(assets, signals, configs['B'])
    RUN_INPUTS = assets, configs, signals, labels


def execute(job):
    assets, configs, signals, labels = RUN_INPUTS
    name, label, span, phase, policy, stress, rule = job
    fee, slip = COSTS[stress]
    config = replace(configs[name], fee_bps=fee, slippage_bps=slip)
    predicate = None
    if rule:
        # Predicate only receives the immutable numerical research snapshot, alongside
        # PO3's own input row. It has no assessment, model, outcome or inference import.
        from deterministic_rules import rule_passes
        rows = read_compressed_json(ROOT/'pretrade_snapshots.json.gz')
        values = {r['signal_id']: r['observables'] for r in rows}
        predicate = lambda s: rule_passes(rule, values[decision_key(s)])
    row = replay(name, label, assets, signals, config, span, phase, labels, predicate, rule, policy)
    if label in MODES:
        row['signature'] = result_signature(ROOT/row['path'])
    return {**row, 'risk_policy': policy or 'original', 'cost_scenario': stress, 'rule': rule}


def jobs_for(stage):
    for name in BASELINES:
        if stage == 'shadow':
            # Each mode invokes a fresh independent deterministic replay; the labels only select a reporting view.
            for mode in MODES[1:]:
                yield name, mode, FULL, 'full', None, 'baseline', None
        elif stage == 'risk':
            for policy in POLICIES:
                yield name, 'risk_'+policy, FULL, 'full', policy, 'baseline', None
            for cost in ('moderate', 'high', 'extreme'):
                yield name, 'original_'+cost, FULL, 'full', None, cost, None
        elif stage == 'risk_validation':
            if name == 'C':
                for split in SPLITS:
                    for policy in POLICIES:
                        yield name, f'{split["name"]}_test_risk_{policy}', split['test'], 'test', policy, 'baseline', None
                for cost in ('moderate', 'high', 'extreme'):
                    yield name, 'risk_headroom_'+cost, FULL, 'full', 'headroom', cost, None
        else:
            rules = json.loads((ROOT/'frozen_rules.json').read_text()) if stage == 'rules' else None
            for split in SPLITS:
                name_fold = split['name']
                if stage == 'control':
                    for phase in ('train', 'validation', 'test'):
                        yield name, f'{name_fold}_{phase}_control', split[phase], phase, None, 'baseline', None
                    yield name, f'{name_fold}_test_control_high', split['test'], 'test', None, 'high', None
                else:
                    for phase in ('train', 'validation', 'test'):
                        rule = rules[name_fold]['selected']
                        if rule:
                            yield name, f'{name_fold}_{phase}_frozen', split[phase], phase, None, 'baseline', rule
                    if rule:
                        yield name, f'{name_fold}_test_frozen_high', split['test'], 'test', None, 'high', rule
                        for side, delta in (('low', -.10), ('high', .10)):
                            neighbor = {**rule, 'threshold': rule['threshold']*(1+delta)}
                            yield name, f'{name_fold}_validation_neighbor_{side}', split['validation'], 'validation', None, 'baseline', neighbor


def run(stage, workers):
    assets, audit, selected = load_inputs()
    mappings = asset_mappings(assets)
    del assets
    atomic_write_json(ROOT/'data_provenance.json', audit)
    jobs = list(jobs_for(stage))
    rows = []
    print(stage, 'independent runs:', len(jobs), flush=True)
    with ProcessPoolExecutor(max_workers=workers, initializer=initialize, initargs=(mappings, selected)) as pool:
        for future in as_completed([pool.submit(execute, job) for job in jobs]):
            rows.append(future.result())
    rows.sort(key=lambda row: (row['baseline'], row['label']))
    atomic_write_json(ROOT/f'{stage}_portfolios.json', rows)
    if stage == 'shadow':
        original = json.loads((ROOT/'baseline_reproduction.json').read_text())
        checks = []
        for name in BASELINES:
            base = original[name]['signature']
            for mode in MODES:
                actual = base if mode == 'AI_OFF' else next(r['signature'] for r in rows if (r['baseline'], r['label']) == (name, mode))
                checks.append({'baseline': name, 'mode': mode, 'expected': base, 'actual': actual,
                               'exact_match': base == actual})
        atomic_write_json(ROOT/'shadow_integrity.json', {
            'matches': sum(r['exact_match'] for r in checks), 'checks': checks,
            'replayed_shadow_portfolios': len(rows), 'masked_only': ['experiment identity'],
            'covered': ['accepted and rejected opportunity IDs', 'entry and exit timestamps', 'quantities',
                        'entry and exit prices', 'net PnL', 'complete decompressed minute-level equity'],
            'engine_input': 'The replay worker has no inference import or inputs. All portfolios use ai_filter=OFF.',
        })
        if not all(r['exact_match'] for r in checks):
            raise AssertionError('Shadow portfolio mismatch')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=('shadow', 'risk', 'control', 'rules', 'risk_validation'))
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    run(args.stage, args.workers)
