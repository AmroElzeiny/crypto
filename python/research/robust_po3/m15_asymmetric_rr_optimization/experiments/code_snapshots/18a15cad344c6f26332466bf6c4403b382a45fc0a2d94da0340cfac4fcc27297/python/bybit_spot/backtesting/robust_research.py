"""Reproducible PO3 research CLI with explicit historical-data readiness gates."""

from __future__ import annotations

import argparse
import csv
import json
import math
from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import numpy as np

from ..historical import epoch_ms
from ..io import atomic_write_json
from .robust_config import ResearchConfig, code_identity, file_hash, fingerprint
from .robust_data import load_marks, load_tiers
from .robust_portfolio import Asset, replay_portfolio
from .robust_signals import prepare_signals, select_universe
from .robust_validation import (
    FAMILIES, SPLITS, baseline_specs, block_bootstrap, elapsed_time_configs, frontier,
    one_family, passes_research_targets, research_plan, training_rank, adjacent_parameters,
)

_STUDY_CODE = None


def load_assets(history_root: Path, source_root: Path, selected, allow_current_tiers=False):
    assets, audit = {}, {}
    for spot, row, _, _ in selected:
        symbol = row["contract"]
        info = row["history"]
        folder = history_root/"history"/symbol
        candles = folder/(info["native_symbol"]+".history.csv")
        try:
            if info.get("contract_type") != "LinearPerpetual" or info.get("settle_coin") != "USDT":
                raise ValueError("verified linear USDT contract mapping required")
            actual = file_hash(candles)
            if actual != info["history_sha256"]:
                raise ValueError("trade history digest mismatch")
            start = epoch_ms(date(2026, 1, 1))//1000
            end = epoch_ms(date(2026, 12, 10))//1000
            rows = np.full(((end-start)//60, 4), np.nan)
            previous = -1
            with candles.open(newline="") as stream:
                for values in csv.reader(stream):
                    stamp = int(values[0])
                    if stamp <= previous:
                        raise ValueError("out-of-order/duplicate trade candles")
                    previous = stamp
                    if start <= stamp < end:
                        if stamp % 60:
                            raise ValueError("misaligned trade timestamp")
                        rows[(stamp-start)//60] = [float(x) for x in values[1:5]]
            if not np.all(np.isfinite(rows)) or np.any(rows <= 0):
                raise ValueError("incomplete or invalid trade candles")
            marks, mark_info = load_marks(source_root/symbol/"marks.npy", start, end)
            if mark_info["symbol"] != symbol or mark_info["category"] != "linear":
                raise ValueError("mark symbol/category mismatch")
            tiers, tier_info = load_tiers(source_root/symbol/"current_risk_tiers.json",
                                          require_historical=not allow_current_tiers)
            if tier_info.get("historical"):
                if min(t["effective_start"] for t in tiers) > start or max(t["effective_end"] for t in tiers) < end:
                    raise ValueError("historical margin schedules do not cover the test period")
            if any(row.get("symbol") != symbol for row in tiers):
                raise ValueError("maintenance-tier contract mismatch")
            funding_path = source_root/symbol/"funding.json"
            funding_rows = json.loads(funding_path.read_text())
            funding = {}
            for item in funding_rows:
                timestamp = int(item["fundingRateTimestamp"])
                stamp = timestamp//1000
                rate = float(item["fundingRate"])
                if timestamp % 60000 or item["symbol"] != symbol or not start <= stamp < end or not math.isfinite(rate):
                    raise ValueError("funding identity, timestamp or rate invalid")
                if stamp in funding:
                    raise ValueError("duplicate funding timestamp")
                funding[stamp] = rate
            if not funding or min(funding)-start > 86400 or end-max(funding) > 86400:
                raise ValueError("funding endpoint coverage incomplete")
            if max(np.diff(sorted(funding)), default=0) > 86400:
                raise ValueError("funding history has an unexplained gap above 24 hours")
            provenance = {"trade_sha256": actual, "mark": mark_info,
                          "funding_sha256": file_hash(funding_path),
                          "tiers_sha256": file_hash(source_root/symbol/"current_risk_tiers.json"),
                          "instrument_snapshot": info, "historical_tiers": tier_info.get("historical", False)}
            assets[symbol] = Asset(symbol, start, rows, marks, funding, Decimal(info["tick_size"]),
                                   Decimal(info["quantity_step"]), float(info["minimum_quantity"]),
                                   float(info.get("min_order_value") or 0),
                                   float(info.get("max_quantity") or float("inf")), tiers, provenance,
                                   bool(tier_info.get("historical")))
            audit[spot] = {"status": "ready", "contract": symbol, "provenance": provenance}
        except (ValueError, KeyError, OSError) as exc:
            audit[spot] = {"status": "blocked", "contract": symbol, "reason": str(exc)}
    return assets, audit


def build_signals(history, cache, selected, config):
    signals = []
    for _, row, period, direction in selected:
        symbol = row["contract"]
        prepared = prepare_signals(history/"history"/symbol, symbol, period, config, cache)
        signals.extend(signal for signal in prepared["signals"]
                       if direction == "BOTH" or signal["side"] == ("long" if direction == "LONG_ONLY" else "short"))
    return sorted(signals, key=lambda row: (row["time"], row["symbol"], row["id"]))


def enrich(summary, folder):
    monthly = json.loads((folder/"monthly.json").read_text())
    summary = dict(summary)
    summary["positive_month_fraction"] = sum(row["pnl"] > 0 for row in monthly)/len(monthly) if monthly else 0
    grouped = summary["grouped"]
    positive = sum(max(0, row["net_pnl"]) for row in grouped["symbol"].values())
    summary["largest_symbol_profit_share"] = (
        max((row["net_pnl"] for row in grouped["symbol"].values()), default=0)/positive if positive else None
    )
    return summary


def experiment(assets, signals, config, span, output, label, allow_current_tiers):
    if _STUDY_CODE is not None and code_identity() != _STUDY_CODE:
        raise RuntimeError("Research sources changed after study start; refusing mixed-code experiment")
    left, right = [epoch_ms(date.fromisoformat(x))//1000 for x in span]
    split = {"label": label, "span": span, "previously_examined_2026": True}
    key = fingerprint({"config": asdict(config), "signals": fingerprint(signals), "span": span,
                       "label": label, "code": code_identity(),
                       "datasets": {s: a.provenance for s, a in sorted(assets.items())},
                       "allow_current_tiers": allow_current_tiers})
    folder = output/"experiments"/key
    summary = replay_portfolio(assets, signals, config, left, right, folder, split, allow_current_tiers)
    return enrich(summary, folder), folder


def run_study(args):
    global _STUDY_CODE
    _STUDY_CODE = code_identity()
    universe = json.loads((args.history/"resume_status.json").read_text())
    config = ResearchConfig(**(json.loads(args.parameters.read_text()) if args.parameters else {}))
    args.output.mkdir(parents=True, exist_ok=True)
    plan = research_plan()
    atomic_write_json(args.output/"research_plan.json", plan)
    # Preflight the complete requested universe before any selection or optimization.
    selected = select_universe(universe, "A", "M15", "BOTH")
    assets, audit = load_assets(args.history, args.sources, selected, args.allow_current_tiers)
    atomic_write_json(args.output/"data_readiness.json", audit)
    if len(assets) != len(selected):
        atomic_write_json(args.output/"status.json", {
            "status": "BLOCKED_DATA", "requested_complete_symbols": len(selected), "ready_symbols": len(assets),
            "optimization_started": False, "reason": "Required historical price, mark, funding or risk-tier data missing",
            "code": code_identity(),
        })
        return 2
    summaries, selections, validation_evidence = [], [], []
    for specification in baseline_specs():
        selected = select_universe(universe, **specification)
        subset = {row["contract"]: assets[row["contract"]] for _, row, _, _ in selected}
        # BTC can be a causal reference without contributing tradable signals to C.
        if config.regime_filter == "btc_bias" or not args.baselines_only:
            subset.setdefault("BTCUSDT", assets["BTCUSDT"])
        signals = build_signals(args.history, args.output/"signal_cache", selected, config)
        baseline, folder = experiment(subset, signals, config, ["2026-01-01", "2026-12-10"],
                                      args.output, {"phase": "baseline", **specification}, args.allow_current_tiers)
        summaries.append({**baseline, "specification": specification, "phase": "baseline", "path": str(folder)})
        atomic_write_json(args.output/"summaries.json", summaries)
        atomic_write_json(args.output/"status.json", {"status": "RUNNING_BASELINES",
                          "completed": len(summaries), "total": len(baseline_specs()),
                          "historical_margin_verified": False, "latest": specification})
        print("Baseline complete", specification, baseline["net_return"], baseline["max_equity_drawdown"], flush=True)
    if args.baselines_only:
        from .robust_report import write_report
        write_report(args.output)
        atomic_write_json(args.output/"pareto.json", {"baseline_full": frontier(summaries)})
        atomic_write_json(args.output/"status.json", {"status": "COMPLETE_BASELINES_RESEARCH_ONLY",
                          "completed": len(summaries), "historical_margin_verified": not args.allow_current_tiers,
                          "production_selection": None})
        return 0
    for specification in baseline_specs():
        selected = select_universe(universe, **specification)
        subset = {row["contract"]: assets[row["contract"]] for _, row, _, _ in selected}
        subset.setdefault("BTCUSDT", assets["BTCUSDT"])
        for split in SPLITS:
            current = config
            train_candidates = []
            # Training-only sequential one-family optimization.
            for family in FAMILIES:
                candidates = []
                for setting in one_family(current, family):
                    signal_rows = build_signals(args.history, args.output/"signal_cache", selected, setting)
                    result, folder = experiment(subset, signal_rows, setting, split["train"], args.output,
                        {"phase": "training", "fold": split["name"], "family": family, **specification},
                        args.allow_current_tiers)
                    row = {**result, "parameters": asdict(setting), "path": str(folder)}
                    candidates.append(row)
                    train_candidates.append(row)
                    atomic_write_json(args.output/"status.json", {
                        "status": "RUNNING_TRAINING", "specification": specification,
                        "fold": split["name"], "family": family, "value": asdict(setting)[family],
                        "historical_margin_verified": False, "latest_experiment": str(folder),
                    })
                winner = max(candidates, key=training_rank)
                current = ResearchConfig(**winner["parameters"])
            # Interactions require a train-tested neighborhood with at least two
            # neighboring positive-expectancy configurations below the secondary DD cap.
            stable = []
            unique_candidates = {fingerprint(row["parameters"]): row for row in train_candidates}
            for candidate in unique_candidates.values():
                if not passes_research_targets(candidate, secondary=True):
                    continue
                neighbors = [other for other in unique_candidates.values()
                             if adjacent_parameters(candidate["parameters"], other["parameters"])
                             and passes_research_targets(other, secondary=True)]
                if len(neighbors) >= 2:
                    stable.append(candidate)
            robust = sorted(stable, key=training_rank, reverse=True)[:3]
            interactions = []
            if len(robust) >= 2:
                for left_index, left in enumerate(robust):
                    for right in robust[left_index+1:]:
                        combined = dict(left["parameters"])
                        # Combine risk management from one robust candidate with
                        # the signal definition of the other.
                        for key in ("target_rr", "sweep_rvol", "reaction_rvol", "displacement_rvol",
                                    "volume_lookback", "volume_baseline", "setup_bars",
                                    "displacement_atr", "displacement_body", "regime_filter"):
                            combined[key] = right["parameters"][key]
                        setting = ResearchConfig(**combined)
                        rows = build_signals(args.history, args.output/"signal_cache", selected, setting)
                        result, path = experiment(subset, rows, setting, split["train"], args.output,
                            {"phase": "training_interactions", "fold": split["name"], **specification},
                            args.allow_current_tiers)
                        interactions.append({**result, "parameters": asdict(setting), "path": str(path)})
                train_candidates.extend(interactions)
                current = ResearchConfig(**max([*robust, *interactions], key=training_rank)["parameters"])
            # Validation is a gate for the selected train configuration, with no reselection.
            selected_signals = build_signals(args.history, args.output/"signal_cache", selected, current)
            valid, valid_folder = experiment(subset, selected_signals, current, split["validation"], args.output,
                {"phase": "validation", "fold": split["name"], **specification}, args.allow_current_tiers)
            tested, test_folder = experiment(subset, selected_signals, current, split["test"], args.output,
                {"phase": "test", "fold": split["name"], **specification}, args.allow_current_tiers)
            selections.append({"specification": specification, "fold": split["name"],
                               "parameters": asdict(current), "validation": valid, "test": tested,
                               "validation_path": str(valid_folder), "test_path": str(test_folder),
                               "validation_gate_pass": passes_research_targets(valid),
                               "robust_train_neighbors": len(stable), "interaction_tests": len(interactions)})
            summaries.extend({**row, "specification": specification, "phase": "training",
                              "fold": split["name"]} for row in train_candidates)
            summaries.append({**tested, "specification": specification, "phase": "test",
                              "fold": split["name"], "path": str(test_folder)})
            stress_rows = []
            for multiplier in plan["cost_multipliers"]:
                setting = replace(current, cost_multiplier=multiplier)
                result, path = experiment(subset, selected_signals, setting, split["test"], args.output,
                    {"phase": "cost_stress", "fold": split["name"], **specification}, args.allow_current_tiers)
                stress_rows.append({"multiplier": multiplier, "result": result, "path": str(path)})
            stressed, stress_path = experiment(subset, selected_signals, replace(current, correlation_stress=True),
                split["test"], args.output, {"phase": "correlation_stress", "fold": split["name"], **specification},
                args.allow_current_tiers)
            days = json.loads((test_folder/"daily_equity.json").read_text())
            equity = np.asarray([current.capital, *days.values()])
            returns = equity[1:]/equity[:-1]-1
            neighbors = []
            for family, grid in FAMILIES.items():
                value = asdict(current)[family]
                if value not in grid:
                    continue
                index = grid.index(value)
                for position in (index-1, index+1):
                    if not 0 <= position < len(grid):
                        continue
                    setting = replace(current, **{family: grid[position]})
                    neighbor_signals = build_signals(args.history, args.output/"signal_cache", selected, setting)
                    result, path = experiment(subset, neighbor_signals, setting, split["validation"], args.output,
                        {"phase": "neighbor_diagnostic", "family": family, "fold": split["name"], **specification},
                        args.allow_current_tiers)
                    neighbors.append({"family": family, "value": grid[position], "result": result, "path": str(path)})
            validation_evidence.append({
                "specification": specification, "fold": split["name"], "cost_stress": stress_rows,
                "correlation_stress": stressed, "correlation_stress_path": str(stress_path),
                "bootstrap": block_bootstrap(returns), "neighbors": neighbors,
            })
            atomic_write_json(args.output/"selections.json", selections)
            atomic_write_json(args.output/"validation.json", validation_evidence)
        # Equivalent elapsed durations are diagnostics and never select the test winner.
        if specification["universe"] != "C":
            matched = elapsed_time_configs(config)[specification["period"]]
            matched_signals = build_signals(args.history, args.output/"signal_cache", selected, matched)
            result, path = experiment(subset, matched_signals, matched, ["2026-01-01", "2026-12-10"], args.output,
                {"phase": "elapsed_duration_diagnostic", **specification}, args.allow_current_tiers)
            summaries.append({**result, "specification": specification, "phase": "elapsed_duration_diagnostic", "path": str(path)})
        atomic_write_json(args.output/"summaries.json", summaries)
    atomic_write_json(args.output/"summaries.json", summaries)
    # Pareto frontiers stay within the same phase and sample.
    groups = {}
    for phase, fold in sorted({(row["phase"], row.get("fold", "full")) for row in summaries}):
        groups[phase+"_"+fold] = frontier([row for row in summaries if row["phase"] == phase
                                         and row.get("fold", "full") == fold])
    atomic_write_json(args.output/"pareto.json", groups)
    from .robust_report import write_report
    write_report(args.output)
    atomic_write_json(args.output/"status.json", {
        "status": "COMPLETE_RESEARCH_ONLY", "production_selection": None,
        "historical_tiers_verified": not args.allow_current_tiers, "code": code_identity(),
        "unresolved": ["Bybit intraminute liquidation partial-reduction parity", "historical instrument rule changes"],
    })
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--parameters", type=Path)
    parser.add_argument("--baselines-only", action="store_true")
    parser.add_argument("--allow-current-tiers", action="store_true",
                        help="explicitly label results provisional with current maintenance tiers")
    return run_study(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
