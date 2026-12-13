"""Ordered M15 exit-parameter comparisons against one immutable reference."""

from __future__ import annotations

import csv
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

from ..io import atomic_write_json
from . import robust_research as research
from .robust_config import ResearchConfig, code_identity
from .robust_signals import select_universe
from .robust_validation import SPLITS, frontier

EXIT_FAMILIES = {
    "target_rr": [1.25, 1.5, 1.75, 2.0, 2.5, 3.0],
    "stop_buffer_bps": [5, 10, 15, 20],
    "minimum_stop_fraction": [.0025, .005, .0075, .01],
    "break_even_r": [None, 1.0, 1.25],
    "trailing_stop": ["OFF", "ATR"],
}


def sweep_plan(reference=None):
    reference = reference or ResearchConfig()
    return {
        "timeframe": "M15", "universe": "A", "direction": "BOTH",
        "reference": asdict(reference), "ordered_families": EXIT_FAMILIES,
        "one_variable_at_a_time": True, "carry_forward_winners": False,
        "minimum_stop_semantics": "reject opportunity if executed-entry-to-buffered-stop fraction is too small",
        "break_even_semantics": "trigger in initial price R; paid funding, commissions and expected stop slippage included in neutral stop",
        "stop_update_timing": "observe completed minute; changes effective from following minute; old stop before target",
        "trailing_semantics": "2 x Wilder ATR(14) from complete M15 candles behind extreme since entry, never widen",
        "full_period": ["2026-01-01", "2026-12-10"], "splits": SPLITS,
        "previously_examined_2026": True, "production_selection": None,
        "future_holdout_optimized": False,
    }


def ordered_settings(reference):
    for family, values in EXIT_FAMILIES.items():
        for value in values:
            yield family, value, replace(reference, **{family: value})


def write_sweep_report(output: Path, rows):
    fields = ["family", "value", "phase", "fold", "net_return", "max_equity_drawdown", "profit_factor",
              "trades", "expectancy", "sharpe", "sortino", "calmar", "funding_cost", "commissions",
              "slippage_cost", "maximum_open_risk_fraction", "maximum_leverage", "liquidations", "path"]
    with (output/"comparisons.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    labels = {"target_rr": "العائد للمخاطرة", "stop_buffer_bps": "هامش الوقف بنقاط الأساس",
              "minimum_stop_fraction": "أقل مسافة للوقف", "break_even_r": "التعادل", "trailing_stop": "الوقف المتحرك"}
    lines = ["# مقارنات إدارة الخروج على فريم ١٥ دقيقة", "",
             "كل مقارنة بتغيّر متغير واحد عن المرجع الثابت، ومفيش نقل لأفضل قيمة من مرحلة للتانية.",
             "المحفظة موحدة وبتشمل العقود المحلية السبعة وتلاتين ذات التاريخ المكتمل، شراء وبيع.",
             "النتائج بحثية على بيانات ٢٠٢٦ اللي سبق فحصها. جداول الهامش الحالية افتراض مؤقت، ومحاكاة التصفية محافظة.",
             "الحد الأدنى لمسافة الوقف فلتر رفض. التعادل بيحسب التكاليف المدفوعة والتنفيذ المتوقع للوقف.",
             "الوقف المتحرك بيستخدم ضعف متوسط المدى الحقيقي لآخر ١٤ شمعة مكتملة؛ تعديل الوقف يسري من الدقيقة التالية.", "",
             "| المتغير | القيمة | صافي العائد | أقصى تراجع | معامل الربح | الصفقات |",
             "|---|---:|---:|---:|---:|---:|"]
    for row in rows:
        if row["phase"] != "full_period":
            continue
        value = row["value"]
        if row["family"] == "minimum_stop_fraction":
            value = f"{100*value:g}%"
        elif row["family"] == "trailing_stop":
            value = "مقفول" if value == "OFF" else "متوسط المدى الحقيقي"
        elif value is None:
            value = "مقفول"
        pf = "غير متاح" if row["profit_factor"] is None else f"{row['profit_factor']:.3f}"
        lines.append(f"| {labels[row['family']]} | {value} | {100*row['net_return']:.2f}% | "
                     f"{100*row['max_equity_drawdown']:.2f}% | {pf} | {row['trades']} |")
    lines += ["", "فترات التدريب والتحقق والاختبار محفوظة منفصلة، مع إعادة بدء حساب مستقل لكل نافذة. "
              "القيم اتحددت قبل المقارنة ومفيش اختيار إنتاجي بناءً على الربح الأعلى."]
    (output/"REPORT.md").write_text("\n".join(lines)+"\n", encoding="utf-8")


def run_exit_sweeps(args):
    research._STUDY_CODE = code_identity()
    reference = ResearchConfig(**(json.loads(args.parameters.read_text()) if args.parameters else {}))
    if any((reference.target_rr != 1.5, reference.stop_buffer_bps != 5,
            reference.minimum_stop_fraction != 0, reference.break_even_r is not None,
            reference.trailing_stop != "OFF")):
        raise ValueError("Exit sweeps require the declared fixed reference: RR1.5 buffer5 minimum0 BEoff trailingoff")
    args.output.mkdir(parents=True, exist_ok=True)
    atomic_write_json(args.output/"research_plan.json", sweep_plan(reference))
    universe = json.loads((args.history/"resume_status.json").read_text())
    selected = select_universe(universe, "A", "M15", "BOTH")
    assets, audit = research.load_assets(args.history, args.sources, selected, args.allow_current_tiers)
    atomic_write_json(args.output/"data_readiness.json", audit)
    if not selected or len(assets) != len(selected):
        atomic_write_json(args.output/"status.json", {"status": "BLOCKED_DATA", "ready": len(assets),
                          "required": len(selected), "optimization_started": False})
        return 2
    rows = []
    completed_families = []
    for family, values in EXIT_FAMILIES.items():
        for value in values:
            setting = replace(reference, **{family: value})
            changes = [key for key, original in asdict(reference).items() if asdict(setting)[key] != original]
            if any(key != family for key in changes):
                raise RuntimeError("one-variable comparison contract violated")
            atomic_write_json(args.output/"status.json", {
                "status": "PREPARING_SIGNALS", "family": family, "value": value,
                "completed_experiments": len(rows), "completed_families": completed_families,
                "timeframe": "M15", "ready_contracts": len(assets),
                "updated_utc": datetime.now(UTC).isoformat(),
            })
            signals = research.build_signals(args.history, args.output/"signal_cache", selected, setting)
            spans = [("full_period", "full", ["2026-01-01", "2026-12-10"])]
            spans += [(phase, split["name"], split[key]) for split in SPLITS
                      for phase, key in (("training", "train"), ("validation", "validation"), ("test", "test"))]
            for phase, fold, span in spans:
                atomic_write_json(args.output/"status.json", {
                    "status": "RUNNING_EXIT_SWEEP", "family": family, "value": value,
                    "phase": phase, "fold": fold, "completed_experiments": len(rows),
                    "completed_families": completed_families, "timeframe": "M15",
                    "updated_utc": datetime.now(UTC).isoformat(),
                })
                result, path = research.experiment(assets, signals, setting, span, args.output,
                    {"study": "M15_ordered_exit_sweeps", "family": family, "value": value,
                     "phase": phase, "fold": fold}, args.allow_current_tiers)
                rows.append({**result, "family": family, "value": value, "phase": phase, "fold": fold,
                             "parameters": asdict(setting), "changed_from_reference": changes, "path": str(path)})
                atomic_write_json(args.output/"summaries.json", rows)
                write_sweep_report(args.output, rows)
                print("Exit comparison complete", family, value, phase, fold, result["net_return"], flush=True)
        completed_families.append(family)
        atomic_write_json(args.output/"completed_families.json", completed_families)
    groups = {(row["phase"], row["fold"]) for row in rows}
    atomic_write_json(args.output/"pareto.json", {
        phase+"_"+fold: frontier([r for r in rows if r["phase"] == phase and r["fold"] == fold])
        for phase, fold in sorted(groups)})
    atomic_write_json(args.output/"status.json", {"status": "COMPLETE_EXIT_SWEEPS_PROVISIONAL",
                      "completed_experiments": len(rows), "completed_families": completed_families,
                      "production_selection": None, "historical_margin_verified": not args.allow_current_tiers})
    return 0
