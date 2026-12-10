"""Bybit-candle PO3 replay and long-only spot execution simulation."""

from __future__ import annotations

import csv
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

from po3_fvg_replay_validator import (
    Bar, ReplaySetup, _atr, _body_frac, _detect_fvg, _is_displacement,
    _range_high_low, _structure_break, _update_fvg_state,
)

from .stage_volume import Rule, VolumeConfig, Window, evaluate


@dataclass(frozen=True)
class PriceConfig:
    lookback: int = 20
    swing_span: int = 3
    minimum_displacement_atr: float = 1.0
    minimum_displacement_body: float = 0.55
    max_setup_bars: int = 32
    max_fvg_age: int = 20
    stop_buffer_bps: float = 5.0
    target_rr: float = 1.5
    risk_fraction: float = 0.005
    score_floor: float = 0.0

    def __post_init__(self) -> None:
        if any(type(x) is not int or x < 2 for x in
               (self.lookback, self.swing_span, self.max_setup_bars, self.max_fvg_age)):
            raise ValueError("PO3 lookback, span and expiry settings must be integers of at least two")
        for value in (self.minimum_displacement_atr, self.minimum_displacement_body, self.stop_buffer_bps,
                      self.target_rr, self.risk_fraction, self.score_floor):
            if not math.isfinite(value):
                raise ValueError("PO3 price settings must be finite")
        if (self.minimum_displacement_atr <= 0 or not 0 <= self.minimum_displacement_body <= 1 or
                not 0 <= self.stop_buffer_bps < 10_000 or self.target_rr <= 0 or not 0 < self.risk_fraction <= 1):
            raise ValueError("invalid PO3 price or risk settings")


@dataclass
class Context:
    setup: ReplaySetup
    displacement_end: int = -1
    first_retrace: int = -1


@dataclass(frozen=True)
class Opportunity:
    key: str
    time: int
    bar_index: int
    stop: float
    score: float
    windows: dict[str, Window | None]


@dataclass(frozen=True)
class Market:
    minutes: dict[int, Bar]
    timeframe_bars: tuple[Bar | None, ...]
    volume: tuple[float | None, ...]
    first: int
    period: int


def load_market(path: Path, expected_digest: str, period: int) -> Market:
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected_digest:
            raise ValueError(f"{path.name} does not match the recorded history digest")
    if period < 60 or period % 60:
        raise ValueError("research timeframe must be a whole number of minutes")
    minutes: dict[int, Bar] = {}
    with path.open(newline="", encoding="ascii") as stream:
        for raw in csv.reader(stream):
            if len(raw) not in (7, 8):
                raise ValueError("invalid historical candle layout")
            stamp = int(raw[0])
            if stamp % 60 or (minutes and stamp <= next(reversed(minutes))):
                raise ValueError("historical minute rows are duplicated or out of order")
            opening, high, low, close, volume = map(float, (raw[1], raw[2], raw[3], raw[4], raw[-2]))
            if not all(math.isfinite(x) for x in (opening, high, low, close, volume)):
                raise ValueError("history has nonfinite prices or volume")
            if not 0 < low <= min(opening, close) <= max(opening, close) <= high or volume < 0:
                raise ValueError("history has invalid prices or volume")
            minutes[stamp] = Bar(str(stamp), opening, high, low, close, volume)
    if not minutes:
        raise ValueError("empty history")
    first = next(iter(minutes)) // period * period
    last = next(reversed(minutes)) // period * period
    aggregated = []
    for start in range(first, last + period, period):
        samples = [minutes.get(stamp) for stamp in range(start, start + period, 60)]
        if any(item is None for item in samples):
            aggregated.append(None)
        else:
            aggregated.append(Bar(str(start), samples[0].open, max(item.high for item in samples),
                                  min(item.low for item in samples), samples[-1].close,
                                  sum((item.volume for item in samples), 0.0)))
    return Market(minutes, tuple(aggregated), tuple(bar.volume if bar else None for bar in aggregated), first, period)


def _entry_confirmation(current: Bar, prior: Bar) -> bool:
    candle_range = current.high - current.low
    return bool(
        candle_range > 0 and current.close > current.open and _body_frac(current) >= 0.55
        and (current.high - current.close) / candle_range <= 0.35
        and (current.close > prior.high or (current.close > prior.open and current.open <= prior.close))
    )


def _reaction(bars: list[Bar], sweep: int, displacement: int, offset: int) -> Window | None:
    first = last = -1
    for index in range(sweep + 1, displacement + 1):
        if bars[index].close > bars[index].open:
            first = index if first < 0 else first
            last = index
        elif first >= 0:
            break
    return Window(first + offset, last + offset) if first >= 0 else None


def _round_increment(value: float, increment: Decimal, direction: str) -> float:
    units = (Decimal(str(value)) / increment).to_integral_value(rounding=direction)
    return float(units * increment)


def find_opportunities(market: Market, symbol: str, config: PriceConfig) -> list[Opportunity]:
    # Keep every context bounded. A missing minute breaks price continuity and
    # invalidates pending setups on that timeframe.
    opportunities, active, block = [], [], []
    offset = 0
    for index, bar in enumerate(market.timeframe_bars):
        if bar is None:
            active.clear()
            block.clear()
            offset = index + 1
            continue
        block.append(bar)
        idx = index - offset
        if idx < config.lookback:
            continue
        atr = _atr(block, idx)
        remaining = []
        confirmations = _entry_confirmation(bar, block[idx - 1])
        for context in active:
            setup = context.setup
            if idx - setup.sweep_idx > config.max_setup_bars:
                continue
            if setup.displacement_idx < 0:
                if _is_displacement(bar, block[idx - 1], "bull", atr,
                                    config.minimum_displacement_atr, config.minimum_displacement_body):
                    setup.displacement_idx = idx
                    context.displacement_end = idx
                remaining.append(context)
                continue
            if idx == setup.displacement_idx + 1:
                impulse = block[setup.displacement_idx]
                if bar.close > bar.open and bar.close > impulse.high and _body_frac(bar) >= 0.35:
                    context.displacement_end = idx
            if setup.bos_idx < 0:
                confirmed, structure, _ = _structure_break(block, idx, setup, config.swing_span)
                if confirmed:
                    setup.bos_idx, setup.structure_type = idx, structure
                remaining.append(context)
                continue
            if setup.fvg_idx < 0:
                bounds = _detect_fvg(block, idx, "bull")
                if bounds:
                    setup.fvg_idx = idx
                    setup.fvg_lower, setup.fvg_upper = bounds
                    setup.fvg_state = "virgin"
                remaining.append(context)
                continue
            if idx - setup.fvg_idx > config.max_fvg_age:
                continue
            _update_fvg_state(setup, bar)
            if setup.invalidation_reason != "ok" or setup.fvg_state in {"fully_mitigated", "structure_invalidated"}:
                continue
            if setup.target_price > 0 and bar.high >= setup.target_price and context.first_retrace < 0:
                continue
            if setup.entry_zone != "none" and context.first_retrace < 0:
                context.first_retrace = idx
            if context.first_retrace >= 0 and (idx == context.first_retrace or confirmations):
                sweep = setup.sweep_idx + offset
                fvg = setup.fvg_idx + offset
                impulse = setup.displacement_idx + offset
                windows = {
                    "accumulation": Window(sweep - config.lookback, sweep - 1),
                    "liquidity_sweep": Window(sweep, sweep),
                    "reaction": _reaction(block, setup.sweep_idx, setup.displacement_idx, offset),
                    "displacement": Window(impulse, context.displacement_end + offset),
                    "retracement": Window(fvg + 1, context.first_retrace + offset),
                    "entry_confirmation": Window(index, index) if confirmations else None,
                }
                key = f"{symbol}|buy|{block[setup.fvg_idx].time}|{block[setup.sweep_idx].time}|{block[setup.displacement_idx].time}"
                stop = min(block[setup.sweep_idx].low, setup.fvg_lower) * (1 - config.stop_buffer_bps / 10_000)
                score = 4.0 + 2.0 * _body_frac(block[setup.displacement_idx])
                opportunities.append(Opportunity(key, int(bar.time) + market.period, index, stop, score, windows))
            remaining.append(context)
        active = remaining
        high, low = _range_high_low(block, idx, config.lookback)
        if bar.low < low < bar.close and not (bar.high > high and bar.close < high):
            active.append(Context(ReplaySetup(direction="bull", sweep_idx=idx, target_price=2 * high - low)))
    return opportunities


def replay(
    market: Market, symbol: str, opportunities: list[Opportunity], start: int, end: int,
    price: PriceConfig, volume: VolumeConfig, rules: dict[str, Rule], deposit: float,
    fee_bps: float, slippage_bps: float, tick: float, step: float, min_qty: float,
    min_order_value: float, max_qty: float, output: Path, name: str, *, ai_gate=None,
) -> None:
    candidates = defaultdict(list)
    for entry in opportunities:
        if start <= entry.time < end:
            candidates[entry.time].append(entry)
    position = None
    seen = set()
    balance = deposit
    order_id = 0
    last_minute = None
    unit_cost = (fee_bps + slippage_bps) / 10_000
    tick_decimal = Decimal(str(tick))
    step_decimal = Decimal(str(step))
    if tick_decimal <= 0 or step_decimal <= 0 or min_qty <= 0 or max_qty < min_qty:
        raise ValueError(f"{symbol}: invalid spot order increments")
    volume_enabled = any(rule.mode for rule in rules.values())
    with (output / f"{name}.deals.csv").open("w", newline="", encoding="ascii") as deals, (
        output / f"{name}.trace.csv"
    ).open("w", newline="", encoding="ascii") as trace, (
        output / f"{name}.volume.jsonl"
    ).open("w", encoding="utf-8") as diagnostic:
        fills, actions = csv.writer(deals), csv.writer(trace)
        fills.writerow(("time", "symbol", "position", "order", "entry", "type", "quantity",
                        "price", "profit", "commission", "swap", "fee"))
        for stamp in range(start, end, 60):
            minute = market.minutes.get(stamp)
            if minute is None:
                # We cannot know whether a protective level filled during a
                # gap. Liquidate only at the first next observed price.
                continue
            gap_open = last_minute is not None and stamp != int(last_minute.time) + 60
            last_minute = minute
            if position and gap_open:
                entry, stop, target, qty, order = position
                gain = qty * (minute.open - entry)
                fills.writerow((stamp, symbol, order, order, "DEAL_ENTRY_OUT", "DEAL_TYPE_SELL",
                                qty, minute.open, gain, 0, 0, 0))
                balance += gain - qty * minute.open * unit_cost
                position = None
            scanned = []
            candidate_evidence = {}
            for candidate in candidates.get(stamp, ()):
                if candidate.key in seen:
                    continue
                evidence = evaluate(market.volume, candidate.windows, candidate.bar_index, volume, rules,
                                    market.first, market.period) if volume_enabled else {}
                if evidence:
                    diagnostic.write(json.dumps({**evidence, "symbol": symbol, "product": "spot", "unit": "base_coin",
                                                 "decision_epoch": stamp, "setup": candidate.key}, allow_nan=False) + "\n")
                delta = evidence.get("score_delta", 0.0)
                rejection = evidence.get("hard_rejection") or ""
                if rejection or candidate.score + delta < price.score_floor:
                    reason = rejection or ("po3_stage_volume_soft_below_score_floor" if delta < 0 else "price_score_floor")
                    if reason != "price_score_floor":
                        actions.writerow(("volume_rejected", candidate.key, 0, stamp, reason))
                    continue
                actions.writerow(("eligible", candidate.key, 0, stamp, ""))
                scanned.append((candidate.score + delta, candidate))
                if ai_gate is not None:
                    candidate_evidence[candidate.key] = evidence
            if position is None:
                for _, candidate in sorted(scanned, key=lambda row: (-row[0], row[1].key)):
                    opening = minute.open
                    stop = _round_increment(candidate.stop, tick_decimal, ROUND_FLOOR)
                    risk = opening - stop
                    if risk <= 0 or stop <= 0 or balance <= 0:
                        continue
                    qty = min(balance * price.risk_fraction / (risk + (opening + stop) * unit_cost),
                              balance / (opening * (1 + unit_cost)), max_qty)
                    qty = _round_increment(qty, step_decimal, ROUND_FLOOR)
                    if qty < min_qty or qty * opening < min_order_value:
                        continue
                    if ai_gate is not None and not ai_gate(candidate, candidate_evidence[candidate.key]):
                        actions.writerow(("ai_rejected", candidate.key, 0, stamp, "research_ai_veto"))
                        continue
                    target = _round_increment(opening + price.target_rr * risk, tick_decimal, ROUND_CEILING)
                    order_id += 1
                    position = opening, stop, target, qty, order_id
                    seen.add(candidate.key)
                    fills.writerow((stamp, symbol, order_id, order_id, "DEAL_ENTRY_IN", "DEAL_TYPE_BUY",
                                    qty, opening, 0, 0, 0, 0))
                    actions.writerow(("order", candidate.key, order_id, stamp, ""))
                    balance -= qty * opening * unit_cost
                    break
            if position:
                entry, stop, target, qty, order = position
                # Stop first if both limits are touched within the same M1 bar.
                # At a gap down, use the adverse observed open.
                closing = min(stop, minute.open) if minute.low <= stop else target if minute.high >= target else None
                if closing is not None:
                    gain = qty * (closing - entry)
                    fills.writerow((stamp, symbol, order, order, "DEAL_ENTRY_OUT", "DEAL_TYPE_SELL",
                                    qty, closing, gain, 0, 0, 0))
                    balance += gain - qty * closing * unit_cost
                    position = None
        if position and last_minute is not None:
            entry, _, _, qty, order = position
            closing = last_minute.close
            fills.writerow((int(last_minute.time) + 60, symbol, order, order, "DEAL_ENTRY_OUT", "DEAL_TYPE_SELL",
                            qty, closing, qty * (closing - entry), 0, 0, 0))
