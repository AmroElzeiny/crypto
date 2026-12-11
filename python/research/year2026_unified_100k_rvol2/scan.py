import json
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

import numpy as np

from bybit_spot.backtest import VOLUME_VARIANTS, _volume_config
from bybit_spot.historical import epoch_ms
from bybit_spot.po3_research import Market, PriceConfig, find_opportunities, load_market
from bybit_spot.stage_volume import evaluate
from po3_fvg_replay_validator import Bar

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT.parent / "year2026_39_perpetual_rvol1"
START = epoch_ms(date(2026, 1, 1)) // 1000
END = epoch_ms(date(2026, 12, 10)) // 1000
COUNT = (END - START) // 60
PRICE = PriceConfig(max_setup_bars=28, risk_fraction=0.01)
VOLUME, RULES = _volume_config({**VOLUME_VARIANTS["combined_hard"], "InpPO3SweepMinRVOL": 2})


def aggregate(minutes, period):
    first = next(iter(minutes)) // period * period
    last = next(reversed(minutes)) // period * period
    candles = []
    for stamp in range(first, last + period, period):
        samples = [minutes.get(t) for t in range(stamp, stamp + period, 60)]
        candles.append(None if None in samples else Bar(str(stamp), samples[0].open,
                       max(b.high for b in samples), min(b.low for b in samples), samples[-1].close,
                       sum((b.volume for b in samples), 0.0)))
    return Market(minutes, tuple(candles), tuple(b.volume if b else None for b in candles), first, period)


def scan(item):
    spot, row = item
    symbol = row["contract"]
    target = ROOT / "cache" / symbol
    target.mkdir(parents=True, exist_ok=True)
    results = {}
    if (target / "signals.json").exists():
        results = json.loads((target / "signals.json").read_text())
    periods = (300, 900, 3600, 86400)
    if all(str(p) in results for p in periods) and (target / "minute.npy").exists():
        return symbol, "cached"
    info = row["history"]
    path = SOURCE / "history" / symbol / (info["native_symbol"] + ".history.csv")
    market = load_market(path, info["history_sha256"], 300)
    candles = np.full((COUNT, 4), np.nan)
    for stamp, bar in market.minutes.items():
        if START <= stamp < END:
            candles[(stamp - START) // 60] = bar.open, bar.high, bar.low, bar.close
    np.save(target / "minute.npy", candles)
    for period in periods:
        if str(period) in results:
            continue
        if period != 300:
            market = aggregate(market.minutes, period)
        accepted = []
        for candidate in find_opportunities(market, symbol, PRICE, sides=("long", "short")):
            if not START <= candidate.time < END or candidate.time not in market.minutes:
                continue
            evidence = evaluate(market.volume, candidate.windows, candidate.bar_index,
                                VOLUME, RULES, market.first, period)
            score = candidate.score + evidence["score_delta"]
            if not evidence["hard_rejection"] and score >= PRICE.score_floor:
                accepted.append((candidate.time, candidate.key, candidate.stop, score, candidate.side))
        results[str(period)] = accepted
    temp = target / "signals.tmp"
    temp.write_text(json.dumps(results), encoding="utf-8")
    temp.replace(target / "signals.json")
    return symbol, [len(results[str(p)]) for p in periods]


if __name__ == "__main__":
    universe = json.loads((SOURCE / "resume_status.json").read_text())
    selected = [item for item in universe.items() if item[1]["status"] in ("ready", "partial")]
    assert len(selected) == 38
    with ProcessPoolExecutor(max_workers=4) as pool:
        for report in pool.map(scan, selected):
            print(*report, flush=True)
