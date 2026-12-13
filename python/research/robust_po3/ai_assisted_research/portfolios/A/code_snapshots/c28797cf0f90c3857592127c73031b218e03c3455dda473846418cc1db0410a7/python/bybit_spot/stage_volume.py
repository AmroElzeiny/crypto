"""Causal PO3 stage volume over a single instrument, product and timeframe."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from enum import IntEnum
from statistics import median
from typing import Sequence


class Mode(IntEnum):
    DISABLED = 0
    OBSERVATION_ONLY = 1
    SOFT_FILTER = 2
    HARD_FILTER = 3


class Baseline(IntEnum):
    SMA = 0
    EMA = 1
    MEDIAN = 2
    TRIMMED_MEAN = 3


STAGE_NAMES = ("accumulation", "liquidity_sweep", "reaction", "displacement", "retracement", "entry_confirmation")
MAXIMUM_STAGES = {"accumulation", "retracement"}


@dataclass(frozen=True)
class Window:
    first: int
    last: int


@dataclass(frozen=True)
class Rule:
    mode: Mode
    rvol: float | None
    percentile: float | None = None

    def __post_init__(self) -> None:
        if self.mode != Mode.DISABLED and self.rvol is None and self.percentile is None:
            raise ValueError("active stage needs a relative or percentile threshold")
        if self.rvol is not None and (not math.isfinite(self.rvol) or self.rvol < 0):
            raise ValueError("RVOL threshold must be finite and nonnegative")
        if self.percentile is not None and (not math.isfinite(self.percentile) or not 0 <= self.percentile <= 100):
            raise ValueError("percentile threshold must be between 0 and 100")


@dataclass(frozen=True)
class VolumeConfig:
    lookback: int = 48
    minimum: int = 30
    baseline: Baseline = Baseline.SMA
    trim: float = 0.1
    reward: float = 2
    penalty: float = 2

    def __post_init__(self) -> None:
        if (type(self.lookback) is not int or type(self.minimum) is not int or
                not 2 <= self.minimum <= self.lookback <= 2000):
            raise ValueError("min observations must be 2..lookback and lookback at most 2000")
        if not 0 <= self.trim < 0.5 or any(not math.isfinite(x) or x < 0 for x in (self.reward, self.penalty)):
            raise ValueError("invalid volume trim, reward, or penalty")


def _sum_window(volumes: Sequence[float | None], start: int, length: int) -> float | None:
    if start < 0 or start + length > len(volumes):
        return None
    total = 0.0
    for index in range(start, start + length):
        value = volumes[index]
        if value is None or value < 0 or not math.isfinite(value):
            return None
        total += value
    return total if math.isfinite(total) else None


@dataclass(frozen=True)
class Measurement:
    data_quality: str
    baseline_sample_size: int = 0
    missing_baseline_windows: int = 0
    event_volume: float | None = None
    baseline_volume: float | None = None
    rvol: float | None = None
    historical_percentile: float | None = None
    volume_acceleration: float | None = None
    anomaly_score: float | None = None
    baseline_spike_present: bool = False


def measure(
    volumes: Sequence[float | None], event: Window | None, last_completed: int, config: VolumeConfig
) -> Measurement:
    if event is None:
        return Measurement("EVENT_NOT_CONFIRMED")
    if event.first < 0 or event.last < event.first:
        return Measurement("INVALID_VOLUME_WINDOW")
    if event.last > last_completed:
        return Measurement("INCOMPLETE_EVENT")
    width = event.last - event.first + 1
    actual = _sum_window(volumes, event.first, width)
    if actual is None:
        return Measurement("MISSING_EVENT_VOLUME")
    first_start = event.first - width - config.lookback + 1
    previous_windows = [_sum_window(volumes, first_start + offset, width) for offset in range(config.lookback)]
    samples = [value for value in previous_windows if value is not None]
    count = len(samples)
    evidence = dict(baseline_sample_size=count, missing_baseline_windows=config.lookback - count,
                    event_volume=actual)
    if count < config.minimum:
        return Measurement("INSUFFICIENT_VALID_HISTORY", **evidence)
    mean = m2 = 0.0
    for index, value in enumerate(samples, start=1):
        delta = value - mean
        mean += delta / index
        m2 += delta * (value - mean)
    baseline = mean
    if config.baseline == Baseline.EMA:
        baseline = samples[0]
        alpha = 2 / (config.lookback + 1)
        for value in samples[1:]:
            baseline += alpha * (value - baseline)
    elif config.baseline == Baseline.MEDIAN:
        baseline = median(samples)
    elif config.baseline == Baseline.TRIMMED_MEAN:
        trim = math.floor(count * config.trim)
        baseline = 0.0
        for index, value in enumerate(sorted(samples)[trim:count - trim], start=1):
            baseline += (value - baseline) / index
    if not math.isfinite(baseline) or baseline <= 0:
        return Measurement("ZERO_OR_INVALID_BASELINE", **evidence)
    rvol = actual / baseline
    if not math.isfinite(rvol):
        return Measurement("INVALID_RVOL", **evidence)
    recent = previous_windows[-1]
    spread = math.sqrt(m2 / count) if m2 > 0 and math.isfinite(m2) else 0
    acceleration = actual / recent - 1 if recent else None
    anomaly = (actual - mean) / spread if spread else None
    return Measurement(
        "OK", **evidence, baseline_volume=baseline, rvol=rvol,
        historical_percentile=100 * (
            sum(value < actual for value in samples) + 0.5 * sum(value == actual for value in samples)
        ) / count,
        volume_acceleration=acceleration if acceleration is not None and math.isfinite(acceleration) else None,
        anomaly_score=anomaly if anomaly is not None and math.isfinite(anomaly) else None,
        baseline_spike_present=bool(spread and max(samples) - mean > 3 * spread),
    )


def evaluate(
    volumes: Sequence[float | None], windows: dict[str, Window | None], last_completed: int,
    config: VolumeConfig, rules: dict[str, Rule], first_epoch: int, period: int,
) -> dict:
    stages = {}
    hard_rejection = ""
    soft_fail = soft_pass = False
    for stage in STAGE_NAMES:
        rule = rules[stage]
        event = windows.get(stage)
        maximum = stage in MAXIMUM_STAGES
        result = Measurement("DISABLED") if rule.mode == Mode.DISABLED else measure(volumes, event, last_completed, config)
        status, reason = "DISABLED", ""
        if rule.mode != Mode.DISABLED:
            status, reason = "UNAVAILABLE", result.data_quality
            if result.data_quality == "OK":
                def passes(value: float, limit: float | None) -> bool:
                    return limit is None or (value <= limit if maximum else value >= limit)

                if not passes(result.rvol, rule.rvol):
                    status, reason = "FAIL", "RVOL_THRESHOLD"
                elif not passes(result.historical_percentile, rule.percentile):
                    status, reason = "FAIL", "PERCENTILE_THRESHOLD"
                else:
                    status, reason = "PASS", "THRESHOLDS_SATISFIED"
            if rule.mode == Mode.HARD_FILTER and status != "PASS" and not hard_rejection:
                hard_rejection = f"po3_stage_volume_{stage}:{reason}"
            if rule.mode == Mode.SOFT_FILTER:
                soft_fail |= status == "FAIL"
                soft_pass |= status == "PASS"
        stages[stage] = {
            **asdict(result), "mode": f"PO3_VOLUME_{rule.mode.name}", "result": status, "reason": reason,
            "maximum": maximum, "rvol_threshold": rule.rvol, "percentile_threshold": rule.percentile,
            "start": first_epoch + event.first * period if event else None,
            "last_start": first_epoch + event.last * period if event else None, "timeframe_seconds": period,
        }

    def ratio(numerator: str, denominator: str) -> float | None:
        top, bottom = stages[numerator]["rvol"], stages[denominator]["rvol"]
        if top is None or not bottom:
            return None
        value = top / bottom
        return value if math.isfinite(value) else None

    return {
        "schema_version": "po3_stage_volume_v1", "baseline_method": f"PO3_VOLUME_{config.baseline.name}",
        "lookback": config.lookback, "stages": stages, "hard_rejection": hard_rejection,
        "score_delta": -config.penalty if soft_fail else config.reward if soft_pass else 0.0,
        "reaction_to_sweep_rvol": ratio("reaction", "liquidity_sweep"),
        "retracement_to_displacement_rvol": ratio("retracement", "displacement"),
    }
