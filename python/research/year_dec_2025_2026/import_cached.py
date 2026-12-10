"""Prepare one year of Bybit candles, reusing verified local research data."""
import csv
import json
import time
import urllib.error
from datetime import date
from pathlib import Path

from bybit_spot import historical
from bybit_spot.volume import encode_executed_volume_series

root = Path(__file__).resolve().parents[1]
output = Path(__file__).parent / "history"
original_fetch = historical.fetch_history
sources = [
    root / "all_categories_20251013_20261012" / "history",
    root / "nov2026_31" / "history",
    root / "dec2026_31" / "history",
]


def fetch_cached(source, symbol, market, start_ms, end_ms, **kwargs):
    bars = {}
    for folder in sources:
        path = folder / f"P3_{symbol}.history.csv"
        volume = folder / f"P3_{symbol}.volume.bin"
        if not path.exists() or not volume.exists():
            continue
        with path.open(newline="", encoding="ascii") as stream:
            cached = []
            for row in csv.reader(stream):
                row[0] = str(int(row[0]) * 1000)
                cached.append(historical.parse_rest_kline(row))
        if encode_executed_volume_series(cached, market) != volume.read_bytes():
            raise ValueError(f"{symbol}: cached volume does not match candles")
        for bar in cached:
            if start_ms <= bar.start_ms < end_ms:
                previous = bars.setdefault(bar.start_ms, bar)
                if previous != bar:
                    raise ValueError(f"{symbol}: conflicting cached candles")
    missing = []
    gap = None
    for stamp in range(start_ms, end_ms, historical.MINUTE):
        if stamp not in bars and gap is None:
            gap = stamp
        elif stamp in bars and gap is not None:
            missing.append((gap, stamp))
            gap = None
    if gap is not None:
        missing.append((gap, end_ms))
    print(f"{symbol}: {len(bars)} cached candles, {len(missing)} gaps", flush=True)
    for left, right in missing:
        for attempt in range(5):
            try:
                for bar in original_fetch(source, symbol, market, left, right, **kwargs):
                    bars[bar.start_ms] = bar
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                print(f"{symbol}: connection error {exc}, attempt {attempt + 1}", flush=True)
                if attempt == 4:
                    raise
                time.sleep(30)
    return [bars[stamp] for stamp in sorted(bars)]


historical.fetch_history = fetch_cached
catalog = json.loads((Path(__file__).resolve().parents[2] / "bybit_spot" / "research_categories.json").read_text())
symbols = list(dict.fromkeys(symbol for group in catalog["categories"].values() for symbol in group["symbols"]))
historical.prepare_history(output, "spot", "USDT", symbols, None, None,
                           date(2025, 12, 9), date(2026, 12, 10), 14, delay=0.25)
