"""Frozen assessment joins, chronological prediction, and training-only rule discovery."""

import argparse
from collections import defaultdict
from datetime import UTC, datetime
import itertools
import json
import time

import numpy as np
from scipy.stats import spearmanr
from sklearn import __version__ as sklearn_version
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, log_loss, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from bybit_spot.backtesting.robust_asymmetric import epoch
from bybit_spot.backtesting.robust_asymmetric_ai import features as original_logistic_features, FEATURES
from bybit_spot.backtesting.robust_config import file_hash, fingerprint, read_compressed_json, write_compressed_json
from bybit_spot.backtesting.robust_validation import SPLITS
from bybit_spot.io import atomic_write_json

from replay_study import BASELINES, HISTORY, MODES, ROOT, original_baselines, verified_signals
from shadow_inference import MODAL_FIELDS, MODEL_CONFIG, PROMPT_HASH, SCORES
from deterministic_rules import rule_value

WEEK = 604800
BOOTSTRAP_SEED = 226786
MAJORS = set('BTCUSDT ETHUSDT SOLUSDT AVAXUSDT ADAUSDT SUIUSDT'.split())
MEMES = set('1000000BABYDOGEUSDT 1000000MOGUSDT 1000BONKUSDT 1000FLOKIUSDT 1000NEIROCTOUSDT 1000PEPEUSDT 1000TOSHIUSDT BOMEUSDT BRETTUSDT CHILLGUYUSDT DEGENUSDT DOGEUSDT GOATUSDT MEMEUSDT MEWUSDT PENGUUSDT PNUTUSDT POPCATUSDT SHIB1000USDT WIFUSDT'.split())
PROXIES = {
    'sweep_rejection': ('sweep_quality_score', 'manipulation_score'),
    'reaction_ratio': ('volume_quality_score', 'manipulation_score'),
    'retracement_ratio': ('volume_quality_score', 'retracement_quality_score'),
    'fvg_atr': ('fvg_quality_score', 'distribution_score'),
    'trend_alignment': ('structural_alignment_score', 'regime_compatibility_score'),
    'duration_atr': ('accumulation_score', 'uncertainty_score'),
    'cost_to_stop': ('cost_efficiency_score', 'stop_efficiency_score'),
    'displacement_body': ('displacement_quality_score', 'distribution_score'),
}


def sample_stats(rows):
    if not rows:
        return {'n': 0}
    r = np.array([x['net_r'] for x in rows])
    profit, loss = r[r > 0].sum(), -r[r < 0].sum()
    streak = current = 0
    for x in sorted(rows, key=lambda item: item['closed']):
        current = current+1 if x['net_r'] < 0 else 0
        streak = max(streak, current)
    return {'n': len(rows), 'expectancy_r': float(r.mean()), 'profit_factor_r': float(profit/loss) if loss else None,
            'win_rate': float(np.mean(r > 0)), 'target_rate': np.mean([x['reason'] == 'target' for x in rows]).item(),
            'stop_rate': np.mean([x['reason'] == 'stop' for x in rows]).item(), 'longest_negative_close_sequence': streak,
            **{k: float(np.mean([x[k] for x in rows])) for k in ('mfe_r', 'mae_r', 'transaction_cost_r', 'duration_minutes')}}


def blocks_ci(rows, masks, metric='net_r', repetitions=2000):
    """Resample contiguous UTC weeks as whole blocks, preserving shared-date clustering."""
    stamps = np.array([r['decision_timestamp']//WEEK for r in rows])
    dates, idx = np.unique(stamps, return_inverse=True)
    if len(dates) < 5:
        return {'n_week_blocks': len(dates), 'interval': None, 'estimate': None, 'p_centered': None}
    values = np.array([r[metric] for r in rows])
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    indices = rng.integers(0, len(dates), (repetitions, len(dates)))
    simulated, means = [], []
    for mask in masks:
        count = np.bincount(idx[mask], minlength=len(dates))
        total = np.bincount(idx[mask], weights=values[mask], minlength=len(dates))
        den = count[indices].sum(axis=1)
        num = total[indices].sum(axis=1)
        simulated.append(np.divide(num, den, out=np.full(len(den), np.nan), where=den > 0))
        means.append(float(total.sum()/count.sum()) if count.sum() else None)
    if any(x is None for x in means):
        return {'n_week_blocks': len(dates), 'interval': None, 'estimate': None, 'p_centered': None}
    center = means[0] if len(masks) == 1 else means[0]-means[1]
    draws = simulated[0] if len(masks) == 1 else simulated[0]-simulated[1]
    draws = draws[np.isfinite(draws)]
    return {'n_week_blocks': len(dates), 'estimate': center,
            'interval': np.quantile(draws, [.025, .975]).tolist() if len(draws) else None,
            'p_centered': float((1+sum(abs(draws-center) >= abs(center)))/(1+len(draws))) if len(draws) else None}


def fold_sample(rows, fold, phase):
    left, right = map(epoch, fold[phase])
    return [r for r in rows if left <= r['decision_timestamp'] < right and r['closed'] <= right and r['status'] == 'closed']


def one_confirmation(rows):
    # Stabilize inference sample against multiple confirmations of one PO3 pattern.
    by_setup = {}
    for row in sorted(rows, key=lambda x: (x['decision_timestamp'], x['signal_id'])):
        by_setup.setdefault(row['signal_id'].rsplit('@', 1)[0], row)
    return list(by_setup.values())


def load_inputs(with_models=True):
    snapshots = read_compressed_json(ROOT/'pretrade_snapshots.json.gz')
    metadata = json.loads((ROOT/'snapshot_manifest.json').read_text())
    if fingerprint(snapshots) != metadata['sha256']:
        raise ValueError('Snapshot integrity mismatch')
    snapshot_map = {r['signal_id']: r for r in snapshots}
    settings = {}
    available = {}
    if with_models:
        for category in MODEL_CONFIG:
            path = ROOT/'pretrade'/f'{category}.json.gz'
            manifest = json.loads((ROOT/'pretrade'/f'{category}_freeze.json').read_text())
            if manifest['dataset_sha256'] != file_hash(path) or manifest['prompt_sha256'] != PROMPT_HASH:
                raise ValueError('Unfrozen model assessments')
            data = read_compressed_json(path)
            if len(data) != manifest['valid'] or len(data) != len({r['signal_id'] for r in data}):
                raise ValueError('Assessment cardinality failure')
            if any(snapshot_map[r['signal_id']]['snapshot_sha256'] != r['snapshot_sha256'] for r in data):
                raise ValueError('Assessment was built on a different snapshot')
            available[category] = {r['signal_id']: r for r in data}
            settings[category] = manifest
    return snapshot_map, available, settings


def stratified_scores(rows, model, kind, name, assessment, detailed=False):
    results = []
    for feature in SCORES:
        current = [r for r in rows if r['signal_id'] in assessment and assessment[r['signal_id']][feature] is not None]
        if len(current) < 40:
            continue
        scores = np.array([assessment[r['signal_id']][feature] for r in current])
        returns = np.array([r['net_r'] for r in current])
        lo, hi = np.quantile(scores, [.25, .75])
        if lo == hi:
            # Avoid comparing overlapping groups when scores cluster at one rating.
            bottom, top = scores < lo, scores > hi
        else:
            bottom, top = scores <= lo, scores >= hi
        contrast = blocks_ci(current, [top, bottom])
        correlation = float(spearmanr(scores, returns).statistic) if min(scores) < max(scores) and min(returns) < max(returns) else None
        deciles = np.quantile(scores, np.arange(.1, 1, .1))
        bins = np.searchsorted(deciles, scores, side='left')
        weeks = [{'bin': i+1, **sample_stats([r for r, b in zip(current, bins) if b == i])} for i in range(10)]
        fixed = [{'lower_inclusive': lower, 'upper_exclusive': upper, **sample_stats([r for r, x in zip(current, scores) if lower <= x < upper])}
                 for lower, upper in ((0, 40), (40, 60), (60, 75), (75, 90), (90, 101))]
        results.append({'model': model, 'population': kind, 'baseline': name, 'feature': feature, 'n': len(current),
                        'q25': float(lo), 'q75': float(hi), 'rank_correlation_net_r': correlation,
                        'high': sample_stats([r for r, b in zip(current, top) if b]),
                        'low': sample_stats([r for r, b in zip(current, bottom) if b]), 'difference_r': contrast,
                        'deciles': weeks if detailed else None, 'predefined_ranges': fixed if detailed else None})
    return results


def add_fdr(rows):
    family = sorted((r for r in rows if r['difference_r']['p_centered'] is not None),
                    key=lambda r: r['difference_r']['p_centered'])
    retained = 1.
    length = len(family)
    for i, row in reversed(list(enumerate(family, 1))):
        retained = min(retained, row['difference_r']['p_centered']*length/i)
        row['bh_q'] = retained


def discovery(rows, snapshots, models):
    catalog = {}
    for fold in SPLITS:
        train = fold_sample(rows, fold, 'train')
        assert all(x['closed'] <= epoch(fold['train'][1]) for x in train)
        candidates = []
        for feature, model_fields in PROXIES.items():
            values = np.array([rule_value(feature, snapshots[r['signal_id']]['observables']) for r in train], dtype=float)
            available = np.isfinite(values)
            if available.sum() < 160:
                continue
            concordance = []
            for model, rows_by_id in models.items():
                for field in model_fields:
                    ai = np.array([rows_by_id.get(r['signal_id'], {}).get(field) for r in train], dtype=float)
                    match = available & np.isfinite(ai)
                    if match.sum() >= 100 and np.ptp(ai[match]) > 0 and np.ptp(values[match]) > 0:
                        relation = float(spearmanr(values[match], ai[match]).statistic)
                        signal = float(spearmanr(ai[match], [r['net_r'] for r, m in zip(train, match) if m]).statistic)
                        concordance.append({'model': model, 'score': field, 'proxy_score_rho': relation,
                                            'score_outcome_rho': signal, 'n': int(match.sum())})
            for q, operation in itertools.product((.2, .35, .5, .65, .8), ('le', 'ge')):
                threshold = float(np.quantile(values[available], q))
                keep = available & ((values <= threshold) if operation == 'le' else (values >= threshold))
                if keep.sum() < 100 or (~keep).sum() < 60:
                    continue
                linked = [r for r in concordance if abs(r['proxy_score_rho']) >= .25 and
                          (1 if operation == 'ge' else -1)*r['proxy_score_rho']*r['score_outcome_rho'] > .01]
                ci = blocks_ci(train, [keep, ~keep], repetitions=800)
                stats = sample_stats([r for r, selected in zip(train, keep) if selected])
                candidates.append({'feature': feature, 'operation': operation, 'threshold': threshold,
                                   'train_quantile': q, 'train_retained': stats, 'train_contrast': ci,
                                   'ai_linked_training_only': linked})
        candidates.sort(key=lambda c: (bool(c['ai_linked_training_only']),
                                        c['train_contrast']['interval'][0] if c['train_contrast']['interval'] else -999,
                                        c['train_retained']['n']), reverse=True)
        chosen = candidates[0] if candidates else None
        rule = {k: chosen[k] for k in ('feature', 'operation', 'threshold')} if chosen else None
        catalog[fold['name']] = {'selected': rule, 'selection_sample': len(train), 'cutoff': fold['train'][1],
                                 'sample_sha256': fingerprint([(r['signal_id'], r['closed'], r['net_r']) for r in train]),
                                 'selected_training_evidence': chosen, 'candidates': candidates, 'split': fold}
    atomic_write_json(ROOT/'frozen_rules.json', catalog)
    return catalog


def numeric_row(obs):
    keys = ('coin_adx', 'atr_fraction', 'coin_return_1h', 'coin_return_4h', 'coin_return_24h', 'btc_return_4h',
            'btc_return_24h', 'btc_return_correlation_24h', 'peer_max_daily_return_correlation_30d',
            'realized_volatility_4h_to_12h', 'volume_price_divergence_proxy')
    return [obs.get(k) for k in keys]+[rule_value(k, obs) for k in PROXIES]+[
        float(obs['direction'] == 'long'),
        *[stage.get(k) if stage else None for stage in obs['stages'].values() for k in ('rvol', 'volume_percentile', 'volume_acceleration')],
    ]


def evaluate_prediction(rows, snapshots, models):
    from bybit_spot.backtesting.robust_signals import select_universe
    original = original_baselines()['A'][0]
    selected = select_universe(json.loads((HISTORY/'resume_status.json').read_text()), 'A', 'M15', 'BOTH')
    raw_rows = {f"{s['id']}@{s['time']}": s for s in verified_signals(selected, original) if not s['rejection']}
    report, forecasts, effects = [], [], []
    for fold in SPLITS:
        train = fold_sample(rows, fold, 'train')
        train = [r for r in train if all(r['signal_id'] in v for v in models.values())]
        m = [r for r in rows if all(r['signal_id'] in v for v in models.values())]
        y = np.array([r['net_r'] > 0 for r in train], dtype=int)
        models_trained = {}
        columns = {'logistic_original': lambda r: original_logistic_features(raw_rows[r['signal_id']]),
                   'gradient_boosting': lambda r: numeric_row(snapshots[r['signal_id']]['observables']),
                   **{f'boosting_plus_{model}': lambda r, v=v: numeric_row(snapshots[r['signal_id']]['observables'])+
                      [v[r['signal_id']][k] for k in SCORES] for model, v in models.items()}}
        for model, fields in columns.items():
            mat = np.array([fields(t) for t in train], dtype=float)
            fitted = make_pipeline(SimpleImputer(strategy='median', add_indicator=True), StandardScaler(),
                                   LogisticRegression(C=.1, max_iter=500, random_state=0)) if model == 'logistic_original' else HistGradientBoostingClassifier(
                max_iter=120, max_leaf_nodes=7, learning_rate=.05, min_samples_leaf=30, l2_regularization=3, random_state=0)
            then = time.perf_counter()
            fitted.fit(mat, y)
            models_trained[model] = (fitted, (time.perf_counter()-then)*1000)
        for phase in ('validation', 'test'):
            sample = fold_sample(m, fold, phase)
            target = np.array([t['net_r'] > 0 for t in sample], dtype=int)
            if len(set(target)) < 2:
                continue
            predictions = {'statistical_stage_rating': np.array([
                np.mean([(snapshots[t['signal_id']]['observables']['stages'][k] or {}).get('volume_percentile') or 50
                         for k in ('liquidity_sweep', 'reaction', 'displacement')])/100 for t in sample])}
            # Calibration is learned only from the training window, and kept separate from raw ratings.
            def calibrate(a, b):
                fitted = LogisticRegression(C=.5, max_iter=500).fit(np.asarray(a).reshape(-1, 1), y)
                return fitted.predict_proba(np.asarray(b).reshape(-1, 1))[:, 1]
            stat = lambda t: np.mean([(snapshots[t['signal_id']]['observables']['stages'][k] or {}).get('volume_percentile') or 50
                                      for k in ('liquidity_sweep', 'reaction', 'displacement')])/100
            predictions['statistical_stage_rating'] = calibrate([stat(t) for t in train], predictions['statistical_stage_rating'])
            for model, v in models.items():
                rating = lambda r, data=v: (data[r['signal_id']]['overall_setup_quality_score']
                                           if data[r['signal_id']]['overall_setup_quality_score'] is not None else 50)/100
                predictions[model+'_overall_rating_calibrated'] = calibrate([rating(t) for t in train], [rating(t) for t in sample])
            latency = {}
            for model, (estimator, fit_ms) in models_trained.items():
                mat = np.array([columns[model](t) for t in sample], dtype=float)
                then = time.perf_counter()
                predictions[model] = estimator.predict_proba(mat)[:, 1]
                latency[model] = {'fit_ms': fit_ms, 'predict_batch_ms': (time.perf_counter()-then)*1000}
            for model, values in predictions.items():
                report.append({'fold': fold['name'], 'phase': phase, 'model': model, 'n': len(sample), 'training_n': len(train),
                               'training_last_close': max(r['closed'] for r in train), 'log_loss': log_loss(target, values),
                               'auc': roc_auc_score(target, values), 'average_precision': average_precision_score(target, values),
                               'brier': float(np.mean((values-target)**2)), 'positive_rate': float(target.mean()),
                               'local_latency': latency.get(model)})
            base = np.clip(predictions['gradient_boosting'], 1e-9, 1-1e-9)
            loss = -target*np.log(base)-(1-target)*np.log(1-base)
            for model in models:
                values = np.clip(predictions[f'boosting_plus_{model}'], 1e-9, 1-1e-9)
                improved = loss+target*np.log(values)+(1-target)*np.log(1-values)
                augmented = [{**r, 'incremental_log_loss_improvement': float(value)} for r, value in zip(sample, improved)]
                ci = blocks_ci(augmented, [np.ones(len(augmented), dtype=bool)], metric='incremental_log_loss_improvement')
                effects.append({'fold': fold['name'], 'phase': phase, 'model': model, 'n': len(sample), **ci})
            forecasts.extend({'signal_id': r['signal_id'], 'decision_timestamp': r['decision_timestamp'],
                              'fold': fold['name'], 'phase': phase, 'net_positive': int(target[i]),
                              'predictions': {k: float(v[i]) for k, v in predictions.items()}} for i, r in enumerate(sample))
    write_compressed_json(ROOT/'walk_forward_predictions.json.gz', forecasts)
    atomic_write_json(ROOT/'model_comparison.json', {'comparison': report, 'paired_incremental_information': effects,
                      'sklearn': sklearn_version, 'existing_logistic_features': FEATURES,
                      'chronology': 'Train only on outcomes closed by the end of each original training window. Evaluation labels also closed by their window end. Same matched sample for all models.'})


def export_mode_views(models, mode=None):
    identity_fields = ('signal_id', 'decision_timestamp', 'snapshot_sha256', 'model_identifier', 'model_version',
                       'prompt_version', 'observable_evidence', 'missing_data', 'inference_latency_ms', 'token_usage',
                       'inference_cost')
    for name, fields in MODAL_FIELDS.items():
        if mode is not None and mode != name:
            continue
        for model, assessment in models.items():
            write_compressed_json(ROOT/'modes'/model/(name+'.json.gz'), [
                {k: r[k] for k in (*identity_fields, *fields)} for r in assessment.values()])


def run(stage):
    snapshots, models, provider = load_inputs(stage != 'numerical')
    isolated = read_compressed_json(ROOT/'isolated_outcomes.json.gz')
    first = one_confirmation([r for r in isolated if r['baseline'] == 'A' and r['status'] == 'closed'])
    if stage in ('rules', 'numerical'):
        discovery(first, snapshots, models)
        return
    actual = read_compressed_json(ROOT/'actual_outcomes.json.gz')
    comparisons = []
    for model, assessment in models.items():
        for name in BASELINES:
            sample = one_confirmation([r for r in isolated if r['baseline'] == name and r['status'] == 'closed'])
            pooled = [r for fold in SPLITS for r in fold_sample(sample, fold, 'test')]
            comparisons.extend(stratified_scores(pooled, model, 'held_out_fold_isolated', name, assessment, detailed=True))
            comparisons.extend(stratified_scores([r for r in actual if r['baseline'] == name], model, 'actual_full_retrospective', name, assessment, detailed=True))
            comparisons.extend(stratified_scores([r for r in pooled if r['actual_admission'] != 'accepted'], model, 'held_out_fold_rejected_isolated', name, assessment))
    add_fdr(comparisons)
    atomic_write_json(ROOT/'score_profitability.json', {'comparisons': comparisons,
                      'multiple_testing': 'Benjamini-Hochberg across all reported top-versus-bottom comparisons. Rounded/clustered ratings may leave empty deciles. All target months were previously examined.'})
    evaluate_prediction(first, snapshots, models)
    grouped = []
    periods = [t for fold in SPLITS for t in fold_sample(first, fold, 'test')]
    for model, assessment in models.items():
        cohort_rows = defaultdict(list)
        for r in periods:
            s, symbol = r['signal_id'], r['symbol']
            if s not in assessment:
                continue
            score = assessment[s]['overall_setup_quality_score']
            if score is None:
                continue
            coin_type = 'major_layer1' if symbol in MAJORS else 'meme' if symbol in MEMES else 'other'
            for dimension, value in [('side', r['direction']), ('coin_category', coin_type),
                                     ('regime', assessment[s]['market_regime']), ('volume', assessment[s]['volume_profile']),
                                     ('month', datetime.fromtimestamp(r['decision_timestamp'], UTC).strftime('%Y-%m'))]:
                cohort_rows[(dimension, value, 'all')].append(r)
                cohort_rows[(dimension, value, 'upper_75' if score >= 75 else 'below_75')].append(r)
        for (dimension, value, score_band), values in cohort_rows.items():
            grouped.append({'model': model, 'group': dimension, 'value': value, 'score_band': score_band, **sample_stats(values)})
    atomic_write_json(ROOT/'score_strata.json', grouped)
    shared = set.intersection(*(set(v) for v in models.values()))
    agreement = []
    for field in SCORES:
        pair = np.array([[v[s][field] for v in models.values()] for s in sorted(shared)], dtype=float)
        pair = pair[np.isfinite(pair).all(axis=1)]
        if len(pair) and np.all(np.ptp(pair, axis=0)>0):
            agreement.append({'score': field, 'n': len(pair), 'spearman_rho': float(spearmanr(pair[:, 0], pair[:, 1]).statistic),
                              'mean_absolute_difference': float(np.mean(np.abs(pair[:, 0]-pair[:, 1])))})
    features = [{'signal_id': key, 'decision_timestamp': row['decision_timestamp'], 'symbol': row['symbol'],
                 'snapshot_sha256': row['snapshot_sha256'], 'observables': row['observables'],
                 'frozen_assessments': {m: r.get(key) for m, r in models.items()}} for key, row in snapshots.items()]
    write_compressed_json(ROOT/'ai_feature_dataset.json.gz', features)
    write_compressed_json(ROOT/'joined_research_outcomes.json.gz', [
        {'baseline': r['baseline'], 'population': kind, 'outcome': r, 'snapshot_sha256': snapshots[r['signal_id']]['snapshot_sha256'],
         'frozen_assessment_keys': {m: data[r['signal_id']]['cache_key'] for m, data in models.items() if r['signal_id'] in data}}
        for kind, rows in (('actual', actual), ('isolated', isolated)) for r in rows])
    atomic_write_json(ROOT/'cost_latency_and_agreement.json', {'providers': provider, 'cross_model_score_agreement': agreement,
                      'matched_n': len(shared), 'inference_capability': 'No browsing or tools. Independent stateless calls. Mode views project independent facets from the same structured reply.'})
    export_mode_views(models)
    print('Analysis completed:', len(comparisons), 'score tests,', len(shared), 'paired assessments', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=('rules', 'analysis', 'numerical', 'views'))
    parser.add_argument('--mode', choices=MODES)
    args = parser.parse_args()
    if args.stage == 'views':
        if args.mode == 'AI_OFF':
            print(ROOT/'baseline_reproduction.json')
        elif args.mode == 'AI_COMBINED_ANALYSIS':
            print(ROOT/'pretrade')
        else:
            _, assessments, _ = load_inputs()
            export_mode_views(assessments, args.mode)
    else:
        run(args.stage)
