"""Post-signal actual and independent one-position outcomes. No inference access."""

from collections import Counter, defaultdict
from decimal import ROUND_FLOOR
import json

import numpy as np

from bybit_spot.backtesting.robust_asymmetric import FULL, epoch
from bybit_spot.backtesting.robust_asymmetric_ai import decision_key
from bybit_spot.backtesting.robust_config import read_compressed_json, write_compressed_json
from bybit_spot.backtesting.robust_portfolio import entry_protection
from bybit_spot.po3_research import _round_increment
from bybit_spot.io import atomic_write_json

from replay_study import BASELINES, ROOT, load_inputs, original_baselines, verified_signals

DAY = 86400


def isolated(asset, signal, config, end, *, max_days=7, actual_quantity=None):
    """Replay original full stop/target at one-minute resolution without shared limits or other positions."""
    stamp = signal['time']
    first = (stamp-asset.start)//60
    bar, mark = asset.row(stamp)
    sign, entry, stop, distance, target = entry_protection(signal, asset, float(bar[0]), config)
    common = {'signal_id': decision_key(signal), 'decision_timestamp': stamp, 'symbol': signal['symbol'],
              'direction': signal['side'], 'entry': entry, 'stop': stop, 'target': target, 'stop_fraction': distance/entry}
    if distance <= 0 or min(stop, target) <= 0:
        return {**common, 'status': 'invalid_protection'}
    if distance/entry+1e-12 < config.minimum_stop_fraction:
        return {**common, 'status': 'minimum_stop_distance'}
    fee, slip = config.fee_bps*config.cost_multiplier/10000, config.slippage_bps*config.cost_multiplier/10000
    adverse_stop = stop*(1-sign*slip)
    unit_risk = sign*(entry-adverse_stop)+(entry+adverse_stop)*fee
    cap = min(config.max_leverage, config.directional_leverage, config.cluster_leverage)*config.capital/float(mark[0])
    quantity = actual_quantity if actual_quantity is not None else _round_increment(
        min(config.capital*config.risk_fraction/unit_risk, cap, asset.maximum_quantity), asset.step, ROUND_FLOOR)
    if quantity < asset.minimum_quantity or quantity*entry < asset.minimum_value:
        return {**common, 'status': 'instrument_minimum'}
    last = min(end, stamp+max_days*DAY) if max_days is not None else end
    n = (last-stamp)//60
    bars = asset.trade[first:first+n]
    marks = asset.mark[first:first+n]
    stopped = bars[:, 2] <= stop if sign > 0 else bars[:, 1] >= stop
    targeted = bars[:, 1] >= target if sign > 0 else bars[:, 2] <= target
    exits = np.flatnonzero(stopped | targeted)
    idx = int(exits[0]) if len(exits) else n-1
    charges = [(t, sign*quantity*float(asset.row(t)[1][0])*rate) for t, rate in asset.funding.items()
               if stamp < t <= stamp+idx*60]
    # Check a single account with the same maintenance and adverse mark convention. The
    # vector bound skips the per-minute tier lookup only when even the highest margin rate is safe.
    adverse_marks = marks[:idx+1, 2 if sign > 0 else 1]
    max_maintenance = max(float(t['maintenanceMargin']) for t in asset.tiers)
    entry_fee = quantity*entry*fee
    funding_upper = sum(max(0, dollars) for _, dollars in charges)
    lowest_equity = config.capital-entry_fee-funding_upper+quantity*np.min(sign*(adverse_marks-entry))
    max_tier_cost = quantity*float(adverse_marks.max())*(max_maintenance+fee)
    liquidation = False
    if lowest_equity <= max_tier_cost:
        funding = dict(charges)
        paid = 0.0
        for i, price in enumerate(adverse_marks):
            at = stamp+i*60
            paid += funding.get(at, 0)
            equity = config.capital-entry_fee-paid+quantity*sign*(price-entry)
            if equity <= asset.maintenance(quantity, float(price), at)+quantity*price*fee:
                idx, liquidation = i, True
                break
    if liquidation:
        reason, raw = 'liquidation', float(bars[idx, 2 if sign > 0 else 1])
    elif stopped[idx]:
        reason = 'stop'
        raw = min(float(bars[idx, 0]), stop) if sign > 0 else max(float(bars[idx, 0]), stop)
    elif targeted[idx]:
        reason, raw = 'target', target
    else:
        reason = 'time_limit' if last < end else 'history_end_censored'
        raw = float(bars[idx, 3])
    closed = stamp+(idx+1)*60
    favorable = bars[:idx, 1 if sign > 0 else 2]
    adverse = bars[:idx, 2 if sign > 0 else 1]
    mfe = max(0., float(np.max(sign*(favorable-entry)))) if len(favorable) else 0.
    mae = min(0., float(np.min(sign*(adverse-entry)))) if len(adverse) else 0.
    if reason == 'stop':
        mae = min(mae, sign*(raw-entry))
    elif reason != 'liquidation':
        best = target if reason == 'target' else bars[idx, 1 if sign > 0 else 2]
        mfe = max(mfe, sign*(best-entry))
        mae = min(mae, sign*(bars[idx, 2 if sign > 0 else 1]-entry))
    funding_cost = sum(dollars for t, dollars in charges if t < closed)
    fill = raw*(1-sign*slip)
    gross = quantity*sign*(fill-entry)
    commissions = entry_fee+quantity*fill*(fee+(config.liquidation_fee_bps/10000 if liquidation else 0))
    net = gross-commissions-funding_cost
    slippage = quantity*(abs(float(bar[0])-entry)+abs(raw-fill))
    risk = quantity*unit_risk
    return {**common, 'status': 'closed' if reason != 'history_end_censored' else 'censored', 'reason': reason,
            'opened': stamp, 'closed': closed, 'quantity': quantity, 'exit': fill, 'net_pnl': net, 'gross_pnl': gross,
            'net_r': net/risk, 'stop_risk': risk, 'mfe_r': mfe/unit_risk, 'mae_r': mae/unit_risk,
            'transaction_cost_r': (commissions+slippage+funding_cost)/risk, 'commission': commissions,
            'slippage_cost': slippage, 'funding_cost': funding_cost, 'duration_minutes': (closed-stamp)//60}


def actual_ledger(folder, name):
    rows = read_compressed_json(folder/'trades.json.gz')
    return [{**r, 'baseline': name, 'signal_id': decision_key(r), 'decision_timestamp': r['time'],
             'direction': r['side'], 'net_r': r['net_pnl']/r['entry_stop_risk'], 'mfe_r': r['mfe_usdt']/r['entry_stop_risk'],
             'mae_r': r['mae_usdt']/r['entry_stop_risk'], 'transaction_cost_r':
             (r['entry_commission']+r['exit_commission']+r['slippage_cost']+r['funding_cost'])/r['entry_stop_risk'],
             'duration_minutes': (r['closed']-r['opened'])//60, 'status': 'closed'} for r in rows]


def risk_attribution(assets, signals, configs, replacements, end):
    lookup = {decision_key(s): s for s in signals}
    diagnostics, controls = [], []
    for row in replacements:
        name, folder = row['baseline'], ROOT/row['path']
        ledger = actual_ledger(folder, name)
        reductions = [r for r in ledger if r['reason'] in ('portfolio_risk_reduction', 'portfolio_partial_risk_reduction')]
        comparison = []
        for r in reductions:
            s = lookup[r['signal_id']]
            counterfactual = isolated(assets[s['symbol']], s, configs[name], end, max_days=None, actual_quantity=r['quantity'])
            delta = counterfactual.get('net_pnl')
            comparison.append({'policy': row.get('risk_policy', 'original'), 'baseline': name,
                               'signal_id': r['signal_id'], 'actual_exit_reason': r['reason'], 'actual_closed': r['closed'],
                               'actual_quantity': r['quantity'], 'actual_net_pnl': r['net_pnl'],
                               'actual_cost': r['entry_commission']+r['exit_commission']+r['slippage_cost']+r['funding_cost'],
                               'isolated': counterfactual, 'isolated_minus_actual_pnl': delta-r['net_pnl'] if delta is not None else None})
        diagnostics.extend(comparison)
        position_pnl = defaultdict(float)
        for leg in ledger:
            position_pnl[leg['signal_id']] += leg['net_pnl']
        position_profit = sum(p for p in position_pnl.values() if p > 0)
        position_loss = -sum(p for p in position_pnl.values() if p < 0)
        controls.append({**row, 'exit_legs': len(ledger), 'unique_open_positions': len({r['signal_id'] for r in ledger}),
                         'position_profit_factor': position_profit/position_loss if position_loss else None,
                         'exit_reasons': dict(Counter(r['reason'] for r in ledger)), 'reduced_legs': len(reductions),
                         'unique_reduced_positions': len({r['signal_id'] for r in reductions}),
                         'reduced_net_pnl': sum(r['net_pnl'] for r in reductions),
                         'reduced_leg_cost': sum(r['actual_cost'] for r in comparison),
                         'isolated_exit_reasons_for_reduced_quantity': dict(Counter(r['isolated'].get('reason', r['isolated']['status']) for r in comparison)),
                         'isolated_vs_actual_net_pnl_for_reduced_quantity': sum(r['isolated_minus_actual_pnl'] or 0 for r in comparison)})
    write_compressed_json(ROOT/'premature_closure_pairs.json.gz', diagnostics)
    atomic_write_json(ROOT/'risk_attribution.json', controls)


def generate(mode):
    assets, _, selected = load_inputs()
    configs = {name: original[0] for name, original in original_baselines().items()}
    signals = verified_signals(selected, configs['A'])
    left, end = map(epoch, FULL)
    valid = {decision_key(s): s for s in signals if not s['rejection'] and left <= s['time'] < end}
    baseline_reproduction = json.loads((ROOT/'baseline_reproduction.json').read_text())
    if mode == 'risk_attribution':
        variants = json.loads((ROOT/'risk_portfolios.json').read_text())
        risk_attribution(assets, signals, configs, [*baseline_reproduction.values(), *[v for v in variants if v['cost_scenario'] == 'baseline']], end)
        return
    actual, counterfactuals, counts = [], [], []
    for name in BASELINES:
        folder = ROOT/baseline_reproduction[name]['path']
        ledger = actual_ledger(folder, name)
        actual.extend(ledger)
        accepted = {r['signal_id'] for r in ledger}
        rejections = {decision_key(s): s['reason'] for s in read_compressed_json(folder/'rejections.json.gz')}
        values = [{**isolated(assets[s['symbol']], s, configs[name], end), 'baseline': name,
                   'actual_admission': 'accepted' if key in accepted else rejections.get(key, 'unmatched')}
                  for key, s in valid.items()]
        assert not any(r['actual_admission'] == 'unmatched' for r in values)
        counterfactuals.extend(values)
        counts.append({'baseline': name, 'executed': len(ledger), 'evaluated': len(values),
                       'outcome_status': dict(Counter(r['status'] for r in values)),
                       'admissions': dict(Counter(r['actual_admission'] for r in values))})
    write_compressed_json(ROOT/'actual_outcomes.json.gz', actual)
    write_compressed_json(ROOT/'isolated_outcomes.json.gz', counterfactuals)
    atomic_write_json(ROOT/'outcome_manifest.json', {'counts': counts, 'horizon_days': 7,
                      'isolated_equity': 'One 100,000 USDT account per opportunity. Funding and maintenance retained, no shared-portfolio risk cuts or simultaneous positions.',
                      'excursions': 'One-minute conservative stop-first. Closing-minute MFE capped at target and excluded on stop.',
                      'risk_limits': 'Exchange sizing and margin approximated from the same current instrument metadata and risk tiers.'})


if __name__ == '__main__':
    import sys
    generate(sys.argv[1] if len(sys.argv) > 1 else 'outcomes')
