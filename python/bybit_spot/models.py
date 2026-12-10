from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


ZERO = Decimal("0")


def dec(value: Any, default: str = "0") -> Decimal:
    try:
        result = Decimal(str(value))
    except Exception:
        return Decimal(default)
    return result if result.is_finite() else Decimal(default)


@dataclass(frozen=True)
class Instrument:
    symbol: str
    base_coin: str
    quote_coin: str
    status: str
    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal
    max_limit_qty: Decimal
    max_market_qty: Decimal
    min_notional: Decimal

    @property
    def mt5_symbol(self) -> str:
        return f"BYBIT_{self.symbol}"

    @property
    def metadata_complete(self) -> bool:
        return (
            bool(self.symbol and self.base_coin and self.quote_coin)
            and self.tick_size > ZERO
            and self.qty_step > ZERO
            and self.min_qty > ZERO
            and self.max_limit_qty > ZERO
            and self.max_market_qty > ZERO
            and self.min_notional > ZERO
        )

    @property
    def tradable(self) -> bool:
        return self.status == "Trading" and self.metadata_complete

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Instrument":
        lot = raw.get("lotSizeFilter") if isinstance(raw.get("lotSizeFilter"), dict) else {}
        price = raw.get("priceFilter") if isinstance(raw.get("priceFilter"), dict) else {}
        return cls(
            symbol=str(raw.get("symbol", "")).upper(),
            base_coin=str(raw.get("baseCoin", "")).upper(),
            quote_coin=str(raw.get("quoteCoin", "")).upper(),
            status=str(raw.get("status", "")),
            tick_size=dec(price.get("tickSize")),
            qty_step=dec(lot.get("qtyStep") or lot.get("basePrecision")),
            min_qty=dec(lot.get("minOrderQty")),
            max_limit_qty=dec(lot.get("maxLimitOrderQty") or lot.get("maxOrderQty")),
            max_market_qty=dec(lot.get("maxMarketOrderQty") or lot.get("maxOrderQty")),
            min_notional=dec(lot.get("minOrderAmt") or lot.get("minNotionalValue")),
        )


@dataclass(frozen=True)
class Ticker:
    symbol: str
    change_24h: Decimal
    turnover_24h: Decimal
    volume_24h: Decimal
    last_price: Decimal
    bid: Decimal
    ask: Decimal

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Ticker":
        return cls(
            symbol=str(raw.get("symbol", "")).upper(),
            change_24h=dec(raw.get("price24hPcnt")),
            turnover_24h=dec(raw.get("turnover24h")),
            volume_24h=dec(raw.get("volume24h")),
            last_price=dec(raw.get("lastPrice")),
            bid=dec(raw.get("bid1Price")),
            ask=dec(raw.get("ask1Price")),
        )


@dataclass
class UniverseSymbol:
    instrument: Instrument
    ticker: Ticker
    rank_sources: set[str] = field(default_factory=set)
    active_universe: bool = True
    managed_only: bool = False
    allow_new_entries: bool = True
    history_ready: bool = False
    feed_healthy: bool = False
    last_market_ms: int = 0

    def manifest_row(self) -> dict[str, Any]:
        i, t = self.instrument, self.ticker
        return {
            "bybit_symbol": i.symbol,
            "mt5_symbol": i.mt5_symbol,
            "base_coin": i.base_coin,
            "quote_coin": i.quote_coin,
            "status": i.status,
            "tick_size": str(i.tick_size),
            "qty_step": str(i.qty_step),
            "min_qty": str(i.min_qty),
            "max_limit_qty": str(i.max_limit_qty),
            "max_market_qty": str(i.max_market_qty),
            "min_notional": str(i.min_notional),
            "price_change_24h": str(t.change_24h),
            "turnover_24h": str(t.turnover_24h),
            "volume_24h": str(t.volume_24h),
            "last_price": str(t.last_price),
            "bid": str(t.bid),
            "ask": str(t.ask),
            "rank_sources": sorted(self.rank_sources),
            "active_universe": self.active_universe,
            "managed_only": self.managed_only,
            "allow_new_entries": self.allow_new_entries,
            "history_ready": self.history_ready,
            "feed_healthy": self.feed_healthy,
            "last_market_ms": self.last_market_ms,
        }


@dataclass(frozen=True)
class Kline:
    start_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    turnover: Decimal
    confirmed: bool = True
    volume_observed: bool = True

    def validate(self) -> None:
        if self.start_ms <= 0 or self.start_ms % 60_000:
            raise ValueError("invalid_bar_boundary")
        if min(self.open, self.high, self.low, self.close) <= ZERO:
            raise ValueError("invalid_ohlc_non_positive")
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError("invalid_ohlc_geometry")
        if not self.volume.is_finite() or not self.turnover.is_finite() or self.volume < ZERO or self.turnover < ZERO:
            raise ValueError("invalid_volume")


@dataclass(frozen=True)
class Balance:
    coin: str
    wallet: Decimal
    locked: Decimal
    borrowed: Decimal

    @property
    def available(self) -> Decimal:
        return max(ZERO, self.wallet - self.locked - self.borrowed)
