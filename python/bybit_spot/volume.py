"""Deterministic Bybit Spot volume features.

Part 2 §1 makes volume a first-class decision feature.  The split of ownership
is recorded in `.crypto-orchestrator/current/MIGRATION_CONTRACT.md` §6.1 and is
not an aesthetic choice:

* **This module owns the universe-wide facts** — 24h base volume, 24h quote
  turnover, and the *ranks* of both across the active scan set.  Only the
  service sees the whole universe, so only the service can rank it.
* **The EA owns the bar-relative facts** — relative volume, rolling mean and
  median, acceleration and the abnormal-volume score on the candidate's own
  timeframe.  The EA already holds the authoritative bar series; recomputing it
  here would create a second copy that drifts.

Everything published here is a *deterministic, code-owned* number.  The model
may interpret it and may never supply it.  No raw series crosses the boundary:
the manifest carries scalars only.

`turnover24h` is quote notional and is the only cross-pair-comparable liquidity
measure for symbols sharing a quote coin; `volume24h` is base units and is
comparable only against the same symbol's own history.  Both are published,
and the *rank* that matters for liquidity is the turnover rank.
"""

from __future__ import annotations

import math
import struct

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Sequence

from .models import Kline, Ticker, dec

VOLUME_FEATURE_SCHEMA_VERSION = "20260912_bybit_spot_volume_features_v1"

ZERO = Decimal("0")

#: Feature states.  A feature set is never partially true: either every derived
#: number is backed by enough observations, or the state says so and the
#: consumer treats the numbers as absent rather than as zero.
STATE_OK = "OK"
STATE_INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
STATE_UNAVAILABLE = "UNAVAILABLE"

#: Closed bars required before any rolling statistic is published.  Below this
#: the mean/median/z-score of a handful of bars says more about the sample than
#: about the market.
MIN_SAMPLE_BARS = 30

#: Rolling window for the mean/median baseline, and the short/long windows the
#: acceleration ratio compares.  All in bars of the published aggregation.
DEFAULT_WINDOW_BARS = 60
ACCEL_FAST_BARS = 5
ACCEL_SLOW_BARS = 30

#: The z-score is clamped: an unclamped ratio on an illiquid symbol produces
#: five-digit "evidence" that dominates every other feature by magnitude alone.
ABNORMAL_SCORE_CLAMP = Decimal("10")

#: Published decimal places.  Ratios are dimensionless, so a fixed quantum is
#: both stable across symbols and stable across a replay.
_RATIO_Q = Decimal("0.000001")


def _q(value: Decimal, quantum: Decimal = _RATIO_Q) -> Decimal:
    try:
        return value.quantize(quantum)
    except (InvalidOperation, ValueError):
        return ZERO


def _median(values: Sequence[Decimal]) -> Decimal:
    if not values:
        return ZERO
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / Decimal(2)


def _mean(values: Sequence[Decimal]) -> Decimal:
    if not values:
        return ZERO
    return sum(values, ZERO) / Decimal(len(values))


def _stdev(values: Sequence[Decimal], mean: Decimal) -> Decimal:
    if len(values) < 2:
        return ZERO
    variance = sum(((value - mean) ** 2 for value in values), ZERO) / Decimal(len(values) - 1)
    if variance <= ZERO:
        return ZERO
    # Decimal has no sqrt on the context-free path; Decimal.sqrt() is exact
    # enough and keeps the whole pipeline off binary floats.
    return variance.sqrt()


@dataclass(frozen=True)
class VolumeFeatures:
    """One symbol's compact, normalized volume evidence.

    Every field is deterministic and code-owned.  ``state`` is authoritative:
    when it is not ``OK`` the rolling fields are zero *because they were not
    computed*, which is why the consumer must branch on the state and never on
    a zero.
    """

    symbol: str
    state: str
    sample_bars: int
    window_bars: int
    bar_volume: Decimal
    bar_turnover: Decimal
    mean_volume: Decimal
    median_volume: Decimal
    relative_volume: Decimal
    volume_acceleration: Decimal
    abnormal_volume_score: Decimal
    volume_24h: Decimal
    turnover_24h: Decimal
    price_change_24h: Decimal
    volume_rank: int = 0
    turnover_rank: int = 0
    universe_size: int = 0

    @property
    def ranked(self) -> bool:
        return self.universe_size > 0 and self.volume_rank > 0 and self.turnover_rank > 0

    def manifest_fields(self) -> dict[str, Any]:
        """The flat scalars the MQL bridge reads out of the universe manifest.

        Strings for every Decimal, matching the manifest convention already in
        `UniverseSymbol.manifest_row`: JSON floats would silently requantize
        values that the cost and rank logic compares for equality.
        """

        return {
            "volume_feature_schema_version": VOLUME_FEATURE_SCHEMA_VERSION,
            "volume_feature_state": self.state,
            "volume_sample_bars": self.sample_bars,
            "volume_window_bars": self.window_bars,
            "bar_volume": str(self.bar_volume),
            "bar_turnover": str(self.bar_turnover),
            "mean_volume": str(self.mean_volume),
            "median_volume": str(self.median_volume),
            "relative_volume": str(self.relative_volume),
            "volume_acceleration": str(self.volume_acceleration),
            "abnormal_volume_score": str(self.abnormal_volume_score),
            "volume_24h": str(self.volume_24h),
            "turnover_24h": str(self.turnover_24h),
            "price_change_24h": str(self.price_change_24h),
            "volume_rank": self.volume_rank,
            "turnover_rank": self.turnover_rank,
            "volume_universe_size": self.universe_size,
        }


def _unavailable(symbol: str, ticker: Ticker | None, state: str, window: int) -> VolumeFeatures:
    return VolumeFeatures(
        symbol=symbol,
        state=state,
        sample_bars=0,
        window_bars=window,
        bar_volume=ZERO,
        bar_turnover=ZERO,
        mean_volume=ZERO,
        median_volume=ZERO,
        relative_volume=ZERO,
        volume_acceleration=ZERO,
        abnormal_volume_score=ZERO,
        volume_24h=ticker.volume_24h if ticker else ZERO,
        turnover_24h=ticker.turnover_24h if ticker else ZERO,
        price_change_24h=ticker.change_24h if ticker else ZERO,
    )


def compute_volume_features(
    symbol: str,
    history: Sequence[Kline],
    ticker: Ticker | None,
    *,
    window_bars: int = DEFAULT_WINDOW_BARS,
    min_sample_bars: int = MIN_SAMPLE_BARS,
) -> VolumeFeatures:
    """Derive the rolling features for one symbol from its closed bars.

    ``history`` is oldest-first, as `MarketDataBridge` keeps it.  Only closed
    bars are used: the in-flight bar's volume is a fraction of its eventual
    value and would report every live symbol as abnormally quiet.
    """

    window = max(2, int(window_bars))
    closed = [bar for bar in history if bar.confirmed]
    if len(closed) < max(2, int(min_sample_bars)):
        return _unavailable(
            symbol,
            ticker,
            STATE_INSUFFICIENT_HISTORY if closed else STATE_UNAVAILABLE,
            window,
        )

    latest = closed[-1]
    # The baseline deliberately excludes the bar being measured, so a genuine
    # volume spike cannot inflate the baseline it is compared against.
    baseline = [bar.volume for bar in closed[-(window + 1) : -1]]
    if len(baseline) < 2:
        return _unavailable(symbol, ticker, STATE_INSUFFICIENT_HISTORY, window)

    mean_volume = _mean(baseline)
    median_volume = _median(baseline)
    relative = latest.volume / median_volume if median_volume > ZERO else ZERO

    fast_window = [bar.volume for bar in closed[-ACCEL_FAST_BARS:]]
    slow_source = closed[-(ACCEL_SLOW_BARS + ACCEL_FAST_BARS) : -ACCEL_FAST_BARS]
    slow_window = [bar.volume for bar in slow_source]
    if slow_window:
        slow_mean = _mean(slow_window)
        acceleration = (_mean(fast_window) / slow_mean - Decimal(1)) if slow_mean > ZERO else ZERO
    else:
        acceleration = ZERO

    stdev = _stdev(baseline, mean_volume)
    if stdev > ZERO:
        score = (latest.volume - mean_volume) / stdev
        score = max(-ABNORMAL_SCORE_CLAMP, min(ABNORMAL_SCORE_CLAMP, score))
    else:
        score = ZERO

    return VolumeFeatures(
        symbol=symbol,
        state=STATE_OK,
        sample_bars=len(baseline),
        window_bars=window,
        bar_volume=latest.volume,
        bar_turnover=latest.turnover,
        mean_volume=_q(mean_volume),
        median_volume=_q(median_volume),
        relative_volume=_q(relative),
        volume_acceleration=_q(acceleration),
        abnormal_volume_score=_q(score),
        volume_24h=ticker.volume_24h if ticker else ZERO,
        turnover_24h=ticker.turnover_24h if ticker else ZERO,
        price_change_24h=ticker.change_24h if ticker else ZERO,
    )


def encode_executed_volume_series(bars: Sequence[Kline], category: str = "spot") -> bytes:
    """Versioned little-endian M1 volume stream. A negative sample marks absent data."""
    category_id = {"spot": 1, "linear": 2, "inverse": 3}[category]
    if not bars:
        raise ValueError("empty_volume_series")
    first_ms = bars[0].start_ms
    if first_ms <= 0 or first_ms % 60_000:
        raise ValueError("invalid_volume_series_start")
    last_ms = first_ms - 60_000
    samples: list[float] = []
    for bar in bars:
        gap = bar.start_ms - last_ms
        if gap <= 0 or gap % 60_000 or not bar.confirmed:
            raise ValueError("invalid_volume_series_order_or_confirmation")
        samples.extend([-1.0] * (gap // 60_000 - 1))
        sample = float(bar.volume) if bar.volume_observed else -1.0
        if not math.isfinite(sample) or (bar.volume_observed and sample < 0):
            raise ValueError("invalid_executed_volume")
        samples.append(sample)
        last_ms = bar.start_ms
    header = struct.pack("<4sIqI", b"PV01", category_id, first_ms // 1000, len(samples))
    return header + struct.pack(f"<{len(samples)}d", *samples)


def assign_universe_ranks(
    features: Iterable[VolumeFeatures],
    *,
    active_symbols: Iterable[str] | None = None,
) -> dict[str, VolumeFeatures]:
    """Rank 1 = largest, across the **active** scan set only.

    Managed-only symbols keep their measured volumes but are excluded from the
    ranking population and carry rank 0: a symbol that is no longer scanned
    must not change the rank another symbol is judged by, and must not claim a
    rank inside a population it is not part of.
    """

    rows = list(features)
    by_symbol = {row.symbol: row for row in rows}
    population = (
        [row for row in rows if row.symbol in set(active_symbols)]
        if active_symbols is not None
        else rows
    )
    size = len(population)
    if size == 0:
        return by_symbol

    def _ranked(key) -> dict[str, int]:
        # Ties break on the symbol name so two equal turnovers rank stably
        # across scans instead of following dict order.
        ordered = sorted(population, key=lambda row: (-key(row), row.symbol))
        return {row.symbol: index + 1 for index, row in enumerate(ordered)}

    volume_ranks = _ranked(lambda row: row.volume_24h)
    turnover_ranks = _ranked(lambda row: row.turnover_24h)
    for symbol, row in list(by_symbol.items()):
        by_symbol[symbol] = VolumeFeatures(
            **{
                **row.__dict__,
                "volume_rank": volume_ranks.get(symbol, 0),
                "turnover_rank": turnover_ranks.get(symbol, 0),
                "universe_size": size if symbol in volume_ranks else 0,
            }
        )
    return by_symbol


def ticker_from_manifest_row(row: Mapping[str, Any]) -> Ticker:
    """Rebuild the 24h facts from a persisted manifest row (tests, research)."""

    return Ticker(
        symbol=str(row.get("bybit_symbol") or row.get("symbol") or "").upper(),
        change_24h=dec(row.get("price_change_24h")),
        turnover_24h=dec(row.get("turnover_24h")),
        volume_24h=dec(row.get("volume_24h")),
        last_price=dec(row.get("last_price")),
        bid=dec(row.get("bid")),
        ask=dec(row.get("ask")),
    )
