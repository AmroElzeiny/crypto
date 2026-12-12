"""Run the two-arm M15 asymmetric reward-to-risk portfolio study."""

from __future__ import annotations

import argparse
import csv
import json
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import numpy as np
import sklearn

from ..io import atomic_write_json
from . import robust_research as research
from .robust_asymmetric_ai import dynamic_universe, infer_decisions, monthly_boundaries, outcomes
from .robust_config import (ResearchConfig, code_identity, file_hash, fingerprint, read_compressed_json,
                            save_code_snapshot, write_compressed_json)
from .robust_portfolio import Asset, replay_portfolio
from .robust_signals import prepare_signals, select_universe
from .robust_validation import SPLITS

DEFAULT_PARENT = Path("research/robust_po3")
FULL = ("2026-01-01", "2026-12-10")
MODES = ("OFF", "WALK_FORWARD_LOGISTIC")
PRIMARY = ResearchConfig(long_target_rr=3, short_target_rr=2, minimum_stop_fraction=.02)
VARIANTS = {
    "T01": PRIMARY,
    **{f"T{i:02}": replace(PRIMARY, minimum_stop_fraction=x)
       for i, x in enumerate((.015, .0175, .0225, .025), 2)},
    "T06": replace(PRIMARY, stop_buffer_bps=10),
    "T07": replace(PRIMARY, sweep_rvol=2.5),
    "T08": replace(PRIMARY, short_target_rr=1.5),
    "T09": replace(PRIMARY, short_target_rr=1.75),
    **{f"T{i:02}": replace(PRIMARY, long_target_rr=x) for i, x in enumerate((2.75, 3.25, 3.5, 4), 10)},
    "T14": replace(PRIMARY, short_target_rr=3, minimum_stop_fraction=0),
    "T15": replace(PRIMARY, minimum_stop_fraction=0),
}
STATIC = {
    "C": "ZKUSDT PENGUUSDT BOMEUSDT DOGEUSDT GOATUSDT CRVUSDT 1000PEPEUSDT MEWUSDT AVAXUSDT SHIB1000USDT OPUSDT SOLUSDT SUIUSDT GALAUSDT UNIUSDT CHILLGUYUSDT",
    "D": "GALAUSDT AVAXUSDT ZKUSDT ETHUSDT OPUSDT CRVUSDT MEWUSDT 1000BONKUSDT PENGUUSDT SUIUSDT ARBUSDT 1000TOSHIUSDT 1000FLOKIUSDT 1000000BABYDOGEUSDT DOGEUSDT MANAUSDT WIFUSDT GOATUSDT CHILLGUYUSDT",
    "E": "AVAXUSDT ZKUSDT ETHUSDT OPUSDT MEWUSDT PENGUUSDT SUIUSDT 1000TOSHIUSDT 1000FLOKIUSDT WIFUSDT GOATUSDT CHILLGUYUSDT",
}
NEIGHBOR_LINES = (("T02", "T03", "T01", "T04", "T05"), ("T08", "T09", "T01"),
                  ("T10", "T01", "T11", "T12", "T13"), ("T01", "T06"), ("T01", "T07"))
COSTS = {"baseline": (5.5, 3), "moderate": (6.875, 3.75), "high": (8.25, 4.5), "extreme": (11, 6)}
RISKS = (.001, .0015, .002, .0025, .003, .004, .005)

_ASSETS, _HISTORY, _OUTPUT, _SELECTED, _CODE = {}, None, None, [], None
_LAST_SIGNALS = (None, None)
_LAST_LABELS = (None, None)


def epoch(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp())


def universe_map(available):
    names = set(available)
    sets = {"A": names, "B": names-{"BTCUSDT", "MEMEUSDT", "AAVEUSDT", "ADAUSDT"},
            **{name: set(value.split()) for name, value in STATIC.items()}, "F": names}
    for (name, members), count in zip(sets.items(), (37, 33, 16, 19, 12, 37)):
        if not members <= names or len(members) != count:
            raise ValueError(f"universe {name}: invalid contract mapping or size")
    return {key: sorted(value) for key, value in sets.items()}


def bootstrap(daily_equity, capital, seed=20261212, repetitions=10000, block_days=7):
    levels = np.asarray([capital, *daily_equity], dtype=float)
    if len(levels) <= 2*block_days or np.any(levels <= 0):
        return {"available": False, "reason": "insufficient daily data or nonpositive equity"}
    returns = levels[1:]/levels[:-1]-1
    rng = np.random.default_rng(seed)
    drawdowns, neg, streaks, recoveries = [], [], [], []
    for offset in range(0, repetitions, 500):
        n = min(500, repetitions-offset)
        starts = rng.integers(0, len(returns)-block_days+1, size=(n, (365+block_days-1)//block_days))
        idx = (starts[:, :, None]+np.arange(block_days)).reshape(n, -1)[:, :365]
        paths = returns[idx]
        equity = np.column_stack((np.ones(n), (1+paths).cumprod(axis=1)))
        peaks = np.maximum.accumulate(equity, axis=1)
        drawdowns.extend((1-equity/peaks).max(axis=1))
        neg.extend(equity[:, -1] < 1)
        days = np.arange(366)
        last_peak = np.maximum.accumulate(np.where(equity >= peaks, days, 0), axis=1)
        recovery_end = np.where(equity[:, 1:] >= peaks[:, 1:], days[1:]-last_peak[:, :-1], 0)
        recoveries.extend(np.maximum(recovery_end.max(axis=1), 365-last_peak[:, -1]))
        last_nonloss = np.maximum.accumulate(np.where(np.column_stack((np.ones(n, dtype=bool), paths >= 0)),
                                                     days, 0), axis=1)
        streaks.extend((days-last_nonloss).max(axis=1))
    dd = np.asarray(drawdowns)
    def percentiles(values):
        return dict(zip(("median", "p95", "p99"), np.quantile(values, [.5, .95, .99]).tolist()))
    return {"available": True, "method": "overlapping moving blocks of shared-portfolio daily returns",
            "repetitions": repetitions, "seed": seed, "block_days": block_days, "horizon_days": 365,
            "input_days": len(returns), "maximum_drawdown": percentiles(dd),
            "drawdown_exceedance": {str(limit): float(np.mean(dd > limit)) for limit in (.05, .07, .10, .15)},
            "negative_annual_return_probability": float(np.mean(neg)),
            "maximum_recovery_days_censored": percentiles(recoveries),
            "longest_losing_daily_streak": percentiles(streaks)}


def prepare_worker(history, output, asset_rows, selected, code):
    global _ASSETS, _HISTORY, _OUTPUT, _SELECTED, _CODE
    _HISTORY, _OUTPUT, _SELECTED, _CODE = history, output, selected, code
    _ASSETS = {symbol: Asset(**values, trade=np.load(trade, mmap_mode="r"),
                             mark=np.load(mark, mmap_mode="r")[offset:offset+count])
               for symbol, values, trade, mark, offset, count in asset_rows}


def signals_for(config):
    global _LAST_SIGNALS
    key = fingerprint(config.strategy_inputs())
    if _LAST_SIGNALS[0] != key:
        rows = []
        for _, row, period, _ in _SELECTED:
            symbol = row["contract"]
            prepared = prepare_signals(_HISTORY/"history"/symbol, symbol, period, config, _OUTPUT/"signal_cache")
            rows.extend(prepared["signals"])
        rows.sort(key=lambda row: (row["time"], row["symbol"], row["id"]))
        _LAST_SIGNALS = key, rows
    return _LAST_SIGNALS[1]


def run_one(job):
    global _LAST_LABELS
    base = VARIANTS[job["test"]]
    fee, slip = COSTS[job["cost"]]
    config = replace(base, ai_filter=job["mode"], fee_bps=fee, slippage_bps=slip, risk_fraction=job["risk"])
    start, end = map(epoch, job["span"])
    assets = {symbol: _ASSETS[symbol] for symbol in job["symbols"]}
    signals = signals_for(base)
    window = [s for s in signals if s["symbol"] in assets and start <= s["time"] < end]
    cutoffs = [start] if job["phase"] in ("validation", "test") else monthly_boundaries(start, end)
    decisions, models, schedule, dynamic = None, [], None, {}
    if config.ai_filter != "OFF" or job["universe"] == "F":
        if _LAST_LABELS[0] != job["test"]:
            _LAST_LABELS = job["test"], outcomes(_ASSETS, signals, base)
        labels = _LAST_LABELS[1]
        if config.ai_filter != "OFF":
            decisions, models = infer_decisions(labels, window, cutoffs, end)
        if job["universe"] == "F":
            dynamic = {str(cutoff): dynamic_universe(labels, cutoff, assets) for cutoff in cutoffs}
            schedule = {cutoff: [s for s, r in candidates.items() if r["selected"]]
                        for cutoff, candidates in dynamic.items()}
    split = {**job, "previously_examined_2026": True, "ai_models": models,
             "model_library": sklearn.__version__, "dynamic_selection_hash": fingerprint(dynamic)}
    key = fingerprint({"split": split, "config": asdict(config), "code": _CODE,
                       "datasets": {s: a.provenance for s, a in assets.items()}, "signals": fingerprint(window),
                       "decisions": fingerprint(decisions), "universe_schedule": fingerprint(schedule)})
    folder = _OUTPUT/"experiments"/key
    if folder.exists() and not (folder/"summary.json").exists():
        folder.rename(folder.with_name(f"{key}.incomplete-{uuid4().hex}"))
    result = replay_portfolio(assets, window, config, start, end, folder, split, True,
                              ai_decisions=decisions, universe_schedule=schedule)
    equity = json.loads((folder/"daily_equity.json").read_text())
    bootstrap_identity = fingerprint({"method": "365d-fixed-7d-10000", "code": _CODE,
                                      "daily_equity": result["artifact_hashes"]["daily_equity.json"]})
    mc_path = folder/"bootstrap.json"
    if mc_path.exists():
        mc = json.loads(mc_path.read_text())
        if mc.get("fingerprint") != bootstrap_identity:
            raise ValueError(f"stale bootstrap at {folder}")
    else:
        mc = {"fingerprint": bootstrap_identity, **bootstrap(list(equity.values()), config.capital)}
        atomic_write_json(mc_path, mc)
    if dynamic:
        atomic_write_json(folder/"dynamic_selection.json", dynamic)
    monthly = json.loads((folder/"monthly.json").read_text())
    return {
        **job, **research.enrich(result, folder), "parameters": asdict(config), "path": str(folder),
        "positive_months": sum(r["pnl"] > 0 for r in monthly), "months": len(monthly),
        "ai_model_count": sum(row["status"] == "fitted" for row in models),
        "ai_warmup_opportunities": sum(row["status"] == "warmup_pass_through" for row in (decisions or {}).values()),
        "maximum_drawdown_bootstrap": mc.get("maximum_drawdown"),
        "bootstrap_negative_annual_probability": mc.get("negative_annual_return_probability"),
        "bootstrap_path": str(mc_path), "bootstrap_sha256": file_hash(mc_path),
    }


def rank_metrics(row, min_trades):
    pf = row["profit_factor"] or 0
    calmar = row["calmar"] if row["calmar"] is not None else -1e6
    return (row["research_constraints_pass"] and row["trades"] >= min_trades,
            row["net_return"] > 0, pf > 1.5 and row["max_equity_drawdown"] < .07,
            row["positive_month_fraction"], calmar, pf, -row["max_equity_drawdown"])


def ranked_neighborhood(rows, min_trades):
    by_test = {row["test"]: row for row in rows}
    links = {test: set() for test in by_test}
    for line in NEIGHBOR_LINES:
        for a, b in zip(line, line[1:]):
            links[a].add(b)
            links[b].add(a)
    def rank(row):
        peers = [by_test[peer] for peer in sorted(links[row["test"]])]
        supported = [p for p in peers if p["research_constraints_pass"] and p["trades"] >= min_trades
                     and p["net_return"] > 0 and p["max_equity_drawdown"] < .07 and (p["profit_factor"] or 0) > 1]
        stable = bool(supported) if peers else False
        metric = rank_metrics(row, min_trades)
        return (*metric[:3], stable, len(supported)/len(peers) if peers else 0, *metric[3:])
    return sorted(rows, key=rank, reverse=True)


def job(test, mode, universe, universes, stage, span=FULL, phase="full", fold=None,
        cost="baseline", risk=.0025):
    return {"test": test, "mode": mode, "universe": universe, "symbols": universes[universe],
            "stage": stage, "span": list(span), "phase": phase, "fold": fold, "cost": cost, "risk": risk}


def save_table(output, rows):
    columns = ("mode", "stage", "phase", "fold", "test", "universe", "cost", "risk", "net_return",
               "gross_return", "max_equity_drawdown", "max_realized_drawdown", "profit_factor", "sharpe",
               "sortino", "calmar", "win_rate", "average_realized_rr", "expectancy", "expectancy_r", "trades",
               "average_trades_per_week", "positive_months", "months", "commissions", "slippage_cost",
               "funding_cost", "maximum_open_risk_fraction", "maximum_leverage", "max_drawdown_recovery_days",
               "longest_losing_trade_streak", "liquidations", "exchange_risk_limit_violation_minutes",
               "ai_model_count", "ai_warmup_opportunities", "bootstrap_negative_annual_probability", "path")
    with (output/"comparisons.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    atomic_write_json(output/"summaries.json", rows)


def pareto(rows):
    okay = [r for r in rows if r["research_constraints_pass"]]
    return [r for r in okay if not any(
        p["net_return"] >= r["net_return"] and p["max_equity_drawdown"] <= r["max_equity_drawdown"]
        and (p["net_return"] > r["net_return"] or p["max_equity_drawdown"] < r["max_equity_drawdown"])
        for p in okay)]


def relevant_rows(rows):
    return [
        {key: row[key] for key in ("test", "universe", "phase", "fold", "cost", "risk", "net_return",
                                   "max_equity_drawdown", "profit_factor", "trades", "path")}
        for row in rows
    ]


def report(output, rows, choices, universes):
    result = {}
    lines = ["# اختبار محفظة العقود الدائمة على فريم ١٥ دقيقة", "",
             "الفترة من ١ يناير لحد ٩ ديسمبر ٢٠٢٦ شاملة. رأس المال ١٠٠ ألف تيثر لكل تشغيل. "
             "التراجع محسوب من قيمة المحفظة بالسعر المرجعي في نهاية كل دقيقة.", "",
             "بيانات ٢٠٢٦ ومجموعات العملات الثابتة سبق الاطلاع عليها. جداول هامش الصيانة وأحجام العقود "
             "الحالية مستخدمة كافتراض مؤقت، ومحاكاة التصفية بتقفل المحفظة بالكامل في اختبار ضغط السعر المرجعي. "
             "محاكاة الانزلاق ثابتة لكل سيناريو، وسجل الأوامر التاريخي غير متاح.", "",
             "فلتر التعلّم الآلي نموذج انحدار لوجستي محلي. بيتدرّب على نتائج فرص مستقلة بعد التكاليف والتمويل "
             "وبس لما النتيجة تبقى معروفة قبل موعد التدريب. في فترة الإحماء الإشارات بتمر بالقواعد الأساسية. "
             "النموذج بيتجمّد خلال كل نافذة تحقق واختبار. المقارنة على السنة كلها فيها تحديث شهري.", "",
             "الاختيار الديناميكي بيراجع آخر ١٢٠ يوم، وبيشترط ٦ فرص مكتملة على الأقل وصافي موجب "
             "وشهرين على الأقل كل شهر فيهم فرصتين ومحصلة موجبة. مفيش دخول لما القائمة تبقى فاضية. "
             "الصفقات المفتوحة بتستمر وتتطبق عليها نفس الحدود، وحساب الارتباط الديناميكي بياخد العقود الـ٣٧ في الاعتبار.", ""]
    for mode in MODES:
        same = [r for r in rows if r["mode"] == mode]
        primary = next(r for r in same if r["stage"] == "parameter" and r["test"] == "T01")
        stressed = next(r for r in same if r["stage"] == "cost" and r["test"] == "T01"
                        and r["universe"] == "A" and r["cost"] == "high")
        declared = [r for r in same if r["phase"] == "full" and r["cost"] == "baseline"]
        tradeable = [r for r in declared if r["research_constraints_pass"] and r["trades"] >= 30 and r["net_return"] > 0]
        chosen = choices[mode]["full_candidates"]
        tradeable_choices = [r for r in tradeable if r["stage"] in ("parameter", "universe")
                             and r["test"] in chosen]
        adjusted = max(tradeable_choices, key=lambda x: rank_metrics(x, 30), default=None)
        top = max(tradeable, key=lambda x: x["net_return"], default=None)
        conservative = min(tradeable, key=lambda x: (x["max_equity_drawdown"], -x["net_return"]), default=None)
        universe = max((r for r in tradeable_choices if r["stage"] == "universe"),
                       key=lambda x: rank_metrics(x, 30), default=adjusted)
        risk = max((r for r in tradeable if r["stage"] == "risk" or r is universe),
                   key=lambda x: rank_metrics(x, 30), default=None)
        frontier = pareto(declared)
        passing = [r for r in tradeable if r["net_return"] >= .15 and r["max_equity_drawdown"] < .07
                   and (r["profit_factor"] or 0) > 1.5]
        result[mode] = {"primary": relevant_rows([primary, stressed]), "pareto": relevant_rows(frontier),
                        "preferred_numeric_targets": relevant_rows(passing), "retrospective_universes": universes,
                        "walk_forward": relevant_rows([r for r in same if r["phase"] == "test"])}
        lines += ["## " + ("من غير ذكاء اصطناعي" if mode == "OFF" else "بفلتر التعلّم الآلي"), "",
                  f"الإعداد الأساسي حقق {primary['net_return']*100:.2f}% صافي عائد، "
                  f"وتراجع {primary['max_equity_drawdown']*100:.2f}% من قيمة المحفظة، "
                  f"وتراجع {primary['max_realized_drawdown']*100:.2f}% في الرصيد، "
                  f"ومعامل ربح {primary['profit_factor'] or 0:.2f} من {primary['trades']} صفقة. "
                  f"الأشهر الموجبة {primary['positive_months']} من {primary['months']}. "
                  f"مع زيادة التنفيذ ٥٠٪ العائد بقى {stressed['net_return']*100:.2f}%.",
                  ("العائد الأساسي بلغ مستوى فرضية ٢١٫٥٧٪ في المحاكاة."
                   if primary["net_return"] >= .2157 else "المحاكاة المستقلة ما أكدتش فرضية العائد ٢١٫٥٧٪."),
                  ""]
        for key, title, row in (
            ("risk_adjusted", "أفضل توازن بين العائد والمخاطرة بين المرشحين المستقرين", adjusted),
            ("high_return", "أعلى عائد صافي", top),
            ("conservative", "أقل تراجع بين الإعدادات الموجبة وكافية الصفقات", conservative),
            ("universe", "أفضل مجموعة عملات بأثر رجعي", universe),
            ("risk", "أفضل مخاطرة للصفقة حسب ترتيب العائد مقابل المخاطرة", risk),
        ):
            result[mode][key] = relevant_rows([row])[0] if row else None
            if row:
                letter = dict(A="أ", B="ب", C="ج", D="د", E="هـ", F="و")[row["universe"]]
                lines.append(f"- {title}، تجربة {int(row['test'][1:])}، مجموعة {letter}، مخاطرة {row['risk']*100:g}%، "
                             f"عائد {row['net_return']*100:.2f}% وتراجع {row['max_equity_drawdown']*100:.2f}%.")
        lines += ["", f"عدد النتائج اللي حققت عائد ١٥٪ أو أعلى وتراجع أقل من ٧٪ ومعامل ربح فوق ١٫٥ "
                  f"مع ٣٠ صفقة على الأقل ومن غير خرق حدود البورصة بلغ {len(passing)}.", "",
                  "| الاختبار الزمني | الاختيار | العائد | التراجع | الصفقات |",
                  "|---|---|---:|---:|---:|"]
        for row in same:
            if row["phase"] == "test":
                name = "الأساسي" if row["stage"] == "fixed" else "المختار قبل الاختبار"
                lines.append(f"| {row['fold'][-1]} | {name} | {100*row['net_return']:.2f}% | "
                             f"{100*row['max_equity_drawdown']:.2f}% | {row['trades']} |")
        lines += ["", "### استقرار القيم المتجاورة", ""]
        for label, field, line in (
            ("مسافة الوقف", "minimum_stop_fraction", NEIGHBOR_LINES[0]),
            ("هدف البيع", "short_target_rr", NEIGHBOR_LINES[1]),
            ("هدف الشراء", "long_target_rr", NEIGHBOR_LINES[2]),
            ("هامش الوقف", "stop_buffer_bps", NEIGHBOR_LINES[3]),
            ("الحجم النسبي عند سحب السيولة", "sweep_rvol", NEIGHBOR_LINES[4]),
        ):
            members = [r for r in same if r["stage"] == "parameter" and r["test"] in line]
            stable = [r for r in members if r["research_constraints_pass"] and r["net_return"] > 0 and
                      r["trades"] >= 30 and r["max_equity_drawdown"] < .07 and (r["profit_factor"] or 0) > 1]
            values = [f"{r['parameters'][field]*100:g}%" if field == "minimum_stop_fraction"
                      else f"{r['parameters'][field]:g}" for r in stable]
            lines.append(f"- {label}، القيم اللي عدّت شرط الاستقرار هي {', '.join(values) if values else 'مفيش'} "
                         f"من {len(members)} قيم مجرّبة.")
        lines += [""]
    lines += ["كل تشغيل له سجل صفقات ورفض، ومنحنى دقيقة بدقيقة، وأداء شهري وربع سنوي، "
              "وبصمات البيانات والكود. سحب عشرة آلاف مسار لمدة ٣٦٥ يوم استخدم كتل من ٧ أيام من عوائد المحفظة؛ "
              "التراجع في السحب يومي، والتراجع التاريخي محسوب بالدقيقة.", "",
              "النتايج بحثية. التحقق خارج سنة ٢٠٢٦ وإثبات ضوابط الهامش التاريخية لسه مطلوبين قبل أي قرار تشغيل."]
    atomic_write_json(output/"research_findings.json", result)
    atomic_write_json(output/"pareto.json", {mode: value["pareto"] for mode, value in result.items()})
    (output/"REPORT.md").write_text("\n".join(lines)+"\n", encoding="utf-8")


def run(args):
    args.output.mkdir(parents=True, exist_ok=True)
    code = code_identity()
    status = args.output/"status.json"
    atomic_write_json(status, {"stage": "preflight", "complete": False})
    manifest = json.loads((args.history/"resume_status.json").read_text())
    selected = select_universe(manifest, "A", "M15", "BOTH")
    assets, audit = research.load_assets(args.history, args.sources, selected, allow_current_tiers=True)
    atomic_write_json(args.output/"data_readiness.json", audit)
    universes = universe_map(assets)
    atomic_write_json(args.output/"study_manifest.json", {
        "code": code, "sklearn": sklearn.__version__, "period": FULL, "splits": SPLITS,
        "configurations": {k: asdict(v) for k, v in VARIANTS.items()}, "universes": universes,
        "costs_per_side_bps": COSTS, "risk_fractions": RISKS, "modes": MODES,
        "static_universes_retrospective": True, "historical_margin_verified": False,
        "historical_funding_enabled": True, "model": "research-only regularized logistic classifier",
        "production_selection": None,
    })
    save_code_snapshot(code, args.output/"experiments"/"code_snapshots")
    worker_data = args.output/"worker_data"/("assets-"+fingerprint(code)[:12])
    worker_data.mkdir(exist_ok=True)
    asset_rows = []
    for symbol, a in assets.items():
        trade = worker_data/(symbol+"-"+a.provenance["trade_sha256"]+".npy")
        np.save(trade, a.trade)
        mark = args.sources/symbol/"marks.npy"
        offset = (a.start-a.provenance["mark"]["start"])//60
        metadata = {k: v for k, v in vars(a).items() if k not in ("trade", "mark")}
        asset_rows.append((symbol, metadata, trade, mark, offset, len(a.trade)))
    del assets, a
    atomic_write_json(status, {"stage": "signal_scan", "complete": False})
    signal_configs = {fingerprint(config.strategy_inputs()): config for config in VARIANTS.values()}
    if args.reuse_signal_code:
        old = json.loads(args.reuse_signal_code.read_text())
        import_signal_caches(args.output/"signal_cache", selected, signal_configs.values(), old, code)
    with ProcessPoolExecutor(max_workers=args.workers) as scanners:
        scan_futures = []
        for config in signal_configs.values():
            for _, row, period, _ in selected:
                symbol = row["contract"]
                scan_futures.append(scanners.submit(scan_one, args.history/"history"/symbol, symbol, period,
                                                    config, args.output/"signal_cache"))
        for i, future in enumerate(as_completed(scan_futures), 1):
            future.result()
            atomic_write_json(status, {"stage": "signal_scan", "scanned": i, "required": len(scan_futures),
                                       "complete": False})
    rows = []
    choices = {mode: {"folds": {}, "full_candidates": []} for mode in MODES}
    with ProcessPoolExecutor(max_workers=args.workers, initializer=prepare_worker,
                             initargs=(args.history, args.output, asset_rows, selected, code)) as pool:
        def execute(stage, jobs):
            if code_identity() != code:
                raise RuntimeError("study code changed while running")
            futures = {pool.submit(run_one, item): i for i, item in enumerate(jobs)}
            batch = {}
            for future in as_completed(futures):
                row = future.result()
                batch[futures[future]] = row
                print(stage, row["mode"], row["test"], row["universe"], row["phase"], row["risk"],
                      row["cost"], row["trades"], round(row["net_return"], 5), flush=True)
                atomic_write_json(status, {"stage": stage, "complete": False, "stage_done": len(batch),
                                           "stage_required": len(jobs), "completed": len(rows)+len(batch),
                                           "last_experiment": row["experiment"]})
                if len(batch) % 4 == 0:
                    save_table(args.output, rows+[batch[i] for i in sorted(batch)])
            ordered = [batch[i] for i in range(len(jobs))]
            rows.extend(ordered)
            save_table(args.output, rows)
            return ordered

        params = execute("parameter", [job(test, mode, "A", universes, "parameter")
                                       for test in VARIANTS for mode in MODES])
        universe_jobs = []
        for mode in MODES:
            strongest = ranked_neighborhood([r for r in params if r["mode"] == mode], 30)[:3]
            choices[mode]["full_candidates"] = [r["test"] for r in strongest]
            universe_jobs += [job(r["test"], mode, universe, universes, "universe")
                              for r in strongest for universe in universes if universe != "A"]
        universe_results = execute("universe", universe_jobs)
        sensitivity_jobs = []
        for mode in MODES:
            finalists = []
            for test in choices[mode]["full_candidates"]:
                eligible = [r for r in params+universe_results if r["mode"] == mode and r["test"] == test]
                finalists.append(max(eligible, key=lambda r: rank_metrics(r, 30)))
            choices[mode]["sensitivity_finalists"] = relevant_rows(finalists)
            for test, universe in sorted({(r["test"], r["universe"]) for r in finalists} | {("T01", "A")}):
                sensitivity_jobs += [job(test, mode, universe, universes, "cost", cost=cost)
                                     for cost in COSTS if cost != "baseline"]
            for r in finalists:
                sensitivity_jobs += [job(r["test"], mode, r["universe"], universes, "risk", risk=risk)
                                     for risk in RISKS if risk != .0025]
        for fold in SPLITS:
            name = fold["name"]
            trained = execute(f"{name}_train", [job(test, mode, "A", universes, "selection", fold["train"], "train", name)
                                               for test in VARIANTS for mode in MODES])
            shortlisted = {mode: ranked_neighborhood([r for r in trained if r["mode"] == mode], 20)[:3]
                           for mode in MODES}
            validated = execute(f"{name}_validation", [
                job(test, mode, universe, universes, "selection", fold["validation"], "validation", name)
                for mode in MODES
                for test, universe in sorted({(r["test"], u) for r in shortlisted[mode] for u in universes}
                                             | {("T01", "A")})])
            test_jobs = []
            for mode in MODES:
                allowed = {r["test"] for r in shortlisted[mode]}
                candidate_pool = [r for r in validated if r["mode"] == mode and r["test"] in allowed]
                choice = max(candidate_pool, key=lambda r: rank_metrics(r, 8))
                choices[mode]["folds"][name] = {
                    "train_shortlist": relevant_rows(shortlisted[mode]), "validation_pick": relevant_rows([choice])[0],
                    "validation_positive_and_sufficient": bool(rank_metrics(choice, 8)[0] and choice["net_return"] > 0),
                }
                test_jobs += [job(choice["test"], mode, choice["universe"], universes, "selection", fold["test"], "test", name),
                              job("T01", mode, "A", universes, "fixed", fold["test"], "test", name)]
            atomic_write_json(args.output/"selections.json", choices)
            execute(f"{name}_test", test_jobs)
        execute("sensitivity", sensitivity_jobs)
    atomic_write_json(args.output/"selections.json", choices)
    report(args.output, rows, choices, universes)
    atomic_write_json(status, {"stage": "complete", "complete": True, "completed": len(rows),
                               "historical_margin_verified": False, "production_selection": None})


def scan_one(history, symbol, period, config, cache):
    return len(prepare_signals(history, symbol, period, config, cache)["signals"])


def import_signal_caches(cache, selected, configs, old_code, new_code):
    """Re-key verified raw signals across changes limited to portfolio or study code."""
    downstream = {"robust_portfolio.py", "robust_asymmetric.py", "robust_asymmetric_ai.py"}
    def upstream(code):
        return {k: v for k, v in code["source_hashes"].items() if Path(k).name not in downstream}
    if upstream(old_code) != upstream(new_code) or any(
        old_code.get(key) != new_code.get(key) for key in ("python", "numpy")
    ):
        raise ValueError("cannot reuse signals across different signal source or runtime versions")
    copied = 0
    for config in configs:
        for _, row, period, _ in selected:
            identity = {"schema": 1, "code": old_code, "dataset": row["history"]["history_sha256"],
                        "strategy": config.strategy_inputs(), "period": period, "symbol": row["contract"]}
            old_key = fingerprint(identity)
            source = cache/old_key/"signals.json.gz"
            if not source.exists():
                continue
            payload = read_compressed_json(source)
            if payload["fingerprint"] != old_key or payload["identity"] != identity or (
                payload["rows_hash"] != fingerprint(payload["signals"])
            ):
                raise ValueError(f"prior raw signal cache failed integrity verification: {source}")
            identity["code"] = new_code
            new_key = fingerprint(identity)
            target = cache/new_key/"signals.json.gz"
            if target.exists():
                continue
            for signal in payload["signals"]:
                signal["signal_fingerprint"] = new_key
            write_compressed_json(target, {
                "identity": identity, "fingerprint": new_key, "signals": payload["signals"],
                "rows_hash": fingerprint(payload["signals"]),
            })
            copied += 1
    print("Verified raw signal cache imports:", copied, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, default=Path("research/year2026_39_perpetual_rvol1"))
    parser.add_argument("--sources", type=Path, default=DEFAULT_PARENT/"source_audit")
    parser.add_argument("--output", type=Path, default=DEFAULT_PARENT/"m15_asymmetric_rr_optimization")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--reuse-signal-code", type=Path)
    args = parser.parse_args(argv)
    for name in ("history", "sources", "output"):
        setattr(args, name, getattr(args, name).resolve())
    if os.name == "nt" and not str(args.output).startswith("\\\\?\\"):
        args.output = Path("\\\\?\\" + str(args.output))
    if args.workers < 1:
        parser.error("--workers must be positive")
    run(args)


if __name__ == "__main__":
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[key] = "1"
    main()
