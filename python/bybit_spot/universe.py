from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from .models import Instrument, Ticker, UniverseSymbol


class UniverseBuilder:
    """Build the one authoritative Spot scan set from comparable 24h fields."""

    def __init__(
        self,
        *,
        quote: str = "USDT",
        top_gainers: int = 10,
        top_losers: int = 10,
        top_volume: int = 10,
        excluded: Iterable[str] = (),
        min_turnover_24h: Decimal = Decimal("0"),
    ) -> None:
        self.quote = quote.upper()
        self.top_gainers = max(0, top_gainers)
        self.top_losers = max(0, top_losers)
        self.top_volume = max(0, top_volume)
        self.excluded = {value.upper() for value in excluded}
        minimum = Decimal(min_turnover_24h)
        if not minimum.is_finite() or minimum < 0:
            raise ValueError("min_turnover_24h=below_minimum:0")
        # Quote-notional 24h turnover a coin needs before it may be ranked at
        # all.  0 disables the floor.  Symbols it removed in the last build are
        # kept for the manifest and the operator log.
        self.min_turnover_24h = minimum
        self.excluded_low_turnover: tuple[str, ...] = ()

    def build(
        self,
        instruments: Iterable[Instrument],
        tickers: Iterable[Ticker],
        *,
        managed_symbols: Iterable[str] = (),
    ) -> list[UniverseSymbol]:
        # Active scan membership obeys status, quote and operator exclusions.
        # The wider catalog remains available only for identity-bound managed
        # exposure: a delisting, quote reconfiguration or new exclusion must
        # never make an existing strategy trade disappear from management.
        catalog_by_symbol = {
            item.symbol: item
            for item in instruments
            if item.metadata_complete
        }
        instrument_by_symbol = {
            item.symbol: item
            for item in catalog_by_symbol.values()
            if item.tradable
            and item.quote_coin == self.quote
            and item.symbol not in self.excluded
            and item.base_coin not in self.excluded
        }
        all_tickers = {
            item.symbol: item
            for item in tickers
            if item.symbol in catalog_by_symbol and item.last_price > 0
        }
        ticker_by_symbol = {
            item.symbol: item
            for item in all_tickers.values()
            if item.symbol in instrument_by_symbol and item.last_price > 0
        }
        # The liquidity floor runs before every ranking, so a thin coin cannot
        # enter through the gainer or loser list either: a 24h change measured
        # on almost no turnover is exactly the move the strategy cannot exit.
        # turnover24h (quote notional) is the basis; volume24h is in base units
        # and is not comparable across pairs, so it is never the threshold.
        if self.min_turnover_24h > 0:
            thin = sorted(
                symbol
                for symbol, item in ticker_by_symbol.items()
                if item.turnover_24h < self.min_turnover_24h
            )
            for symbol in thin:
                del ticker_by_symbol[symbol]
            self.excluded_low_turnover = tuple(thin)
        else:
            self.excluded_low_turnover = ()
        eligible = list(ticker_by_symbol.values())
        gainers = sorted(eligible, key=lambda x: (-x.change_24h, x.symbol))[: self.top_gainers]
        losers = sorted(eligible, key=lambda x: (x.change_24h, x.symbol))[: self.top_losers]
        # turnover24h is quote notional and is comparable across pairs sharing quote;
        # volume24h is retained in metadata but never used as the liquidity rank.
        volume = sorted(eligible, key=lambda x: (-x.turnover_24h, x.symbol))[: self.top_volume]

        selected: dict[str, UniverseSymbol] = {}
        for source, ranked in (("gainer", gainers), ("loser", losers), ("turnover", volume)):
            for ticker in ranked:
                row = selected.setdefault(
                    ticker.symbol,
                    UniverseSymbol(instrument_by_symbol[ticker.symbol], ticker),
                )
                row.rank_sources.add(source)

        for symbol in sorted({value.upper() for value in managed_symbols}):
            if symbol in selected or symbol not in catalog_by_symbol:
                continue
            ticker = all_tickers.get(symbol)
            if ticker is None:
                ticker = Ticker(
                    symbol=symbol,
                    change_24h=Decimal("0"),
                    turnover_24h=Decimal("0"),
                    volume_24h=Decimal("0"),
                    last_price=Decimal("0"),
                    bid=Decimal("0"),
                    ask=Decimal("0"),
                )
            selected[symbol] = UniverseSymbol(
                instrument=catalog_by_symbol[symbol],
                ticker=ticker,
                rank_sources={"managed"},
                active_universe=False,
                managed_only=True,
                allow_new_entries=False,
            )
        return [selected[key] for key in sorted(selected)]
