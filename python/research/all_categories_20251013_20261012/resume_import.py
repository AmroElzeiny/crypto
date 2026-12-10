"""Resume the interrupted research import using its saved, verified candles."""
import csv
import time
import urllib.error
from datetime import date
from pathlib import Path

from bybit_spot import historical
from bybit_spot.volume import encode_executed_volume_series

history = Path(__file__).parent / "history"
original_fetch = historical.fetch_history


def resume_fetch(source, symbol, market, start_ms, end_ms, **kwargs):
    candles = history / f"P3_{symbol}.history.csv"
    volume = history / f"P3_{symbol}.volume.bin"
    if candles.exists() and volume.exists():
        with candles.open(newline="", encoding="ascii") as stream:
            bars = []
            for row in csv.reader(stream):
                row[0] = str(int(row[0]) * 1000)
                bars.append(historical.parse_rest_kline(row))
        if bars and encode_executed_volume_series(bars, market) == volume.read_bytes():
            print(f"{symbol}: reused {len(bars)} saved candles", flush=True)
            return bars
        raise ValueError(f"{symbol}: saved candle and volume data disagree")
    while True:
        try:
            print(f"{symbol}: downloading", flush=True)
            return original_fetch(source, symbol, market, start_ms, end_ms, **kwargs)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            print(f"{symbol}: connection error {exc}; retrying in 60 seconds", flush=True)
            time.sleep(60)


historical.fetch_history = resume_fetch
symbols = "BTC ETH SOL ADA AVAX SUI ARB OP STRK ZK AAVE UNI CRV JUP AXS SAND GALA MANA DOGE SHIB PEPE BONK FLOKI WIF BRETT BOME MEME POPCAT MEW MOG PNUT GOAT NEIROCTO TOSHI CHILLGUY DOGS DEGEN BABYDOGE PENGU".split()
historical.prepare_history(history, "spot", "USDT", symbols, None, None,
                           date(2025, 10, 13), date(2026, 10, 13), 14, delay=0.25)
