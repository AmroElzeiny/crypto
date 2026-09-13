"""Returns-based correlation for duplicated-exposure control (Part 2 §2).

Two rules decide the whole design:

1. **Returns, never prices.** Two assets that both trend up are ~1.0 correlated
   on raw prices whatever their actual co-movement, so a price correlation
   measures the trend and calls it duplication.  Log returns of *synchronized*
   bars measure co-movement.
2. **Insufficient history is a state, not a zero.** A pair that cannot be
   measured is reported ``INSUFFICIENT_SAMPLES``; the filter then treats it as
   *unknown*, which is neither "safe to add" nor "block".  Fabricating 0.0
   would silently approve exactly the duplicated exposure the filter exists to
   prevent.

Ownership (MIGRATION_CONTRACT §6.1): the *statistic* is computed here, once,
over the whole active universe — the same reason ranks are Python-owned, since
only the service holds every symbol's bars.  The *decision* (clustering, winner
selection, rejection) is applied in the EA, which is the only place that knows
the same-scan candidate set, the watchlist and the plan's direction.  The EA
never recomputes a correlation; it reads the published one.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Iterable, Mapping, Sequence

from .models import Kline

CORRELATION_SCHEMA_VERSION = "20260912_bybit_spot_correlation_matrix_v1"

ZERO = Decimal("0")
ONE = Decimal("1")

STATE_OK = "OK"
STATE_INSUFFICIENT_SAMPLES = "INSUFFICIENT_SAMPLES"
STATE_UNAVAILABLE = "UNAVAILABLE"

_CORR_Q = Decimal("0.0001")

#: Bybit kline interval token -> minutes.  ``D``/``W``/``M`` are accepted by the
#: config for completeness but cannot be aggregated from an M1 cache of the
#: size this service keeps, so they resolve to their true minute counts and the
#: sample check then reports the shortfall honestly.
_TF_MINUTES: dict[str, int] = {
    "1": 1, "3": 3, "5": 5, "15": 15, "30": 30,
    "60": 60, "120": 120, "240": 240, "360": 360, "720": 720,
    "D": 1440, "W": 10080, "M": 43200,
}


def timeframe_minutes(timeframe: str) -> int:
    try:
        return _TF_MINUTES[str(timeframe).strip().upper()]
    except KeyError as exc:
        raise ValueError(f"unsupported_correlation_timeframe:{timeframe}") from exc


def aggregate_closes(history: Sequence[Kline], timeframe: str) -> dict[int, Decimal]:
    """Fold confirmed M1 bars into ``{bucket_start_ms: close}`` on ``timeframe``.

    The bucket key is the aggregated bar's start, so two symbols align on the
    key itself — no tolerance window, no nearest-neighbour matching.  The close
    of a bucket is the close of its last observed M1 bar, and an incomplete
    bucket is dropped: a bucket built from three minutes of an hour is not the
    same observation as one built from sixty.
    """

    minutes = timeframe_minutes(timeframe)
    span_ms = minutes * 60_000
    buckets: dict[int, tuple[int, Decimal, int]] = {}
    for bar in history or ():
        if not bar.confirmed or bar.close <= ZERO or bar.start_ms <= 0:
            continue
        key = (bar.start_ms // span_ms) * span_ms
        seen = buckets.get(key)
        if seen is None or bar.start_ms > seen[0]:
            count = (seen[2] if seen else 0) + 1
            buckets[key] = (bar.start_ms, bar.close, count)
        else:
            buckets[key] = (seen[0], seen[1], seen[2] + 1)
    complete = {}
    for key, (_, close, count) in buckets.items():
        if count >= minutes:
            complete[key] = close
    return complete


def log_returns(closes: Mapping[int, Decimal]) -> dict[int, Decimal]:
    """``{bar_start_ms: ln(close/prev_close)}``, keyed by the *later* bar.

    Only consecutive buckets produce a return: a gap means the two closes are
    not one period apart, and pretending otherwise injects a multi-period move
    into a single-period series.
    """

    keys = sorted(closes)
    if len(keys) < 2:
        return {}
    span = min((keys[i + 1] - keys[i] for i in range(len(keys) - 1)), default=0)
    out: dict[int, Decimal] = {}
    if span <= 0:
        return out
    with localcontext() as ctx:
        ctx.prec = 28
        for index in range(1, len(keys)):
            previous, current = keys[index - 1], keys[index]
            if current - previous != span:
                continue
            prior_close, close = closes[previous], closes[current]
            if prior_close <= ZERO or close <= ZERO:
                continue
            try:
                out[current] = (close / prior_close).ln()
            except (InvalidOperation, ValueError):
                continue
    return out


def pearson(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal | None:
    """Sample Pearson correlation, or ``None`` when it is undefined.

    A zero-variance series (a symbol that did not move for the whole window)
    has no correlation — not a correlation of zero — so the answer is ``None``
    and the caller records ``INSUFFICIENT_SAMPLES`` rather than inventing
    independence.
    """

    count = len(xs)
    if count < 2 or count != len(ys):
        return None
    n = Decimal(count)
    mean_x = sum(xs, ZERO) / n
    mean_y = sum(ys, ZERO) / n
    cov = ZERO
    var_x = ZERO
    var_y = ZERO
    for x, y in zip(xs, ys):
        dx = x - mean_x
        dy = y - mean_y
        cov += dx * dy
        var_x += dx * dx
        var_y += dy * dy
    if var_x <= ZERO or var_y <= ZERO:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        denominator = (var_x * var_y).sqrt()
        if denominator <= ZERO:
            return None
        value = cov / denominator
    # Rounding can push a perfect correlation a hair past the unit bound.
    return max(-ONE, min(ONE, value))


@dataclass(frozen=True)
class CorrelationPair:
    symbol_a: str
    symbol_b: str
    correlation: Decimal
    samples: int
    state: str

    def as_row(self) -> dict[str, Any]:
        return {
            "a": self.symbol_a,
            "b": self.symbol_b,
            "correlation": str(self.correlation),
            "samples": self.samples,
            "state": self.state,
        }


@dataclass(frozen=True)
class CorrelationMatrix:
    schema_version: str
    timeframe: str
    lookback_bars: int
    min_samples: int
    threshold: Decimal
    generated_at_ms: int
    pairs: tuple[CorrelationPair, ...]
    symbols: tuple[str, ...]
    unavailable_symbols: tuple[str, ...]

    def lookup(self, symbol_a: str, symbol_b: str) -> CorrelationPair | None:
        a, b = sorted((str(symbol_a).upper(), str(symbol_b).upper()))
        for pair in self.pairs:
            if pair.symbol_a == a and pair.symbol_b == b:
                return pair
        return None

    def as_payload(self) -> dict[str, Any]:
        """Compact upper-triangle payload for the manifest.

        Only measurable pairs are emitted.  A pair that is absent is *unknown*,
        which the EA must treat as unknown; emitting an ``INSUFFICIENT_SAMPLES``
        row for every unmeasurable pair would make the manifest quadratic in
        the universe size for no added information.
        """

        return {
            "schema_version": self.schema_version,
            "timeframe": self.timeframe,
            "lookback_bars": self.lookback_bars,
            "min_samples": self.min_samples,
            "threshold": str(self.threshold),
            "generated_at_ms": self.generated_at_ms,
            "basis": "log_returns",
            "symbols": list(self.symbols),
            "unavailable_symbols": list(self.unavailable_symbols),
            "pairs": [pair.as_row() for pair in self.pairs if pair.state == STATE_OK],
        }


def build_matrix(
    returns_by_symbol: Mapping[str, Mapping[int, Decimal]],
    *,
    timeframe: str,
    lookback_bars: int,
    min_samples: int,
    threshold: Decimal,
    generated_at_ms: int = 0,
) -> CorrelationMatrix:
    """Pairwise correlations over synchronized observations only.

    Each pair is measured on the intersection of its two series' bar keys and
    on the **most recent** ``lookback_bars`` of that intersection, so a symbol
    listed for two days does not drag a mature pair's window back in time.
    """

    symbols = sorted(str(symbol).upper() for symbol in returns_by_symbol)
    normalized = {str(symbol).upper(): dict(series) for symbol, series in returns_by_symbol.items()}
    unavailable = tuple(
        symbol for symbol in symbols if len(normalized[symbol]) < max(1, int(min_samples))
    )
    pairs: list[CorrelationPair] = []
    for index, symbol_a in enumerate(symbols):
        for symbol_b in symbols[index + 1 :]:
            series_a = normalized[symbol_a]
            series_b = normalized[symbol_b]
            shared = sorted(set(series_a) & set(series_b))
            if lookback_bars > 0:
                shared = shared[-int(lookback_bars) :]
            if len(shared) < max(2, int(min_samples)):
                pairs.append(
                    CorrelationPair(
                        symbol_a, symbol_b, ZERO, len(shared), STATE_INSUFFICIENT_SAMPLES
                    )
                )
                continue
            value = pearson([series_a[key] for key in shared], [series_b[key] for key in shared])
            if value is None:
                pairs.append(
                    CorrelationPair(symbol_a, symbol_b, ZERO, len(shared), STATE_UNAVAILABLE)
                )
                continue
            pairs.append(
                CorrelationPair(
                    symbol_a,
                    symbol_b,
                    value.quantize(_CORR_Q),
                    len(shared),
                    STATE_OK,
                )
            )
    return CorrelationMatrix(
        schema_version=CORRELATION_SCHEMA_VERSION,
        timeframe=str(timeframe),
        lookback_bars=int(lookback_bars),
        min_samples=int(min_samples),
        threshold=Decimal(threshold),
        generated_at_ms=int(generated_at_ms),
        pairs=tuple(pairs),
        symbols=tuple(symbols),
        unavailable_symbols=unavailable,
    )


def returns_from_histories(
    histories: Mapping[str, Sequence[Kline]],
    *,
    timeframe: str,
) -> dict[str, dict[int, Decimal]]:
    return {
        str(symbol).upper(): log_returns(aggregate_closes(history, timeframe))
        for symbol, history in histories.items()
    }


# ---------------------------------------------------------------------------
# Clustering and winner selection
#
# This is the *decision* half.  It lives here so the research ledger, the tests
# and the MQL filter all describe one algorithm; the EA mirrors it exactly and
# the governance tests pin the two together.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExposureVerdict:
    symbol: str
    action: str  # "allow" | "block_existing_exposure" | "block_cluster_duplicate"
    reason: str
    counterpart: str
    correlation: Decimal
    samples: int
    cluster_id: int
    cluster_members: tuple[str, ...]
    cluster_winner: str
    correlation_state: str

    def as_row(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "action": self.action,
            "reason": self.reason,
            "counterpart": self.counterpart,
            "correlation": str(self.correlation),
            "samples": self.samples,
            "cluster_id": self.cluster_id,
            "cluster_members": list(self.cluster_members),
            "cluster_winner": self.cluster_winner,
            "correlation_state": self.correlation_state,
        }


def evaluate_exposure(
    candidates: Sequence[tuple[str, Decimal]],
    *,
    matrix: CorrelationMatrix,
    held_symbols: Iterable[str],
    threshold: Decimal | None = None,
) -> list[ExposureVerdict]:
    """Decide which same-direction candidates may add exposure.

    ``candidates`` is ``(symbol, strength)`` in the engine's own deterministic
    ranking order, strongest first; ``strength`` breaks ties inside a cluster
    and is the engine's existing setup ranking blended with liquidity quality —
    never symbol order, which would make the winner an artifact of the alphabet.

    Held symbols win unconditionally: exposure that already exists is not
    re-litigated against a candidate, because closing it is an exit decision,
    not an admission decision.
    """

    limit = Decimal(threshold if threshold is not None else matrix.threshold)
    held = sorted({str(symbol).upper() for symbol in held_symbols})
    verdicts: list[ExposureVerdict] = []
    clusters: dict[str, int] = {}
    cluster_members: dict[int, list[str]] = {}
    cluster_winner: dict[int, str] = {}
    next_cluster = 1

    for symbol, _strength in candidates:
        name = str(symbol).upper()
        blocking = None
        for existing in held:
            pair = matrix.lookup(name, existing)
            if pair and pair.state == STATE_OK and pair.correlation >= limit:
                if blocking is None or pair.correlation > blocking.correlation:
                    blocking = pair
        if blocking is not None:
            counterpart = blocking.symbol_b if blocking.symbol_a == name else blocking.symbol_a
            verdicts.append(
                ExposureVerdict(
                    symbol=name,
                    action="block_existing_exposure",
                    reason="correlated_with_open_spot_exposure",
                    counterpart=counterpart,
                    correlation=blocking.correlation,
                    samples=blocking.samples,
                    cluster_id=0,
                    cluster_members=(counterpart, name),
                    cluster_winner=counterpart,
                    correlation_state=STATE_OK,
                )
            )
            continue

        # Same-scan clustering: join the cluster of the first already-admitted
        # candidate this one is correlated with.  Iterating in ranking order
        # means the cluster's winner is always the one admitted first.
        joined = None
        joined_pair = None
        for admitted in (v.symbol for v in verdicts if v.action == "allow"):
            pair = matrix.lookup(name, admitted)
            if pair and pair.state == STATE_OK and pair.correlation >= limit:
                joined = admitted
                joined_pair = pair
                break
        if joined is not None and joined_pair is not None:
            cluster_id = clusters.get(joined)
            if cluster_id is None:
                cluster_id = next_cluster
                next_cluster += 1
                clusters[joined] = cluster_id
                cluster_members[cluster_id] = [joined]
                cluster_winner[cluster_id] = joined
            clusters[name] = cluster_id
            cluster_members[cluster_id].append(name)
            verdicts.append(
                ExposureVerdict(
                    symbol=name,
                    action="block_cluster_duplicate",
                    reason="duplicate_of_stronger_same_scan_candidate",
                    counterpart=joined,
                    correlation=joined_pair.correlation,
                    samples=joined_pair.samples,
                    cluster_id=cluster_id,
                    cluster_members=tuple(cluster_members[cluster_id]),
                    cluster_winner=cluster_winner[cluster_id],
                    correlation_state=STATE_OK,
                )
            )
            continue

        verdicts.append(
            ExposureVerdict(
                symbol=name,
                action="allow",
                reason="no_correlated_duplicate_exposure",
                counterpart="",
                correlation=ZERO,
                samples=0,
                cluster_id=clusters.get(name, 0),
                cluster_members=(name,),
                cluster_winner=name,
                correlation_state=(
                    STATE_OK if name in matrix.symbols and name not in matrix.unavailable_symbols
                    else STATE_INSUFFICIENT_SAMPLES
                ),
            )
        )
    return verdicts
