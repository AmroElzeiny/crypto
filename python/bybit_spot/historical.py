"""Bybit public history and reproducible research-universe preparation."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, time as wall_time
from decimal import Decimal
from pathlib import Path
from typing import Any

from .io import atomic_write_bytes, atomic_write_json
from .market_data import parse_rest_kline
from .models import Kline
from .rest import BybitAPIError, BybitRestClient
from .volume import encode_executed_volume_series

MINUTE = 60_000
DAY = 1440 * MINUTE
MARKET_URL = "https://api.bybit.com"
PRODUCTS = {"spot": 1, "linear": 2, "inverse": 3}
SYMBOL_PATTERN = re.compile(r"[A-Z0-9]{2,27}\Z")
COINGECKO_URL = "https://api.coingecko.com/api/v3"


def epoch_ms(day: date) -> int:
    return int(datetime.combine(day, wall_time(), UTC).timestamp()) * 1000


def fetch_history(
    source: BybitRestClient, symbol: str, market: str, start_ms: int, end_ms: int, *, delay: float = 0.12
) -> list[Kline]:
    """Fetch complete M1 candles over [start, end), retaining gaps as gaps."""
    if start_ms >= end_ms or start_ms % MINUTE or end_ms % MINUTE:
        raise ValueError("history range must use aligned, increasing UTC minute boundaries")
    if end_ms > int(time.time() * 1000) // MINUTE * MINUTE:
        raise ValueError("history end overlaps an incomplete or future candle")
    cursor = end_ms - 1
    expected_pages = (end_ms - start_ms + 1000 * MINUTE - 1) // (1000 * MINUTE)
    bars: dict[int, Kline] = {}
    for _ in range(expected_pages + 2):
        rows = source.klines(
            symbol, category=market, limit=1000, start_ms=start_ms, end_ms=cursor, timeout_sec=30
        )
        if not rows:
            break
        parsed = [parse_rest_kline(row) for row in rows]
        for bar in parsed:
            if not start_ms <= bar.start_ms <= cursor or bar.start_ms + MINUTE > end_ms:
                raise ValueError(f"{symbol}: candle outside requested page")
            old = bars.setdefault(bar.start_ms, bar)
            if old != bar:
                raise ValueError(f"{symbol}: conflicting duplicate candle at {bar.start_ms}")
        cursor = min(bar.start_ms for bar in parsed) - 1
        if cursor < start_ms:
            break
        time.sleep(delay)
    else:
        raise ValueError(f"{symbol}: kline pagination exceeded the requested minute range")
    return sorted(bars.values(), key=lambda bar: bar.start_ms)


def _catalog(path: Path | None, theme: str) -> dict[str, Any]:
    if path is None:
        path = Path(__file__).with_name("research_categories.json")
    content = json.loads(path.read_text(encoding="utf-8-sig"))
    selected = content["categories"].get(theme.lower())
    if not isinstance(selected, dict) or not selected.get("symbols") or not selected.get("source"):
        raise ValueError(f"theme {theme!r} is missing from {path}")
    date.fromisoformat(selected["as_of"])
    return selected


def _category_get(path: str, **params: Any) -> Any:
    url = f"{COINGECKO_URL}/{path}?{urllib.parse.urlencode(params)}"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if attempt == 2 or exc.code not in (429, 500, 502, 503, 504):
                raise
            retry = exc.headers.get("Retry-After", "")
            time.sleep(min(30, max(2, int(retry) if retry.isdecimal() else 2 ** (attempt + 1))))
    raise RuntimeError("CoinGecko category fetch did not complete")


def coingecko_category(theme: str, quote: str) -> dict[str, Any]:
    """Resolve today's category membership using exact CoinGecko exchange asset IDs."""
    category = "meme-token" if theme.casefold() == "meme" else theme.casefold()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", category):
        raise ValueError(f"invalid CoinGecko category {theme!r}")

    def pages(path: str, size: int, list_key: str | None = None, **query: Any):
        previous = None
        for page in range(1, 501):
            payload = _category_get(path, page=page, **query)
            rows = payload.get(list_key) if list_key and isinstance(payload, dict) else payload
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError(f"invalid CoinGecko category response for {path}")
            if rows == previous:
                raise ValueError(f"CoinGecko category pagination did not advance for {path}")
            yield from rows
            if len(rows) < size:
                return
            previous = rows
            time.sleep(2.2)
        raise ValueError(f"CoinGecko category pagination exceeded its bound for {path}")

    members = {row["id"] for row in pages("coins/markets", 250, vs_currency="usd", category=category,
                                         order="id_asc", per_page=250, sparkline="false") if row.get("id")}
    if not members:
        raise ValueError(f"CoinGecko returned no members for {category!r}")
    pairs: dict[str, set[str]] = {}
    unidentified = set()
    for row in pages("exchanges/bybit_spot/tickers", 100, "tickers", order="base_target"):
        if row.get("target") != quote or row.get("market", {}).get("identifier") != "bybit_spot":
            continue
        bybit_pair = f"{row.get('base', '')}{quote}"
        if not SYMBOL_PATTERN.fullmatch(bybit_pair):
            continue
        asset = row.get("coin_id")
        if asset:
            pairs.setdefault(bybit_pair, set()).add(asset)
        else:
            unidentified.add(bybit_pair)
    identities = {
        pair: next(iter(candidates))
        for pair, candidates in pairs.items()
        if len(candidates) == 1 and not candidates.isdisjoint(members) and pair not in unidentified
    }
    return {
        "source": f"CoinGecko {category} and Bybit Spot exchange ticker IDs",
        "as_of": datetime.now(UTC).date().isoformat(),
        "scope": "current_provider_snapshot",
        "symbols": sorted(identities),
        "exchange_coin_ids": identities,
        "unidentified_pairs": sorted(unidentified),
        "ambiguous_pairs": sorted(pair for pair, ids in pairs.items() if len(ids) != 1),
        "category_coin_count": len(members),
        "references": ["https://docs.coingecko.com/reference/coins-markets",
                       "https://docs.coingecko.com/reference/exchanges-id-tickers"],
    }


def select_instruments(
    source: BybitRestClient,
    market: str,
    quote: str,
    symbols: list[str],
    theme: str | None,
    catalog: Path | None,
    category_source: str = "catalog",
) -> tuple[dict[str, dict[str, Any]], list[str], dict[str, Any] | None]:
    metadata = {row["symbol"]: row for row in source.instruments(category=market) if row.get("symbol")}
    if category_source == "coingecko" and (catalog or not theme or market != "spot"):
        raise ValueError("the CoinGecko category source requires a theme and Bybit Spot, without a local catalog")
    selection = (coingecko_category(theme, quote) if category_source == "coingecko"
                 else _catalog(catalog, theme) if theme else None)
    requested = [symbol.upper().replace("/", "").strip() for symbol in symbols]
    if selection:
        requested.extend(str(symbol).upper() for symbol in selection["symbols"])
    if not requested:
        raise ValueError("provide --symbols or --theme")
    matched, missing = {}, []
    for item in dict.fromkeys(requested):
        if not SYMBOL_PATTERN.fullmatch(item):
            raise ValueError(f"invalid symbol {item!r}")
        exact = metadata.get(item)
        if exact and exact.get("quoteCoin") == quote:
            matched[item] = exact
            continue
        candidates = [
            row for row in metadata.values()
            if row.get("baseCoin") == item and row.get("quoteCoin") == quote
            and (market == "spot" or row.get("contractType") in {"LinearPerpetual", "InversePerpetual"})
        ]
        if len(candidates) == 1:
            matched[candidates[0]["symbol"]] = candidates[0]
        else:
            missing.append(item)
    return matched, missing, selection


def _candle_csv(bars: list[Kline]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    for bar in bars:
        writer.writerow((bar.start_ms // 1000, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.turnover))
    return buffer.getvalue().encode("ascii")


def prepare_history(
    output: Path, market: str, quote: str, symbols: list[str], theme: str | None,
    catalog: Path | None, start: date, end: date, warmup_days: int, *,
    delay: float = 0.12, category_source: str = "catalog"
) -> dict[str, Any]:
    if market not in PRODUCTS or start >= end or warmup_days < 0:
        raise ValueError("invalid market, date range, or warmup")
    if epoch_ms(end) > int(time.time() * 1000):
        raise ValueError("end is exclusive and must be a completed UTC date boundary")
    output.mkdir(parents=True, exist_ok=True)
    source = BybitRestClient(base_url=MARKET_URL)
    instruments, missing, selection = select_instruments(source, market, quote, symbols, theme, catalog, category_source)
    beginning, ending = epoch_ms(start) - warmup_days * DAY, epoch_ms(end)
    manifest: dict[str, Any] = {
        "format": "po3_bybit_history_v1", "source": MARKET_URL, "product": market, "quote": quote,
        "volume_unit": "quote_coin" if market == "inverse" else "base_coin",
        "start": start.isoformat(), "end_exclusive": end.isoformat(), "warmup_days": warmup_days,
        "theme": theme, "taxonomy": selection, "missing_or_ambiguous_symbols": missing, "symbols": {},
        "universe_note": "Instrument metadata is a current snapshot. Historical delistings and theme membership require a dated input catalog.",
    }
    for symbol, row in instruments.items():
        try:
            bars = fetch_history(source, symbol, market, beginning, ending, delay=delay)
            if not bars:
                raise ValueError("no candles in requested range")
            raw_step = row["lotSizeFilter"].get("qtyStep") or row["lotSizeFilter"].get("basePrecision")
            step = Decimal(str(raw_step))
            if not step.is_finite() or step <= 0:
                raise ValueError("invalid instrument quantity step")
            csv_data = _candle_csv(bars)
            volume = encode_executed_volume_series(bars, market)
            first, last = bars[0].start_ms, bars[-1].start_ms
            native_symbol = "P3_" + symbol
            atomic_write_bytes(output / f"{native_symbol}.history.csv", csv_data)
            atomic_write_bytes(output / f"{native_symbol}.volume.bin", volume)
            in_period = [bar for bar in bars if bar.start_ms >= epoch_ms(start)]
            explicitly_missing = (ending - beginning) // MINUTE - len(bars)
            requested_minutes = (ending - epoch_ms(start)) // MINUTE
            warmup_minutes = len(bars) - len(in_period)
            result = {
                "status": "ready" if len(in_period) == requested_minutes and warmup_minutes == warmup_days * 1440 else "partial",
                "native_symbol": native_symbol, "base": row["baseCoin"], "quote": row["quoteCoin"],
                "instrument_status": row.get("status"), "launch_time_ms": row.get("launchTime"),
                "tick_size": row["priceFilter"]["tickSize"], "quantity_step": str(step),
                "minimum_quantity": row["lotSizeFilter"].get("minOrderQty") or str(step),
                "min_order_value": row["lotSizeFilter"].get("minOrderAmt") or row["lotSizeFilter"].get("minNotionalValue"),
                "max_quantity": row["lotSizeFilter"].get("maxOrderQty") or row["lotSizeFilter"].get("maxLimitOrderQty"),
                "first_ms": first, "last_ms": last, "observed_minutes": len(bars),
                "missing_minutes": explicitly_missing, "requested_period_observations": len(in_period),
                "warmup_observations": warmup_minutes,
                "history_sha256": hashlib.sha256(csv_data).hexdigest(),
                "volume_sha256": hashlib.sha256(volume).hexdigest(),
            }
            if market == "linear":
                result.update(contract_type=row.get("contractType"), settle_coin=row.get("settleCoin"))
        except (ValueError, KeyError, ArithmeticError, BybitAPIError, TimeoutError) as exc:
            result = {"status": "unavailable", "reason": str(exc)}
        manifest["symbols"][symbol] = result
    atomic_write_json(output / "history.json", manifest)
    return manifest
