from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Mapping

from po3_env import load_dotenv


class ExecutionVenue(str, Enum):
    MT5 = "MT5"
    BYBIT = "BYBIT"


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = str(env.get(key, str(default))).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{key}=invalid_boolean")


def _integer(env: Mapping[str, str], key: str, default: int, minimum: int) -> int:
    try:
        value = int(str(env.get(key, default)).strip())
    except ValueError as exc:
        raise ValueError(f"{key}=invalid_integer") from exc
    if value < minimum:
        raise ValueError(f"{key}=below_minimum:{minimum}")
    return value


def _decimal(env: Mapping[str, str], key: str, default: str, minimum: str = "0") -> Decimal:
    try:
        value = Decimal(str(env.get(key, default)).strip())
    except InvalidOperation as exc:
        raise ValueError(f"{key}=invalid_decimal") from exc
    if not value.is_finite() or value < Decimal(minimum):
        raise ValueError(f"{key}=below_minimum:{minimum}")
    return value


def _default_common_files() -> Path:
    configured = str(os.environ.get("COMMON_FILES_DIR", "")).strip()
    if configured:
        return Path(configured)
    appdata = str(os.environ.get("APPDATA", "")).strip()
    if appdata:
        return Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files"
    return Path.home() / "AppData" / "Roaming" / "MetaQuotes" / "Terminal" / "Common" / "Files"


@dataclass(frozen=True)
class BybitConfig:
    venue: ExecutionVenue
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    testnet: bool
    scan_enabled: bool
    quote: str
    top_gainers: int
    top_losers: int
    top_volume: int
    universe_refresh_sec: int
    universe_exclude: frozenset[str]
    history_m1_bars: int
    stale_after_sec: int
    rest_timeout_sec: int
    rest_retries: int
    recv_window_ms: int
    poll_ms: int
    estimated_taker_fee_rate: Decimal
    estimated_slippage_rate: Decimal
    protection_verify_timeout_sec: int
    max_open_trades: int
    bus_root: Path
    state_db: Path

    @property
    def enabled(self) -> bool:
        return self.venue is ExecutionVenue.BYBIT

    @property
    def rest_url(self) -> str:
        return "https://api-testnet.bybit.com" if self.testnet else "https://api.bybit.com"

    @property
    def public_ws_url(self) -> str:
        host = "stream-testnet.bybit.com" if self.testnet else "stream.bybit.com"
        return f"wss://{host}/v5/public/spot"

    @property
    def private_ws_url(self) -> str:
        host = "stream-testnet.bybit.com" if self.testnet else "stream.bybit.com"
        return f"wss://{host}/v5/private"

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        load_file: bool = True,
    ) -> "BybitConfig":
        if env is None:
            if load_file:
                load_dotenv(override=True)
            env = os.environ
        raw_venue = str(env.get("EXECUTION_VENUE", "MT5")).strip().upper()
        try:
            venue = ExecutionVenue(raw_venue)
        except ValueError as exc:
            raise ValueError("EXECUTION_VENUE=must_be_MT5_or_BYBIT") from exc

        quote = str(env.get("BYBIT_QUOTE", "USDT")).strip().upper()
        if not quote.isalnum():
            raise ValueError("BYBIT_QUOTE=invalid")
        excluded = frozenset(
            token.strip().upper()
            for token in str(env.get("BYBIT_UNIVERSE_EXCLUDE", "")).replace(";", ",").split(",")
            if token.strip()
        )
        common = Path(str(env.get("COMMON_FILES_DIR", "")).strip()) if str(env.get("COMMON_FILES_DIR", "")).strip() else _default_common_files()
        bus_name = str(env.get("BYBIT_BUS_ROOT", "PO3_AI_BUS")).strip() or "PO3_AI_BUS"
        bus_root = common if common.name.lower() == bus_name.lower() else common / bus_name
        state_raw = str(env.get("BYBIT_STATE_DB", "")).strip()
        state_db = Path(state_raw) if state_raw else bus_root / "bybit" / "state" / "bybit_spot.sqlite3"

        api_key = str(env.get("BYBIT_API_KEY", "")).strip()
        api_secret = str(env.get("BYBIT_API_SECRET", "")).strip()
        if venue is ExecutionVenue.BYBIT and (not api_key or not api_secret):
            raise ValueError("BYBIT_credentials_missing")

        return cls(
            venue=venue,
            api_key=api_key,
            api_secret=api_secret,
            testnet=_bool(env, "BYBIT_TESTNET", True),
            scan_enabled=_bool(env, "BYBIT_SCAN_ENABLED", True),
            quote=quote,
            top_gainers=_integer(env, "BYBIT_TOP_GAINERS", 10, 0),
            top_losers=_integer(env, "BYBIT_TOP_LOSERS", 10, 0),
            top_volume=_integer(env, "BYBIT_TOP_VOLUME", 10, 0),
            universe_refresh_sec=_integer(env, "BYBIT_UNIVERSE_REFRESH_SEC", 300, 30),
            universe_exclude=excluded,
            # MT5 custom symbols derive every higher timeframe from M1.  The
            # strategy reads up to 120 daily bars and 180+ H4 bars, so a short
            # M1 seed silently breaks the existing PO3 hierarchy.
            history_m1_bars=_integer(env, "BYBIT_HISTORY_M1_BARS", 180_000, 180_000),
            stale_after_sec=_integer(env, "BYBIT_STALE_AFTER_SEC", 15, 3),
            rest_timeout_sec=_integer(env, "BYBIT_REST_TIMEOUT_SEC", 8, 1),
            rest_retries=_integer(env, "BYBIT_REST_RETRIES", 3, 0),
            recv_window_ms=_integer(env, "BYBIT_RECV_WINDOW_MS", 5_000, 1_000),
            poll_ms=_integer(env, "BYBIT_EXECUTION_POLL_MS", 250, 50),
            estimated_taker_fee_rate=_decimal(env, "BYBIT_ESTIMATED_TAKER_FEE_RATE", "0.001"),
            estimated_slippage_rate=_decimal(env, "BYBIT_ESTIMATED_SLIPPAGE_RATE", "0.001"),
            protection_verify_timeout_sec=_integer(env, "BYBIT_PROTECTION_VERIFY_TIMEOUT_SEC", 10, 1),
            max_open_trades=_integer(env, "BYBIT_MAX_OPEN_TRADES", 55, 1),
            bus_root=bus_root,
            state_db=state_db,
        )
