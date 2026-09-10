from __future__ import annotations

from collections.abc import Iterable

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
    ) -> None:
        self.quote = quote.upper()
        self.top_gainers = max(0, top_gainers)
        self.top_losers = max(0, top_losers)
        self.top_volume = max(0, top_volume)
        self.excluded = {value.upper() for value in excluded}

    def build(
        self,
        instruments: Iterable[Instrument],
        tickers: Iterable[Ticker],
        *,
        managed_symbols: Iterable[str] = (),
    ) -> list[UniverseSymbol]:
        instrument_by_symbol = {
            item.symbol: item
            for item in instruments
            if item.tradable
            and item.quote_coin == self.quote
            and item.symbol not in self.excluded
            and item.base_coin not in self.excluded
        }
        ticker_by_symbol = {
            item.symbol: item
            for item in tickers
            if item.symbol in instrument_by_symbol and item.last_price > 0
        }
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
            if symbol in selected or symbol not in instrument_by_symbol or symbol not in ticker_by_symbol:
                continue
            selected[symbol] = UniverseSymbol(
                instrument=instrument_by_symbol[symbol],
                ticker=ticker_by_symbol[symbol],
                rank_sources={"managed"},
                active_universe=False,
                managed_only=True,
                allow_new_entries=False,
            )
        return [selected[key] for key in sorted(selected)]
