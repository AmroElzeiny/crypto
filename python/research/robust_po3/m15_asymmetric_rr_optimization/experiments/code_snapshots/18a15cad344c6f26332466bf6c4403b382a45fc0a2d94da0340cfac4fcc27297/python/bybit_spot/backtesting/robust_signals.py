"""Causal feature preparation with content-addressed PO3 evidence caches."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from ..io import atomic_write_json
from ..po3_research import load_market, find_opportunities
from ..stage_volume import evaluate
from po3_fvg_replay_validator import _detect_fvg
from .robust_config import ResearchConfig, code_identity, file_hash, fingerprint, write_compressed_json, read_compressed_json

PERIODS = {"M5": 300, "M15": 900, "M30": 1800}
SHORT_CANDIDATES = ("PENGU", "ZK", "SUI", "JUP", "FLOKI", "CRV", "PEPE", "BTC",
                    "POPCAT", "BONK", "UNI", "OP", "MEW", "SHIB")
MIXED = {"CHILLGUY": ("M5", "SHORT_ONLY"), "ZK": ("M15", "BOTH"),
         "STRK": ("M5", "LONG_ONLY"), "PEPE": ("M15", "SHORT_ONLY")}


def select_universe(manifest: dict, universe: str, period: str, direction: str):
    if universe not in ("A", "B", "C") or period not in PERIODS:
        raise ValueError("invalid universe or timeframe")
    if direction not in ("LONG_ONLY", "SHORT_ONLY", "BOTH"):
        raise ValueError("invalid direction")
    result = []
    for spot, row in manifest.items():
        if row["status"] != "ready":
            continue
        base = spot.removesuffix("USDT")
        if universe == "B" and base not in SHORT_CANDIDATES:
            continue
        selected_period, selected_direction = period, direction
        if universe == "C":
            if base not in MIXED:
                continue
            selected_period, selected_direction = MIXED[base]
        result.append((spot, row, selected_period, selected_direction))
    return result


def indicators(bars):
    """Wilder ATR and ADX use only observations up to the supplied closed bar."""
    n = len(bars)
    atr = np.full(n, np.nan)
    adx = np.full(n, np.nan)
    values, tr, plus, minus = [], [], [], []
    sm_tr = sm_plus = sm_minus = None
    dx_history = []
    last_adx = None
    for i, bar in enumerate(bars):
        if bar is None:
            values, tr, plus, minus, dx_history = [], [], [], [], []
            sm_tr = sm_plus = sm_minus = last_adx = None
            continue
        if not values:
            values.append(bar)
            continue
        previous = values[-1]
        up, down = bar.high - previous.high, previous.low - bar.low
        tr.append(max(bar.high-bar.low, abs(bar.high-previous.close), abs(bar.low-previous.close)))
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        values.append(bar)
        if len(tr) < 14:
            continue
        if sm_tr is None:
            sm_tr, sm_plus, sm_minus = sum(tr[-14:]), sum(plus[-14:]), sum(minus[-14:])
        else:
            sm_tr = sm_tr-sm_tr/14+tr[-1]
            sm_plus = sm_plus-sm_plus/14+plus[-1]
            sm_minus = sm_minus-sm_minus/14+minus[-1]
        atr[i] = sm_tr/14
        denominator = sm_plus+sm_minus
        dx = 100*abs(sm_plus-sm_minus)/denominator if denominator else 0.0
        dx_history.append(dx)
        if len(dx_history) >= 14:
            last_adx = sum(dx_history[-14:])/14 if last_adx is None else (13*last_adx+dx)/14
            adx[i] = last_adx
    return atr, adx


def completed_higher_closes(market, decision, length):
    """Previous fully closed four-hour bars assembled from the observed source."""
    boundary = decision // 14400 * 14400
    result = []
    for start in range(boundary-length*14400, boundary, 14400):
        stamps = range(start, start+14400, market.period)
        indices = [(stamp-market.first)//market.period for stamp in stamps]
        if any(index < 0 or index >= len(market.timeframe_bars) or market.timeframe_bars[index] is None
               for index in indices):
            return []
        result.append(market.timeframe_bars[indices[-1]].close)
    return result


def prepare_signals(history: Path, symbol: str, period: str, config: ResearchConfig, cache: Path):
    manifest = json.loads((history/"history.json").read_text(encoding="utf-8-sig"))
    row = manifest["symbols"][symbol]
    if manifest["product"] != "linear" or row.get("contract_type") != "LinearPerpetual":
        raise ValueError("linear perpetual history required")
    source = history/(row["native_symbol"]+".history.csv")
    digest = file_hash(source)
    if digest != row["history_sha256"]:
        raise ValueError("historical trade data digest mismatch")
    identity = {"schema": 1, "code": code_identity(), "dataset": digest,
                "strategy": config.strategy_inputs(), "period": period, "symbol": symbol}
    key = fingerprint(identity)
    target = cache/key/"signals.json.gz"
    if target.exists():
        result = read_compressed_json(target)
        if result["fingerprint"] != key or result["identity"] != identity:
            raise ValueError("signal cache identity mismatch")
        if result["rows_hash"] != fingerprint(result["signals"]):
            raise ValueError("signal cache content corruption")
        return result
    market = load_market(source, digest, PERIODS[period])
    atr, adx = indicators(market.timeframe_bars)
    volume, rules = config.volume()
    result = []
    for candidate in find_opportunities(market, symbol, config.price(), sides=("long", "short")):
        evidence = evaluate(market.volume, candidate.windows, candidate.bar_index, volume, rules,
                            market.first, market.period)
        i = candidate.bar_index
        current = market.timeframe_bars[i]
        high = completed_higher_closes(market, candidate.time, config.trend_period)
        htf = "unknown" if not high else "bull" if high[-1] > sum(high)/len(high) else "bear"
        vol = float(atr[i])/current.close if np.isfinite(atr[i]) else None
        strength = float(adx[i]) if np.isfinite(adx[i]) else None
        direction = "bull" if candidate.side == "long" else "bear"
        fvg_stamp = int(candidate.key.split("|")[2])
        fvg_index = (fvg_stamp-market.first)//market.period
        bounds = _detect_fvg(list(market.timeframe_bars[max(0,fvg_index-2):fvg_index+1]), 2, direction)
        sweep = candidate.windows["liquidity_sweep"].first
        duration_bars = candidate.bar_index-sweep+1
        rejection = evidence["hard_rejection"]
        if not rejection and candidate.score+evidence["score_delta"] < config.price().score_floor:
            rejection = "price_score_floor"
        structure_direction = "unknown"
        if i >= 20 and all(bar is not None for bar in market.timeframe_bars[i-20:i]):
            prior = market.timeframe_bars[i-20:i]
            structure_direction = ("bull" if current.close > max(b.high for b in prior) else
                                   "bear" if current.close < min(b.low for b in prior) else "range")
        if not rejection:
            if config.regime_filter == "htf_trend" and htf != direction:
                rejection = "higher_timeframe_trend"
            elif config.regime_filter == "structure" and structure_direction != direction:
                rejection = "market_structure"
            elif config.regime_filter == "adx" and (strength is None or strength < config.adx_minimum):
                rejection = "adx"
            elif config.regime_filter == "volatility" and (
                vol is None or not config.volatility_minimum <= vol <= config.volatility_maximum
            ):
                rejection = "volatility"
        result.append({
            "id": candidate.key, "time": candidate.time, "symbol": symbol, "period": period,
            "side": candidate.side, "stop": candidate.stop, "score": candidate.score+evidence["score_delta"],
            "rejection": rejection, "stage_metrics": evidence, "atr": float(atr[i]) if np.isfinite(atr[i]) else None,
            "adx": strength, "volatility": vol, "htf_trend": htf, "market_structure": structure_direction,
            "setup_bars": duration_bars, "setup_seconds": duration_bars*market.period,
            "fvg_lower": bounds[0] if bounds else None, "fvg_upper": bounds[1] if bounds else None,
            "signal_fingerprint": key,
        })
    output = {"identity": identity, "fingerprint": key, "signals": result, "rows_hash": fingerprint(result)}
    target.parent.mkdir(parents=True, exist_ok=True)
    write_compressed_json(target, output)
    return output
