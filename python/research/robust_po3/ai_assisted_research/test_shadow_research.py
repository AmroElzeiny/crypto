"""Focused offline tests for causal snapshots and observer isolation."""

import json

import numpy as np
import pytest
from jsonschema import ValidationError

from bybit_spot.backtesting.robust_config import ResearchConfig, fingerprint, write_compressed_json, read_compressed_json
import shadow_inference as observer
from snapshots import STAGES, snapshot


def observation():
    candles = np.tile([100., 101., 99., 100., 4.], (180, 1))
    position = 120
    stamp = position*900
    stages = dict.fromkeys(STAGES, {'start': stamp-1800, 'last_start': stamp-900, 'maximum': False, 'rvol': 2,
                                   'historical_percentile': 90, 'volume_acceleration': 2, 'anomaly_score': 1})
    signal = {'time': stamp, 'id': 'XYZ|buy|106200|105300|105300', 'symbol': 'XYZ', 'side': 'long', 'stop': 97.,
              'atr': 1, 'adx': 20, 'volatility': .02, 'htf_trend': 'bull', 'market_structure': 'bull',
              'setup_bars': 6, 'score': 4, 'fvg_lower': 99, 'fvg_upper': 100,
              'stage_metrics': {'stages': stages, 'reaction_to_sweep_rvol': 1}}
    return candles, signal, position


def test_snapshot_depends_only_on_completed_candles_and_strictly_earlier_funding():
    candles, signal, position = observation()
    def calculate(data, at_boundary, future):
        source = (0, data, [signal['time']-60, signal['time'], signal['time']+60], [.001, at_boundary, future])
        return snapshot(signal, source, source, {'XYZ': source}, ResearchConfig())
    first = calculate(candles, 1., 2.)
    candles[position:] = 10000
    second = calculate(candles, 9., 10.)
    assert first == second
    assert first['prior_funding_rates'] == [.001]
    assert first['buffered_stop_as_fraction_of_last_close'] == .03


def test_invalid_or_executable_output_is_rejected():
    payload = {**{k: v[0] for k, v in observer.ENUMS.items()}, **dict.fromkeys(observer.SCORES, 50),
               'observable_evidence': ['adx'], 'missing_data': ['order_book']}
    assert observer.validate(json.dumps(payload)) == payload
    for bad in ({**payload, 'action': 'BUY'}, {**payload, 'overall_setup_quality_score': 101},
                {**payload, 'market_regime': 'BUY'}, {**payload, 'observable_evidence': ['APPROVE']}):
        with pytest.raises(ValidationError):
            observer.validate(json.dumps(bad))


@pytest.mark.parametrize('error', [TimeoutError('timeout'), ValidationError('invalid'), ValueError('missing response')])
def test_shadow_failures_remain_sidecar_only(tmp_path, monkeypatch, error):
    monkeypatch.setattr(observer, 'ROOT', tmp_path)
    monkeypatch.setenv('OPENAI_API_KEY', 'test-value')
    candles, signal, _ = observation()
    market = (0, candles, [], [])
    obs = snapshot(signal, market, market, {'XYZ': market}, ResearchConfig())
    row = {'signal_id': 'test', 'decision_timestamp': signal['time'], 'snapshot_sha256': fingerprint(obs), 'observables': obs}
    write_compressed_json(tmp_path/'pretrade_snapshots.json.gz', [row])
    ledger = tmp_path/'portfolios'/'trade_ledger.txt'
    ledger.parent.mkdir()
    ledger.write_text('intact')
    def fail(*args):
        raise error
    monkeypatch.setattr(observer, 'inference', fail)
    observer.run('lightweight', 1)
    assert ledger.read_text() == 'intact'
    assert read_compressed_json(tmp_path/'pretrade/lightweight.json.gz') == []
    failures = json.loads((tmp_path/'pretrade/lightweight_failures.json').read_text())
    assert failures[0]['status'] == 'unavailable'
