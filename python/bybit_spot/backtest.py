"""Import public Bybit candles and backtest PO3 without a trading session."""

from __future__ import annotations

import argparse
import itertools
import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .historical import PRODUCTS, epoch_ms, prepare_history
from .io import atomic_write_json
from .po3_research import PriceConfig, find_opportunities, load_market, replay
from .stage_volume import Baseline, Mode, Rule, STAGE_NAMES, VolumeConfig

STAGES = ("Accumulation", "Sweep", "Reaction", "Displacement", "Retracement", "Entry")
MODES = {stage: f"InpPO3{stage}VolumeMode" for stage in STAGES}
PERIODS = {"M1": 60, "M3": 180, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
SIDES = {"long": ("long",), "short": ("short",), "both": ("long", "short")}


def _modes(mode: int, *stages: str) -> dict[str, int]:
    return {MODES[stage]: mode for stage in stages}


VOLUME_VARIANTS: dict[str, dict[str, float | int]] = {
    "original": {},
    "sweep_only": _modes(3, "Sweep"),
    "reaction_only": _modes(3, "Reaction"),
    "displacement_only": _modes(3, "Displacement"),
    "combined_hard": _modes(3, "Sweep", "Reaction", "Displacement"),
    "combined_soft": _modes(2, "Sweep", "Reaction", "Displacement"),
    "adaptive_percentile": {
        **_modes(3, "Sweep", "Reaction", "Displacement"),
        "InpPO3SweepMinRVOL": -1, "InpPO3ReactionMinRVOL": -1, "InpPO3DisplacementMinRVOL": -1,
        "InpPO3SweepMinPercentile": 60, "InpPO3ReactionMinPercentile": 65, "InpPO3DisplacementMinPercentile": 75,
    },
    "strong_displacement_after_quiet_sweep": {
        **_modes(1, "Sweep"), **_modes(3, "Displacement"), "InpPO3DisplacementMinRVOL": 1.8,
    },
}

OPTIMIZABLE = set(MODES.values()) | {
    "InpPO3VolumeLookback", "InpPO3VolumeMinSamples", "InpPO3VolumeBaseline", "InpPO3VolumeTrimFraction",
    "InpPO3VolumeReward", "InpPO3VolumePenalty",
} | {
    f"InpPO3{stage}{'Max' if stage in ('Accumulation', 'Retracement') else 'Min'}{measure}"
    for stage in STAGES for measure in ("Percentile", "RVOL")
}


def variants(names: list[str], grid: dict[str, list[Any]], defaults: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    selected = {name: {} if name == "custom" else dict(VOLUME_VARIANTS[name]) for name in names}
    if not grid:
        return selected
    for key, values in grid.items():
        if key not in OPTIMIZABLE or not isinstance(values, list) or not values:
            raise ValueError(f"{key} must name an independently optimizable input and have a nonempty grid")
        for value in values:
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{key} grid must contain finite numeric values")
    for index, values in enumerate(itertools.product(*grid.values()), start=1):
        overlay = dict(zip(grid, values))
        merged = {**(defaults or {}), **overlay}
        if merged.get("InpPO3VolumeLookback", 48) < merged.get("InpPO3VolumeMinSamples", 30):
            continue
        selected[f"grid_{index:05}"] = {**VOLUME_VARIANTS["combined_hard"], **overlay}
    if not any(key.startswith("grid_") for key in selected):
        raise ValueError("the grid has no valid combinations of lookback and minimum observations")
    return selected


def windows(start: date, end: date, train_days: int, test_days: int) -> list[tuple[str, date, date]]:
    splits = [("all", start, end)]
    if train_days < 0 or test_days < 0 or bool(train_days) != bool(test_days):
        raise ValueError("walk-forward train and test lengths must both be positive")
    if not train_days:
        return splits
    anchor = start
    fold = 1
    while anchor + timedelta(days=train_days + test_days) <= end:
        boundary = anchor + timedelta(days=train_days)
        stop = boundary + timedelta(days=test_days)
        splits.extend(((f"train_{fold}", anchor, boundary), (f"oos_{fold}", boundary, stop)))
        fold += 1
        anchor += timedelta(days=test_days)
    if fold == 1:
        raise ValueError("the requested period does not contain a full train and out-of-sample fold")
    return splits


def _load_json(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _threshold(inputs: dict[str, Any], key: str, default: float) -> float | None:
    value = inputs.get(key, default)
    if type(value) not in (int, float) or not math.isfinite(value) or value < -1:
        raise ValueError(f"{key} must be a finite cutoff or -1")
    return None if value < 0 else value


def _volume_config(inputs: dict[str, Any]) -> tuple[VolumeConfig, dict[str, Rule]]:
    tuning = VolumeConfig(
        lookback=inputs.get("InpPO3VolumeLookback", 48),
        minimum=inputs.get("InpPO3VolumeMinSamples", 30),
        baseline=Baseline(inputs.get("InpPO3VolumeBaseline", 0)),
        trim=inputs.get("InpPO3VolumeTrimFraction", 0.1),
        reward=inputs.get("InpPO3VolumeReward", 2),
        penalty=inputs.get("InpPO3VolumePenalty", 2),
    )
    rules = {}
    for stage, name, default in zip(STAGES, STAGE_NAMES, (1.0, 1.2, 1.3, 1.5, 1.0, 1.2)):
        suffix = "Max" if stage in ("Accumulation", "Retracement") else "Min"
        direction = f"InpPO3{stage}{suffix}"
        rules[name] = Rule(Mode(inputs.get(MODES[stage], 0)), _threshold(inputs, direction + "RVOL", default),
                           _threshold(inputs, direction + "Percentile", -1))
    return tuning, rules


def run_experiments(args: argparse.Namespace) -> dict[str, Any]:
    history = args.history.resolve()
    manifest = _load_json(history / "history.json")
    if manifest.get("format") != "po3_bybit_history_v1":
        raise ValueError("unsupported Bybit history manifest")
    product = manifest["product"]
    if product not in ("spot", "linear") or (product == "linear" and manifest["quote"] != "USDT"):
        raise ValueError("PO3 replay supports Spot and linear USDT perpetual history")
    side = getattr(args, "side", None) or ("both" if product == "linear" else "long")
    if side not in SIDES:
        raise ValueError("side must be long, short, or both")
    if product == "spot" and side != "long":
        raise ValueError("short replay requires linear USDT perpetual history")
    sides = SIDES[side]
    if not all(math.isfinite(x) and x >= 0 for x in (args.fee_bps, args.slippage_bps)) or not math.isfinite(args.deposit) or args.deposit <= 0:
        raise ValueError("deposit must be positive and execution costs nonnegative and finite")
    start, end = date.fromisoformat(manifest["start"]), date.fromisoformat(manifest["end_exclusive"])
    days = (end - start).days
    default_train, default_test = (max(1, days // 2), max(1, days // 4)) if days >= 2 else (0, 0)
    train = default_train if args.train_days is None else args.train_days
    test = default_test if args.test_days is None else args.test_days
    segments = windows(start, end, train, test)
    supplied = _load_json(args.parameters)
    volume_base = {key: value for key, value in supplied.items() if key in OPTIMIZABLE}
    configurations = variants(args.variants, _load_json(args.grid), volume_base)
    price = PriceConfig(**{key: value for key, value in supplied.items() if key not in OPTIMIZABLE})
    calibrated = {}
    for variant, overlay in configurations.items():
        shared = volume_base if variant == "custom" else {key: value for key, value in volume_base.items() if key not in MODES.values()}
        setup = {**shared, **overlay}
        calibrated[variant] = _volume_config(setup)
    eligible = {
        ticker: row for ticker, row in manifest["symbols"].items()
        if row["status"] == "ready" or (args.allow_partial and row["status"] == "partial")
    }
    excluded_contracts = []
    if product == "linear":
        for ticker, row in list(eligible.items()):
            if row.get("contract_type") != "LinearPerpetual" or row.get("settle_coin") != "USDT":
                excluded_contracts.append(ticker)
                del eligible[ticker]
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    record: dict[str, Any] = {
        "format": "po3_bybit_replay_v1", "history": manifest, "source_history": str(history),
        "account_currency": manifest["quote"], "deposit_per_symbol": args.deposit,
        "fee_bps_per_side": args.fee_bps, "slippage_bps_per_side": args.slippage_bps,
        "period": args.period, "side": side,
        "model": (
            "Python PO3/FVG price-sequence replay on Bybit Spot candles; deterministic long-only fills and no AI"
            if product == "spot" else
            "Python PO3/FVG price-sequence replay on Bybit USDT perpetual candles with deterministic fills and no AI. "
            "One position per symbol, entry notional capped at 1x available capital, with no funding or liquidation model."
        ),
        "base_inputs": supplied, "configurations": configurations, "runs": [],
        "symbols": list(eligible),
        "excluded_partial_symbols": [ticker for ticker, row in manifest["symbols"].items()
                                     if row["status"] == "partial" and not args.allow_partial],
        "excluded_unsupported_contracts": excluded_contracts,
    }
    manifest_path = output / "runs.json"
    if not eligible:
        record["replay_error"] = (
            "No eligible linear USDT perpetual instrument. Re-import any history missing verified contract metadata."
            if excluded_contracts else "No instrument met the history coverage requirement."
        )
        atomic_write_json(manifest_path, record)
        return record
    atomic_write_json(manifest_path, record)
    for symbol, row in eligible.items():
        alias = row["native_symbol"]
        if alias != "P3_" + symbol or not symbol.isascii() or not symbol.isalnum():
            raise ValueError(f"invalid manifest instrument identity {symbol!r}")
        market = load_market(history / f"{alias}.history.csv", row["history_sha256"], PERIODS[args.period])
        candidates = find_opportunities(market, symbol, price, sides=sides)
        for (variant, (volume, rules)), (segment, left, right) in itertools.product(calibrated.items(), segments):
            name = f"replay_{len(record['runs']) + 1:05}"
            result = {
                "id": name, "variant": variant, "segment": segment, "symbol": symbol,
                "start": left.isoformat(), "end_exclusive": right.isoformat(),
                "status": "incomplete",
            }
            record["runs"].append(result)
            atomic_write_json(manifest_path, record)
            replay(market, symbol, candidates, epoch_ms(left) // 1000, epoch_ms(right) // 1000,
                   price, volume, rules, args.deposit, args.fee_bps, args.slippage_bps, float(row["tick_size"]),
                   float(row["quantity_step"]), float(row["minimum_quantity"]),
                   float(row.get("min_order_value") or 0), float(row.get("max_quantity") or float("inf")),
                   output, name, product=product)
            result["status"] = "completed"
            atomic_write_json(manifest_path, record)
        print(f"{symbol} | {len(candidates)} causal PO3 price opportunities before time and volume filters", flush=True)
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare", help="download public M1 candles and source volume")
    prepare.add_argument("--symbols", nargs="+", default=[])
    prepare.add_argument("--theme")
    prepare.add_argument("--catalog", type=Path)
    prepare.add_argument("--category-source", choices=("catalog", "coingecko"), default="catalog")
    prepare.add_argument("--market", choices=PRODUCTS, default="spot")
    prepare.add_argument("--quote", default="USDT")
    prepare.add_argument("--start", type=date.fromisoformat, required=True)
    prepare.add_argument("--end", type=date.fromisoformat, required=True, help="exclusive UTC date")
    prepare.add_argument("--warmup-days", type=int, default=14)
    prepare.add_argument("--output", type=Path, required=True)
    run = sub.add_parser("run", help="run an offline Spot or linear USDT perpetual backtest and generate a PDF")
    run.add_argument("--history", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--period", choices=PERIODS, default="M15")
    run.add_argument("--side", choices=SIDES, help="trade direction (default: long for Spot, both for USDT perpetuals)")
    run.add_argument("--parameters", type=Path, help="JSON object of PO3 price and stage-volume inputs")
    run.add_argument("--grid", type=Path, help="JSON object mapping volume inputs to lists of values")
    run.add_argument("--variants", nargs="+", choices=(*VOLUME_VARIANTS, "custom"), default=list(VOLUME_VARIANTS))
    run.add_argument("--train-days", type=int)
    run.add_argument("--test-days", type=int)
    run.add_argument("--deposit", type=float, default=10_000)
    run.add_argument("--fee-bps", type=float, default=10)
    run.add_argument("--slippage-bps", type=float, default=5)
    run.add_argument("--allow-partial", action="store_true", help="include incomplete snapshots, labeled partial")
    report = sub.add_parser("report", help="regenerate the PDF from persisted replay outcomes")
    report.add_argument("--runs", type=Path, required=True)
    report.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.command == "prepare":
        manifest = prepare_history(args.output, args.market, args.quote.upper(), args.symbols, args.theme,
                                   args.catalog, args.start, args.end, args.warmup_days,
                                   category_source=args.category_source)
        print(json.dumps({key: value["status"] for key, value in manifest["symbols"].items()}, indent=2))
        return 0 if any(row["status"] != "unavailable" for row in manifest["symbols"].values()) else 1
    from .backtesting.report import generate_report

    if args.command == "report":
        path = generate_report(args.runs, args.output or args.runs.parent / "performance.pdf")
        print(path)
        return 0
    result = run_experiments(args)
    path = generate_report(args.output / "runs.json", args.output / "performance.pdf")
    print(path)
    return 1 if result.get("replay_error") or any(run["status"] != "completed" for run in result["runs"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
