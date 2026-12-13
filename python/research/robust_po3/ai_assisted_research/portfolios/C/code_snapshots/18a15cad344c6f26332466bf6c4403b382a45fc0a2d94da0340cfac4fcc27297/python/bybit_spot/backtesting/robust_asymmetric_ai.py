"""Causal research-only outcome labels, logistic veto, and dynamic contract selection."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .robust_config import fingerprint
from .robust_portfolio import entry_protection

DAY = 86400
LABEL_DAYS = 7
MIN_MODELED_TRADES = 100
MODEL_PENALTY = 0.1
FEATURES = (
    "short", "price_score", "setup_bars", "atr_fraction", "adx",
    "aligned_htf", "aligned_structure", "fvg_width_in_atr",
) + tuple(f"{stage}_{value}" for stage in ("liquidity_sweep", "reaction", "displacement")
          for value in ("rvol", "historical_percentile"))


def features(signal):
    side = "bear" if signal["side"] == "short" else "bull"
    atr = signal["atr"] or 0
    low, high = signal["fvg_lower"], signal["fvg_upper"]
    stages = signal["stage_metrics"]["stages"]
    return [
        float(signal["side"] == "short"), signal["score"], signal["setup_bars"],
        signal["volatility"] or 0, signal["adx"] or 0, float(signal["htf_trend"] == side),
        float(signal["market_structure"] == side), (high-low)/atr if atr and low is not None else 0,
    ] + [stages[stage][value] or 0 for stage in ("liquidity_sweep", "reaction", "displacement")
         for value in ("rvol", "historical_percentile")]


def isolated_outcome(asset, signal, config):
    """Cost-adjusted unit-stop outcome for training, independent of portfolio acceptance."""
    stamp = signal["time"]
    first = (stamp-asset.start)//60
    if not 0 <= first < len(asset.trade):
        return None
    sign, entry, stop, distance, target = entry_protection(signal, asset, float(asset.trade[first, 0]), config)
    if distance <= 0 or stop <= 0 or target <= 0 or distance/entry+1e-12 < config.minimum_stop_fraction:
        return None
    limit = min(first+LABEL_DAYS*1440, len(asset.trade))
    bars = asset.trade[first:limit]
    stops = bars[:, 2] <= stop if sign == 1 else bars[:, 1] >= stop
    targets = bars[:, 1] >= target if sign == 1 else bars[:, 2] <= target
    hits = np.flatnonzero(stops | targets)
    if len(hits):
        n = int(hits[0])
        price = (min(float(bars[n, 0]), stop) if sign == 1 else max(float(bars[n, 0]), stop)) if stops[n] else target
    elif limit-first == LABEL_DAYS*1440:
        n = len(bars)-1
        price = float(bars[n, 3])
    else:
        return None
    closed = stamp+(n+1)*60
    charges = sum(sign*float(asset.row(t)[1][0])*rate
                  for t, rate in asset.funding.items() if stamp < t < closed)
    slip = config.slippage_bps*config.cost_multiplier/10000
    fee = config.fee_bps*config.cost_multiplier/10000
    exit_fill = price*(1-sign*slip)
    adverse_stop = stop*(1-sign*slip)
    risk = sign*(entry-adverse_stop)+(entry+adverse_stop)*fee
    realized_r = (sign*(exit_fill-entry)-(entry+exit_fill)*fee-charges)/risk
    return closed, realized_r


def outcomes(assets, signals, config):
    # Multiple confirmations can share the same stable setup ID. Train on one per setup.
    seen = set()
    result = []
    for row in signals:
        if row["rejection"] or row["id"] in seen:
            continue
        seen.add(row["id"])
        outcome = isolated_outcome(assets[row["symbol"]], row, config)
        if outcome is not None:
            result.append((row, *outcome))
    return result


def decision_key(signal):
    return f"{signal['id']}@{signal['time']}"


def monthly_boundaries(start, end):
    date = datetime.fromtimestamp(start, UTC)
    boundaries = [start]
    while True:
        year, month = date.year+(date.month == 12), date.month%12+1
        date = datetime(year, month, 1, tzinfo=UTC)
        t = int(date.timestamp())
        if t >= end:
            return boundaries
        boundaries.append(t)


def train_model(labels, cutoff):
    fitted = [(row, r) for row, closed, r in labels if closed <= cutoff]
    evidence = {"cutoff": cutoff, "training_trades": len(fitted), "feature_order": FEATURES,
                "training_hash": fingerprint([(decision_key(row), r) for row, r in fitted])}
    classes = [int(r > 0) for _, r in fitted]
    if len(fitted) < MIN_MODELED_TRADES or min(classes.count(0), classes.count(1)) < 15:
        return None, {**evidence, "status": "warmup_pass_through"}
    model = make_pipeline(StandardScaler(), LogisticRegression(C=MODEL_PENALTY, max_iter=500, random_state=0))
    model.fit([features(row) for row, _ in fitted], classes)
    scaler, estimator = model.steps[0][1], model.steps[1][1]
    avg_win = float(np.mean([r for _, r in fitted if r > 0]))
    avg_loss = float(np.mean([-r for _, r in fitted if r <= 0]))
    return model, {**evidence, "status": "fitted", "mean": scaler.mean_.tolist(),
                   "scale": scaler.scale_.tolist(), "coef": estimator.coef_[0].tolist(),
                   "intercept": float(estimator.intercept_[0]), "regularization_c": MODEL_PENALTY,
                   "probability_threshold": avg_loss/(avg_win+avg_loss),
                   "mean_win_r": avg_win, "mean_loss_r": avg_loss}


def infer_decisions(labels, signals, boundaries, end):
    decisions, models = {}, []
    for cutoff, right in zip(boundaries, [*boundaries[1:], end]):
        model, evidence = train_model(labels, cutoff)
        model_id = fingerprint(evidence)
        models.append({**evidence, "model_id": model_id})
        candidates = [s for s in signals if cutoff <= s["time"] < right and not s["rejection"]]
        if model is not None and candidates:
            probabilities = model.predict_proba([features(s) for s in candidates])[:, 1]
            floor = evidence["probability_threshold"]
            for signal, value in zip(candidates, probabilities):
                decisions[decision_key(signal)] = {"allow": bool(value >= floor), "probability": float(value),
                                                  "model_id": model_id, "status": "fitted"}
        else:
            for signal in candidates:
                decisions[decision_key(signal)] = {"allow": True, "probability": None,
                                                  "model_id": model_id, "status": evidence["status"]}
    return decisions, models


def dynamic_universe(labels, cutoff, available):
    """Contracts with positive cost-adjusted expectancy in distinct closed training cohorts."""
    eligible = defaultdict(lambda: defaultdict(list))
    for row, closed, r in labels:
        if closed <= cutoff and row["time"] >= cutoff-120*DAY:
            cohort = datetime.fromtimestamp(row["time"], UTC).strftime("%Y-%m")
            eligible[row["symbol"]][cohort].append(r)
    evidence = {}
    for symbol in sorted(available):
        cohorts = eligible[symbol]
        count = sum(map(len, cohorts.values()))
        net = sum(sum(values) for values in cohorts.values())
        positive = sum(len(values) >= 2 and sum(values) > 0 for values in cohorts.values())
        evidence[symbol] = {"trades": count, "expectancy_r": net/count if count else None,
                            "positive_cohorts": positive, "selected": count >= 6 and net > 0 and positive >= 2,
                            "cohorts": {key: {"trades": len(values), "net_r": sum(values)}
                                        for key, values in sorted(cohorts.items())}}
    return evidence
