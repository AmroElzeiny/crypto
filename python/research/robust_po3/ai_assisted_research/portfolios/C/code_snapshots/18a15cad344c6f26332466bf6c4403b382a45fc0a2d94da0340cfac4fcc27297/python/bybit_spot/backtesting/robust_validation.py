"""Chronological selection, Pareto analysis and block-resampled stress evidence."""

from __future__ import annotations

from dataclasses import asdict, replace
from itertools import product

import numpy as np

from .robust_config import ResearchConfig, fingerprint

FAMILIES = {
    "risk_fraction": [0.001, 0.0025, 0.005],
    "open_risk_fraction": [0.005, 0.01, 0.02],
    "max_positions": [2, 4, 6, 8],
    "max_leverage": [1, 2, 3, 5],
    "target_rr": [1.25, 1.5, 1.75, 2, 2.5, 3],
    "sweep_rvol": [1, 1.5, 2, 2.5, 3],
    "reaction_rvol": [1, 1.3, 1.5, 2],
    "displacement_rvol": [1.2, 1.5, 1.8, 2],
    "volume_lookback": [32, 48, 96, 192],
    "volume_baseline": ["SMA", "EMA", "MEDIAN", "TRIMMED_MEAN"],
    "setup_bars": [14, 21, 28, 42],
    "displacement_atr": [0.8, 1, 1.2, 1.5],
    "displacement_body": [0.45, 0.55, 0.65, 0.75],
    "regime_filter": ["none", "htf_trend", "structure", "btc_bias", "adx", "volatility"],
}
SPLITS = [
    {"name": "fold1", "train": ["2026-01-01", "2026-05-01"],
     "validation": ["2026-05-01", "2026-06-01"], "test": ["2026-06-01", "2026-08-01"]},
    {"name": "fold2", "train": ["2026-01-01", "2026-07-01"],
     "validation": ["2026-07-01", "2026-08-01"], "test": ["2026-08-01", "2026-10-01"]},
    {"name": "fold3", "train": ["2026-01-01", "2026-09-01"],
     "validation": ["2026-09-01", "2026-10-01"], "test": ["2026-10-01", "2026-12-10"]},
]


def baseline_specs():
    return ([{"universe": u, "period": p, "direction": d}
             for u, p, d in product(("A", "B"), ("M5", "M15", "M30"),
                                    ("LONG_ONLY", "SHORT_ONLY", "BOTH"))]
            + [{"universe": "C", "period": "M15", "direction": "BOTH"}])


def one_family(config: ResearchConfig, name: str):
    return [replace(config, **{name: value}) for value in FAMILIES[name]
            if name != "risk_fraction" or value <= config.open_risk_fraction]


def elapsed_time_configs(config: ResearchConfig):
    # 28 M15 bars represent seven hours. Durations are expressed before the entry.
    return {period: replace(config, setup_bars=420//minutes)
            for period, minutes in (("M5", 5), ("M15", 15), ("M30", 30))}


def frontier(rows: list[dict]):
    objectives = ("net_return", "profit_factor", "sharpe", "sortino", "calmar")
    eligible = [row for row in rows if row.get("research_constraints_pass", False)
                and row.get("liquidations", 0) == 0
                and all(row.get(key) is not None and np.isfinite(row[key]) for key in objectives)
                and row.get("max_equity_drawdown") is not None]
    result = []
    for candidate in eligible:
        dominated = False
        vector = [candidate[key] for key in objectives]+[-candidate["max_equity_drawdown"]]
        for other in eligible:
            compared = [other[key] for key in objectives]+[-other["max_equity_drawdown"]]
            if all(a >= b for a, b in zip(compared, vector)) and any(a > b for a, b in zip(compared, vector)):
                dominated = True
                break
        if not dominated:
            result.append(candidate)
    return result


def passes_research_targets(row, min_trades=30, secondary=False):
    return (row.get("research_constraints_pass", False) and row["trades"] >= min_trades
            and row.get("expectancy") is not None and row["expectancy"] > 0
            and row.get("profit_factor") is not None and row["profit_factor"] > 1.3
            and row["max_equity_drawdown"] < (0.15 if secondary else 0.10))


def training_rank(row):
    # Missing ratios are dominated, not silently replaced by favorable values.
    def value(key):
        x = row.get(key)
        return x if x is not None and np.isfinite(x) else -1e20
    positive_months = row.get("positive_month_fraction", 0)
    return (passes_research_targets(row), passes_research_targets(row, secondary=True),
            row.get("trades", 0) >= 30, value("expectancy") > 0,
            positive_months, -row["max_equity_drawdown"], value("calmar"), value("sharpe"))


def adjacent_parameters(left, right):
    changed = [key for key in FAMILIES if left[key] != right[key]]
    if len(changed) != 1:
        return False
    key = changed[0]
    if isinstance(left[key], str):
        return True
    grid = FAMILIES[key]
    return abs(grid.index(left[key])-grid.index(right[key])) == 1


def block_bootstrap(daily_returns, repetitions=1000, block_days=7, seed=20261211):
    values = np.asarray(daily_returns, dtype=float)
    if len(values) < block_days*2 or not np.all(np.isfinite(values)) or np.any(values <= -1):
        return {"available": False, "reason": "insufficient or invalid daily return observations"}
    rng = np.random.default_rng(seed)
    final, dd = [], []
    for _ in range(repetitions):
        starts = rng.integers(0, len(values)-block_days+1, size=int(np.ceil(len(values)/block_days)))
        path = np.concatenate([values[i:i+block_days] for i in starts])[:len(values)]
        equity = np.concatenate(([1.0], np.cumprod(1+path)))
        final.append(equity[-1]-1)
        dd.append(float(np.max(1-equity/np.maximum.accumulate(equity))))
    return {"available": True, "seed": seed, "repetitions": repetitions, "block_days": block_days,
            "loss_probability": float(np.mean(np.asarray(final) < 0)),
            "return_percentiles": dict(zip(("p05", "p50", "p95"), np.quantile(final, [0.05, 0.5, 0.95]).tolist())),
            "drawdown_percentiles": dict(zip(("p05", "p50", "p95"), np.quantile(dd, [0.05, 0.5, 0.95]).tolist())),
            "method": "Overlapping fixed-length blocks of daily portfolio returns"}


def research_plan():
    return {
        "base_config": asdict(ResearchConfig()), "baselines": baseline_specs(),
        "parameter_families": FAMILIES, "walk_forward": SPLITS,
        "elapsed_time_setup_bars": {p: c.setup_bars for p, c in elapsed_time_configs(ResearchConfig()).items()},
        "cost_multipliers": [0.5, 1, 1.5, 2, 3], "bootstrap": {"repetitions": 1000, "block_days": 7},
        "data_status": "2026 already examined; every validation/test split is research out-of-sample, not untouched holdout",
        "candidate_selection_bias": "Universes B and C were selected after prior 2026 inspection",
        "future_holdout": {"start": "2026-12-12", "selection": "locked before collection",
                           "minimum_days": 90, "optimization_permitted": False},
    }
