"""Strictly out-of-process, read-only historical language-model analysis."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import dotenv_values
from jsonschema import Draft202012Validator, ValidationError

from bybit_spot.backtesting.robust_config import file_hash, fingerprint, read_compressed_json, write_compressed_json
from bybit_spot.io import atomic_write_json

from replay_study import MODES, ROOT

VERSION = 'shadow-po3-v1'
SCHEMA_URL = 'https://api.openai.com/v1/chat/completions'
MODEL_CONFIG = {
    'lightweight': ('gpt-5.4-nano-2026-03-17', 'none', (.20, .02, 1.25)),
    'reasoning': ('gpt-5.4-mini-2026-03-17', 'low', (.75, .075, 4.50)),
}
MODAL_FIELDS = {
    'AI_MARKET_REGIME': ('market_regime', 'market_bias', 'volatility_state', 'btc_context', 'coin_context',
                         'higher_timeframe_alignment', 'trend_strength_score', 'momentum_score', 'exhaustion_score'),
    'AI_PO3_QUALITY': ('accumulation_score', 'manipulation_score', 'distribution_score', 'sweep_quality_score',
                      'displacement_quality_score', 'fvg_quality_score', 'retracement_quality_score', 'po3_quality_score'),
    'AI_VOLUME_ANALYSIS': ('volume_quality_score', 'volume_profile', 'volume_exhaustion_score'),
    'AI_MARKET_STRUCTURE': ('liquidity_quality_score', 'structural_alignment_score', 'structural_weakness_score'),
    'AI_TRADE_QUALITY_SCORE': ('overall_setup_quality_score', 'continuation_score', 'regime_compatibility_score'),
    'AI_RISK_ANALYSIS': ('risk_score', 'stop_efficiency_score', 'cost_efficiency_score', 'funding_exposure_score',
                         'correlation_exposure_score', 'uncertainty_score'),
}
ENUMS = {
    'market_regime': ('trending', 'ranging', 'transitional', 'unknown'),
    'market_bias': ('bullish', 'bearish', 'mixed', 'unknown'),
    'volatility_state': ('expanding', 'contracting', 'stable', 'unknown'),
    'btc_context': ('bullish', 'bearish', 'mixed', 'unknown'),
    'coin_context': ('bullish', 'bearish', 'mixed', 'unknown'),
    'higher_timeframe_alignment': ('aligned', 'opposed', 'mixed', 'unknown'),
    'volume_profile': ('sustained_expansion', 'isolated_spike', 'exhaustion', 'mixed', 'unknown'),
}
SCORES = tuple(k for fields in MODAL_FIELDS.values() for k in fields if k.endswith('_score'))
EVIDENCE = ('coin_momentum', 'btc_momentum', 'adx', 'volatility_ratio', 'higher_timeframe_bias',
            'market_structure', 'accumulation_range', 'sweep_depth', 'sweep_rejection', 'stage_rvol',
            'stage_volume_percentiles', 'volume_acceleration', 'relative_volume_ratios', 'volume_price_divergence',
            'displacement_body', 'fvg_width', 'retracement', 'prior_extreme_liquidity_proxy', 'stop_proxy',
            'transaction_cost_proxy', 'prior_funding', 'historical_correlation')
MISSING = ('order_book', 'order_flow', 'upcoming_funding', 'actual_entry_fill', 'portfolio_positions', 'liquidation_orders',
           'sufficient_btc_history', 'sufficient_coin_history', 'volume_baseline', 'correlation_history', 'stage_geometry')
SCHEMA = {'type': 'object', 'additionalProperties': False, 'properties': {
    **{field: {'type': 'string', 'enum': list(values)} for field, values in ENUMS.items()},
    **{field: {'type': ['integer', 'null'], 'minimum': 0, 'maximum': 100} for field in SCORES},
    'observable_evidence': {'type': 'array', 'items': {'type': 'string', 'enum': list(EVIDENCE)}, 'maxItems': 8},
    'missing_data': {'type': 'array', 'items': {'type': 'string', 'enum': list(MISSING)}, 'maxItems': len(MISSING)},
}}
SCHEMA['required'] = list(SCHEMA['properties'])
VALIDATOR = Draft202012Validator(SCHEMA)
PROMPT = '''You label an anonymous snapshot of a 15 minute perpetual futures setup for offline research. Use only the supplied observations. Infer no symbol, date, outcome, action, executable price, or probability of profit. Direction is only context for alignment. All scores are absolute evidence ratings on 0–100, 50 neutral, and null if no evidence; higher risk, weakness, exhaustion, correlation, funding exposure and uncertainty indicate more of the named factor. Momentum is direction-adjusted; expansion and bias are absolute. Assess independently: market regime, coin/BTC context and alignment; accumulation compression, duration and volume; manipulation depth, rejection and whether the sweep evidence is convincing; displacement, imbalance, retracement and nearby liquidity proxy; sustained vs isolated volume, acceleration, percentile, anomalies and divergence; overall setup quality; stop/cost efficiencies and signed prior funding and historical correlation context. Treat OHLC extremes as a liquidity proxy, not order-book evidence. Mark unseen data missing, use evidence codes grounded in the inputs, and return only JSON. Never give recommendations. No tools or outside information.'''
PROMPT_HASH = fingerprint({'version': VERSION, 'prompt': PROMPT, 'schema': SCHEMA})


def missing_data(obs):
    base = ['order_book', 'order_flow', 'upcoming_funding', 'actual_entry_fill', 'portfolio_positions', 'liquidation_orders']
    checks = {'sufficient_btc_history': obs['btc_return_24h'] is not None,
              'sufficient_coin_history': obs['coin_return_24h'] is not None,
              'correlation_history': obs['peer_max_daily_return_correlation_30d'] is not None,
              'stage_geometry': all(obs['stages'].values()),
              'volume_baseline': all(v is not None and v['rvol'] is not None for v in obs['stages'].values())}
    return base+[k for k, present in checks.items() if not present]


def validate(content):
    value = json.loads(content, parse_constant=lambda token: (_ for _ in ()).throw(ValueError(token)))
    VALIDATOR.validate(value)
    return value


def api_snapshot(observables):
    return {k: v for k, v in observables.items()}


def inference(record, category, key):
    model, effort, rates = MODEL_CONFIG[category]
    obs = api_snapshot(record['observables'])
    cache_key = fingerprint({'snapshot': obs, 'model': model, 'prompt_hash': PROMPT_HASH, 'effort': effort})
    path = ROOT/'observation_cache'/category/cache_key[:2]/(cache_key+'.json')
    if path.exists():
        saved = json.loads(path.read_text(encoding='utf-8'))
        if saved['identity'] != cache_key or saved['content_sha256'] != fingerprint(saved['content']):
            raise ValueError('inference cache integrity failure')
        VALIDATOR.validate(saved['content']['assessment'])
        return saved['content'], cache_key, False
    request = Request(SCHEMA_URL, headers={'Authorization': 'Bearer '+key, 'Content-Type': 'application/json'},
                      data=json.dumps({
                          'model': model, 'reasoning_effort': effort, 'store': False, 'max_completion_tokens': 2200,
                          'messages': [{'role': 'system', 'content': PROMPT},
                                       {'role': 'user', 'content': json.dumps(obs, separators=(',', ':'), allow_nan=False)}],
                          'response_format': {'type': 'json_schema', 'json_schema': {'name': 'shadow_observations', 'strict': True, 'schema': SCHEMA}},
                      }).encode('utf-8'))
    then = time.perf_counter()
    for attempt in range(4):
        try:
            with urlopen(request, timeout=65) as response:
                raw = json.load(response)
            break
        except HTTPError as error:
            if error.code not in (408, 429, 500, 502, 503, 504) or attempt == 3:
                detail = json.loads(error.read()).get('error', {}).get('code')
                raise RuntimeError(f'provider_HTTP_{error.code}_{detail}') from None
            if error.code == 429:
                body = json.loads(error.read()).get('error', {})
                if body.get('code') == 'insufficient_quota':
                    raise RuntimeError('provider_insufficient_quota') from None
            time.sleep(2**attempt+random.random())
        except (TimeoutError, URLError):
            if attempt == 3:
                raise
            time.sleep(2**attempt+random.random())
    message = raw['choices'][0]['message']
    if raw['choices'][0]['finish_reason'] != 'stop' or message.get('refusal'):
        raise ValueError('provider output refused or truncated')
    value = validate(message['content'])
    usage = raw['usage']
    cached = usage.get('prompt_tokens_details', {}).get('cached_tokens', 0)
    cost = ((usage['prompt_tokens']-cached)*rates[0]+cached*rates[1]+usage['completion_tokens']*rates[2])/1e6
    payload = {'assessment': value, 'model_identifier': category, 'model_version': raw['model'],
               'prompt_version': VERSION, 'inference_latency_ms': round((time.perf_counter()-then)*1000),
               'token_usage': usage, 'inference_cost': cost, 'provider_request_id': raw['id']}
    atomic_write_json(path, {'identity': cache_key, 'content_sha256': fingerprint(payload), 'content': payload})
    return payload, cache_key, True


def run(category, workers, probe=False):
    rows = read_compressed_json(ROOT/'pretrade_snapshots.json.gz')
    rows = list(rows)
    random.Random(774461).shuffle(rows)
    key = os.environ.get('OPENAI_API_KEY') or dotenv_values(ROOT.parents[2]/'.env').get('OPENAI_API_KEY')
    if not key:
        raise RuntimeError('OPENAI_API_KEY unavailable')
    if probe:
        rows = rows[:3]
    results, failures = [], []
    print(category, 'opportunities:', len(rows), flush=True)

    def process(record):
        try:
            response, cache_key, paid = inference(record, category, key)
            return {'signal_id': record['signal_id'], 'decision_timestamp': record['decision_timestamp'],
                    'snapshot_sha256': record['snapshot_sha256'], 'cache_key': cache_key,
                    **{k: v for k, v in response.items() if k != 'assessment'}, **response['assessment'],
                    'missing_data': sorted(set(response['assessment']['missing_data']+missing_data(record['observables']))),
                    '_new_cache_entry': paid}
        except (HTTPError, URLError, TimeoutError, ValueError, KeyError, RuntimeError, ValidationError) as error:
            return {'signal_id': record['signal_id'], 'decision_timestamp': record['decision_timestamp'],
                    'status': 'unavailable', 'error': str(error) if isinstance(error, RuntimeError) else type(error).__name__}

    from concurrent.futures import FIRST_COMPLETED, wait
    with ThreadPoolExecutor(max_workers=workers) as pool:
        queue = iter(rows)
        pending = {pool.submit(process, row) for _, row in zip(range(workers), queue)}
        terminal_errors = {'provider_insufficient_quota', 'provider_HTTP_401_invalid_api_key',
                           'provider_HTTP_403_model_not_found', 'provider_HTTP_404_model_not_found'}
        halted = False
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for task in done:
                value = task.result()
                if value.get('status') == 'unavailable':
                    failures.append(value)
                    halted |= value['error'] in terminal_errors or (len(failures) >= 12 and not results)
                else:
                    results.append(value)
                position = len(results)+len(failures)
                if position % 50 == 0 or probe:
                    print(category, position, 'valid', len(results), 'failures', len(failures), flush=True)
                if not halted:
                    row = next(queue, None)
                    if row is not None:
                        pending.add(pool.submit(process, row))
    if probe:
        print(category, 'probe evidence:', [(r.get('model_version'), r.get('token_usage', {}).get('total_tokens'), r.get('inference_cost')) for r in results], failures, flush=True)
        return
    new = sum(r.pop('_new_cache_entry') for r in results)
    results.sort(key=lambda r: (r['decision_timestamp'], r['signal_id']))
    target = ROOT/'pretrade'/f'{category}.json.gz'
    write_compressed_json(target, results)
    atomic_write_json(ROOT/'pretrade'/f'{category}_failures.json', failures)
    latencies = sorted({r['cache_key']: r['inference_latency_ms'] for r in results}.values())
    calls = {r['cache_key']: r for r in results}
    atomic_write_json(ROOT/'pretrade'/f'{category}_freeze.json', {
        'requested': len(rows), 'valid': len(results), 'failed': len(failures), 'unscheduled': len(rows)-len(results)-len(failures),
        'new_cache_entries_this_run': new, 'model_versions': sorted({r['model_version'] for r in results}),
        'dataset_sha256': file_hash(target), 'prompt_sha256': PROMPT_HASH, 'schema': SCHEMA,
        'median_inference_latency_ms': latencies[len(latencies)//2] if latencies else None,
        'p95_inference_latency_ms': latencies[int(.95*(len(latencies)-1))] if latencies else None,
        'usage': {k: sum(r['token_usage'][k] for r in calls.values()) for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')},
        'successful_inference_estimated_cost_usd': sum(r['inference_cost'] for r in calls.values()),
        'billing_basis': 'Documented standard token rates with cached-token discount; includes successful cached requests once. Failed or timed-out requests may have unobserved costs.',
        'hosted_tools': [], 'absolute_dates_exposed': False, 'symbols_exposed': False,
        'modes': {**MODAL_FIELDS, 'AI_OFF': [], 'AI_COMBINED_ANALYSIS': list(SCHEMA['properties'])},
    })


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('category', choices=MODEL_CONFIG)
    parser.add_argument('--workers', type=int, default=12)
    parser.add_argument('--probe', action='store_true')
    args = parser.parse_args()
    run(args.category, args.workers, args.probe)
