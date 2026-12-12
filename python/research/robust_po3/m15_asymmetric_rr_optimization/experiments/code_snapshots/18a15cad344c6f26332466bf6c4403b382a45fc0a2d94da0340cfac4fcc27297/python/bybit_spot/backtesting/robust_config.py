"""Immutable experiment inputs and reproducible research identities."""

from __future__ import annotations

import hashlib
import gzip
import json
import math
import platform
import subprocess
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import numpy as np

from ..po3_research import PriceConfig
from ..stage_volume import Baseline, Mode, Rule, STAGE_NAMES, VolumeConfig


def write_compressed_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=5) as stream:
        json.dump(value, stream, allow_nan=False, separators=(",", ":"), sort_keys=True)
    temporary.replace(path)


def read_compressed_json(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


@dataclass(frozen=True)
class ResearchConfig:
    capital: float = 100_000
    risk_fraction: float = 0.0025
    open_risk_fraction: float = 0.01
    max_positions: int = 4
    max_leverage: float = 2
    directional_leverage: float = 1
    cluster_leverage: float = 1
    correlation_threshold: float = 0.75
    correlation_days: int = 30
    fee_bps: float = 5.5
    slippage_bps: float = 3
    liquidation_fee_bps: float = 0
    target_rr: float = 1.5
    stop_buffer_bps: float = 5
    minimum_stop_fraction: float = 0
    break_even_r: float | None = None
    trailing_stop: str = "OFF"
    trailing_atr_period: int = 14
    trailing_atr_multiplier: float = 2
    sweep_rvol: float = 2
    reaction_rvol: float = 1.3
    displacement_rvol: float = 1.5
    volume_lookback: int = 48
    volume_baseline: str = "SMA"
    setup_bars: int = 28
    displacement_atr: float = 1
    displacement_body: float = 0.55
    regime_filter: str = "none"
    trend_period: int = 20
    adx_minimum: float = 20
    volatility_minimum: float = 0.001
    volatility_maximum: float = 0.10
    cost_multiplier: float = 1
    correlation_stress: bool = False
    long_target_rr: float | None = None
    short_target_rr: float | None = None
    ai_filter: str = "OFF"

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and not math.isfinite(value):
                raise ValueError(f"{field.name} must be finite")
        if self.capital <= 0 or not 0 < self.risk_fraction <= self.open_risk_fraction <= 1:
            raise ValueError("invalid capital or portfolio risk fractions")
        if type(self.max_positions) is not int or self.max_positions < 1:
            raise ValueError("max_positions must be a positive integer")
        if min(self.max_leverage, self.directional_leverage, self.cluster_leverage) <= 0:
            raise ValueError("exposure limits must be positive")
        if not 0 <= self.correlation_threshold <= 1 or type(self.correlation_days) is not int or self.correlation_days < 2:
            raise ValueError("invalid correlation inputs")
        if min(self.fee_bps, self.slippage_bps, self.liquidation_fee_bps, self.cost_multiplier) < 0:
            raise ValueError("execution costs must be nonnegative")
        if max(self.fee_bps, self.slippage_bps, self.liquidation_fee_bps)*self.cost_multiplier >= 10000:
            raise ValueError("effective costs must be below 100 percent per fill")
        if self.volume_baseline not in Baseline.__members__:
            raise ValueError("unknown volume baseline")
        if self.regime_filter not in ("none", "htf_trend", "structure", "btc_bias", "adx", "volatility"):
            raise ValueError("unknown regime filter")
        if type(self.trend_period) is not int or self.trend_period < 2:
            raise ValueError("invalid trend period")
        if not 0 <= self.adx_minimum <= 100:
            raise ValueError("ADX threshold must be between zero and 100")
        if not 0 <= self.volatility_minimum < self.volatility_maximum:
            raise ValueError("invalid volatility band")
        if not 0 <= self.minimum_stop_fraction < 1:
            raise ValueError("invalid minimum stop fraction")
        for value in (self.long_target_rr, self.short_target_rr):
            if value is not None and (isinstance(value, bool) or value <= 0):
                raise ValueError("directional reward-to-risk targets must be positive")
        if self.ai_filter not in ("OFF", "WALK_FORWARD_LOGISTIC"):
            raise ValueError("unknown research AI filter")
        if self.break_even_r is not None and (isinstance(self.break_even_r, bool) or self.break_even_r <= 0):
            raise ValueError("break-even trigger must be positive or None")
        if self.trailing_stop not in ("OFF", "ATR"):
            raise ValueError("unknown trailing stop mode")
        if type(self.trailing_atr_period) is not int or self.trailing_atr_period < 2 or self.trailing_atr_multiplier <= 0:
            raise ValueError("invalid trailing ATR inputs")
        self.price()
        self.volume()

    def price(self) -> PriceConfig:
        return PriceConfig(target_rr=self.target_rr, risk_fraction=self.risk_fraction,
                           stop_buffer_bps=self.stop_buffer_bps,
                           max_setup_bars=self.setup_bars, minimum_displacement_atr=self.displacement_atr,
                           minimum_displacement_body=self.displacement_body)

    def reward_to_risk(self, side: str) -> float:
        override = {"long": self.long_target_rr, "short": self.short_target_rr}[side]
        return self.target_rr if override is None else override

    def volume(self):
        return VolumeConfig(lookback=self.volume_lookback, minimum=30,
                            baseline=Baseline[self.volume_baseline]), {
            **{name: Rule(Mode.DISABLED, None) for name in STAGE_NAMES},
            "liquidity_sweep": Rule(Mode.HARD_FILTER, self.sweep_rvol),
            "reaction": Rule(Mode.HARD_FILTER, self.reaction_rvol),
            "displacement": Rule(Mode.HARD_FILTER, self.displacement_rvol),
        }

    def strategy_inputs(self):
        # Portfolio and cost changes reuse signals, but never reuse performance.
        return {key: asdict(self)[key] for key in (
            "target_rr", "stop_buffer_bps", "sweep_rvol", "reaction_rvol", "displacement_rvol", "volume_lookback",
            "volume_baseline", "setup_bars", "displacement_atr", "displacement_body",
            "regime_filter", "trend_period", "adx_minimum", "volatility_minimum", "volatility_maximum",
        )}


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def code_identity() -> dict:
    root = Path(__file__).resolve().parents[3]
    paths = [root / "python/po3_fvg_replay_validator.py",
             root / "python/bybit_spot/po3_research.py", root / "python/bybit_spot/stage_volume.py",
             root / "python/bybit_spot/backtesting/requirements.txt"]
    paths += sorted((root / "python/bybit_spot/backtesting").glob("robust*.py"))
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    return {"commit": commit, "python": platform.python_version(), "numpy": np.__version__,
            "source_hashes": {str(p.relative_to(root)): file_hash(p) for p in paths}}


def save_code_snapshot(identity: dict, destination: Path):
    root = Path(__file__).resolve().parents[3]
    target = destination/fingerprint(identity)
    identity_path = target/"identity.json"
    if identity_path.exists():
        if json.loads(identity_path.read_text()) != identity:
            raise RuntimeError("code snapshot identity mismatch")
        if any(file_hash(target/relative) != expected for relative, expected in identity["source_hashes"].items()):
            raise RuntimeError("code snapshot content corruption")
        return
    for relative, expected in identity["source_hashes"].items():
        source = root/relative
        if file_hash(source) != expected:
            raise RuntimeError("source changed while snapshotting experiment code")
        artifact = target/relative
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(source.read_bytes())
    (target/"identity.json").write_text(json.dumps(identity, indent=2), encoding="utf-8")
