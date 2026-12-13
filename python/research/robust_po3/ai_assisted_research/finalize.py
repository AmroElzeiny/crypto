"""Cross-check portfolio, snapshot, provider, and online extension artifacts."""

import csv
from datetime import UTC, datetime
import json

import numpy as np

from bybit_spot.backtesting.robust_config import code_identity, file_hash, fingerprint, read_compressed_json
from bybit_spot.backtesting.robust_validation import SPLITS
from bybit_spot.io import atomic_write_json

from replay_study import BASELINES, MODES, ROOT, result_signature
from research_analysis import load_inputs
from shadow_inference import MODEL_CONFIG, SCHEMA, VALIDATOR


def load(name):
    return json.loads((ROOT/name).read_text(encoding='utf-8'))


def index():
    baselines = load('baseline_reproduction.json')
    groups = {'original': list(baselines.values()), 'supplemental': load('supplemental_results.json')['results'],
              **{stage: load(f'{stage}_portfolios.json') for stage in ('shadow', 'risk', 'control', 'rules', 'risk_validation')}}
    expected = {'original': 3, 'supplemental': 6, 'shadow': 21, 'risk': 21, 'control': 36, 'rules': 54, 'risk_validation': 15}
    if {stage: len(value) for stage, value in groups.items()} != expected:
        raise AssertionError('Portfolio experiment count does not match study design')
    audit = []
    columns = ('experiment', 'baseline', 'phase', 'path', 'stage', 'label', 'trades', 'net_return', 'gross_return',
               'max_equity_drawdown', 'max_realized_drawdown', 'profit_factor', 'win_rate', 'sharpe', 'sortino',
               'expectancy_r', 'commissions', 'slippage_cost', 'funding_cost', 'maximum_open_risk_fraction',
               'maximum_leverage', 'maximum_concurrent_positions', 'calmar', 'liquidations',
               'exchange_risk_limit_violation_minutes', 'risk_policy', 'cost_scenario', 'bootstrap_drawdown_median',
               'bootstrap_drawdown_p95', 'bootstrap_drawdown_p99')
    comparisons = []
    for stage, results in groups.items():
        for row in results:
            folder = ROOT/row['path']
            summary = json.loads((folder/'summary.json').read_text())
            manifest = json.loads((folder/'manifest.json').read_text())
            summary_hash = summary.pop('summary_hash')
            experiment = manifest.pop('fingerprint')
            if (fingerprint(summary) != summary_hash or fingerprint(manifest) != experiment or summary['experiment'] != experiment
                    or manifest['parameters']['ai_filter'] != 'OFF' or len(manifest['assets']) != 37):
                raise AssertionError(f'Portfolio identity failure {folder}')
            trades = read_compressed_json(folder/'trades.json.gz')
            net = sum(r['net_pnl'] for r in trades)
            if not np.isclose(net, summary['final_equity']-manifest['parameters']['capital'], rtol=0, atol=1e-6):
                raise AssertionError(f'Portfolio ledger does not reconcile {folder}')
            for filename, digest in summary['artifact_hashes'].items():
                if file_hash(folder/filename) != digest:
                    raise AssertionError(f'Checksum mismatch {folder}/{filename}')
            if stage in ('shadow', 'original') and result_signature(folder) != baselines[row['baseline']]['signature']:
                raise AssertionError(f'Shadow equity or ledger mismatch {folder}')
            code = manifest['code']
            snapshot = folder.parent/'code_snapshots'/fingerprint(code)
            for relpath, digest in code['source_hashes'].items():
                if file_hash(snapshot/relpath) != digest:
                    raise AssertionError(f'Engine source checksum mismatch {relpath}')
            bootstrap = json.loads((folder/'bootstrap.json').read_text())
            if manifest['end']-manifest['start'] >= 15*86400 and bootstrap.get('repetitions') != 10000:
                raise AssertionError(f'Missing 10,000-trial moving-block bootstrap {folder}')
            comparisons.append({**row, **summary, 'stage': stage,
                                **{f'bootstrap_drawdown_{k}': v for k, v in bootstrap.get('maximum_drawdown', {}).items()}})
            audit.append({'path': row['path'], 'stage': stage, 'experiment': experiment, 'engine_code': fingerprint(code),
                          'summary_hash': summary_hash, 'summary_file_sha256': file_hash(folder/'summary.json'),
                          'manifest_sha256': file_hash(folder/'manifest.json'), 'bootstrap_sha256': file_hash(folder/'bootstrap.json'),
                          'assets': len(manifest['assets']), 'liquidations': summary['liquidations'],
                          'exchange_limit_violations': summary['exchange_risk_limit_violation_minutes'],
                          'artifact_hashes': summary['artifact_hashes']})
    with (ROOT/'consolidated_portfolios.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, columns, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(comparisons)
    snapshots, data, _ = load_inputs()
    cache_totals = {}
    for category in MODEL_CONFIG:
        for row in data[category].values():
            VALIDATOR.validate({k: row[k] for k in SCHEMA['properties']})
        final_keys = {r['cache_key'] for r in data[category].values()}
        old_cost, old_count, total = 0., 0, 0
        for path in (ROOT/'observation_cache'/category).glob('*/*.json'):
            cache = json.loads(path.read_text())
            if cache['identity'] != path.stem or fingerprint(cache['content']) != cache['content_sha256']:
                raise AssertionError('Provider cache integrity failure')
            if path.stem not in final_keys:
                old_cost += cache['content']['inference_cost']
                old_count += 1
            total += 1
        cache_totals[category] = {'successful_cache_responses': total, 'excluded_earlier_snapshot_responses': old_count,
                                  'estimated_cost_excluded_responses_usd': old_cost}
        if set(data[category]) != set(snapshots):
            raise AssertionError('Provider assessment missing on eligible opportunity')
        for mode in MODES[1:-1]:
            view = read_compressed_json(ROOT/'modes'/category/(mode+'.json.gz'))
            if len(view) != len(snapshots) or any(any(v != data[category][r['signal_id']][k] for k, v in r.items()) for r in view):
                raise AssertionError('Invalid independent shadow view')
    sources = {p.name: file_hash(p) for p in ROOT.glob('*.py')}
    findings = {
        'assets': 37, 'historical_margin_verified': False, 'research_year_previously_examined': True,
        'base_repository_and_engine': code_identity(), 'study_source_files_sha256': sources,
        'splits': SPLITS, 'portfolio_verification': expected, 'checked_portfolios': audit,
        'provider_snapshots': len(snapshots), 'valid_assessments': {m: len(v) for m, v in data.items()},
        'provider_successful_cache_accounting': cache_totals,
        'assessment_artifacts_sha256': {p.relative_to(ROOT).as_posix(): file_hash(p)
                                        for parent in ('pretrade', 'modes') for p in (ROOT/parent).rglob('*') if p.is_file()},
        'source_documents': ['https://developers.openai.com/api/docs/models/gpt-5.4-mini',
                             'https://developers.openai.com/api/docs/models/gpt-5.4-nano',
                             'https://developers.openai.com/api/docs/guides/structured-outputs',
                             'https://bybit-exchange.github.io/docs/v5/market/kline',
                             'https://bybit-exchange.github.io/docs/v5/market/mark-kline',
                             'https://bybit-exchange.github.io/docs/v5/market/history-fund-rate',
                             'https://www.bybit.com/en/help-center/article/Maintenance-Margin-USDT-Contract'],
        'top_level_artifacts_sha256': {p.name: file_hash(p) for p in ROOT.iterdir() if p.is_file()
                                      and p.name != 'study_manifest.json'},
    }
    atomic_write_json(ROOT/'study_manifest.json', findings)
    print('Verified', len(audit), 'portfolio simulations,', len(snapshots), 'causal observations', flush=True)


def preregister():
    if (ROOT/'prospective_preregistration.json').exists():
        return
    rules = load('frozen_rules.json')
    schedule = {'registered_at_utc': datetime.now(UTC).isoformat(), 'start_utc': '2026-12-14T00:00:00+00:00',
                'first_review_utc': '2027-01-14T00:00:00+00:00', 'confirmation_requires_closed_positions': 50,
                'account': 'Research-only paper account, no exchange credentials or executable orders.',
                'pairs': ['A', 'B', 'C'], 'comparison': 'Original control vs unchanged fold 3 deterministic rule, tracked separately.',
                'independent_risk_research': 'C fixed full-position controller vs C fixed headroom controller, separate from AI or rules.',
                'strategies': load('baseline_reproduction.json'), 'rule': rules['fold3']['selected'],
                'rule_file_sha256': file_hash(ROOT/'frozen_rules.json'),
                'threshold_adjustments_after_registration': False, 'outcome_status': 'awaiting future verified observations',
                'recording': 'Archive complete trade, mark, funding, opportunity, exact decision timestamps and apply model afterward. Check ledger hash invariance and compare independently initialized marked-to-market account paths.',
                'interpretation': 'First review is not statistical confirmation. Compare drawdown, costs and weekly-block uncertainty, and report any original/current margin-tier provenance gap.'}
    atomic_write_json(ROOT/'prospective_preregistration.json', schedule)


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['preregister']:
        preregister()
    else:
        index()
