"""Numerical predicates for offline portfolio replays. No model dependencies."""


def rule_value(name, values):
    stages = values['stages']
    sweep = stages['liquidity_sweep'] or {}
    if name == 'sweep_rejection':
        depth, rejection = sweep.get('sweep_depth_20bar_atr'), sweep.get('close_rejection_fraction')
        return depth*rejection if depth is not None and rejection is not None else None
    if name == 'trend_alignment':
        adx = values['coin_adx']
        sign = 1 if values['direction'] == 'long' else -1
        trend = {'bull': 1, 'bear': -1}.get(values['higher_timeframe_bias'], 0)
        structure = {'bull': 1, 'bear': -1}.get(values['market_structure'], 0)
        return adx*sign*(trend+structure)/2 if adx is not None else None
    if name == 'duration_atr':
        atr = values['atr_fraction']
        return values['setup_bars']*atr if atr is not None else None
    if name == 'displacement_body':
        return (stages['displacement'] or {}).get('body_fraction')
    return values[{'reaction_ratio': 'reaction_to_sweep_rvol', 'retracement_ratio': 'retracement_to_displacement_rvol',
                   'fvg_atr': 'fvg_width_atr', 'cost_to_stop': 'estimated_round_trip_cost_to_close_stop'}[name]]


def rule_passes(rule, values):
    value = rule_value(rule['feature'], values)
    if value is None:
        return False
    return value >= rule['threshold'] if rule['operation'] == 'ge' else value <= rule['threshold']
