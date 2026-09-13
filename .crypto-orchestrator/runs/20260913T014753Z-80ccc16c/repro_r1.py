"""Read-only R1 reproducer: load deployed cache, fetch public REST overlap, diff.

Never writes to PO3_AI_BUS. Uses production functions only.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import urllib.request
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(r"C:\Users\amroe\Downloads\NovaAIS_Systems\Trading\PO3_Codex\crypto\python")))

from bybit_spot.market_data import (  # noqa: E402
    MarketDataBridge,
    fetch_m1_delta,
    parse_rest_kline,
)
from bybit_spot.models import Instrument  # noqa: E402

BUS = Path(
    r"C:\Users\amroe\AppData\Roaming\MetaQuotes\Terminal\Common\Files\PO3_AI_BUS\bybit\market"
)
SYM = "AAVEUSDT"

inst = Instrument(
    symbol=SYM,
    base_coin="AAVE",
    quote_coin="USDT",
    status="Trading",
    tick_size=Decimal("0.01"),
    qty_step=Decimal("0.0001"),
    min_qty=Decimal("0.01"),
    max_limit_qty=Decimal("999999"),
    max_market_qty=Decimal("999999"),
    min_notional=Decimal("1"),
)

tmp = Path(tempfile.mkdtemp(prefix="r1_"))
for name in (f"{SYM}.history.csv", f"{SYM}.history.meta.json"):
    shutil.copy2(BUS / name, tmp / name)
print("temp dir:", tmp)

bridge = MarketDataBridge(tmp, clock_ms=lambda: 0)
cached = bridge.load_history_cache(inst)
print("cached bars:", len(cached))
print("cached first:", cached[0].start_ms, "last:", cached[-1].start_ms)

# --- public REST fetch (unauthenticated, read-only) ---
url = (
    "https://api.bybit.com/v5/market/kline?category=spot&symbol="
    f"{SYM}&interval=1&limit=1000"
)
with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310
    payload = json.loads(resp.read().decode("utf-8"))
rows = payload["result"]["list"]
print("rest rows:", len(rows))
rest = [parse_rest_kline(r) for r in rows]


class _Src:
    def __init__(self, rows):
        self.rows = rows

    def klines(self, symbol, **kwargs):
        return self.rows


# Reproduce production fetch_m1_delta window exactly.
anchor = cached[:-1]
last_kept = anchor[-1].start_ms
collected = rest
window_start = max(anchor[0].start_ms, min(b.start_ms for b in collected))
rest_overlap = {
    b.start_ms: b for b in collected if window_start <= b.start_ms <= last_kept
}
cached_by_start = {b.start_ms: b for b in anchor}
print("anchor last_kept:", last_kept, "window_start:", window_start)
print("rest_overlap count:", len(rest_overlap))

fields = ("open", "high", "low", "close", "volume", "turnover", "confirmed")
mismatch_count = 0
missing_in_cache = 0
extra_traded = 0
for start, bar in sorted(rest_overlap.items()):
    cb = cached_by_start.get(start)
    if cb is None:
        missing_in_cache += 1
        if missing_in_cache <= 5:
            print("REST-only minute", start, bar)
        continue
    if cb != bar:
        mismatch_count += 1
        if mismatch_count <= 10:
            diffs = [
                f"{f}: cached={getattr(cb, f)!r} rest={getattr(bar, f)!r}"
                for f in fields
                if getattr(cb, f) != getattr(bar, f)
            ]
            print("MISMATCH", start, "|", "; ".join(diffs))
# cached traded minutes absent from REST
for b in anchor:
    if window_start <= b.start_ms <= last_kept and b.volume > 0 and b.start_ms not in rest_overlap:
        extra_traded += 1
        if extra_traded <= 5:
            print("CACHE-only traded minute", b.start_ms, b)

print("mismatch_count=", mismatch_count)
print("missing_in_cache=", missing_in_cache)
print("cache_only_traded=", extra_traded)

# Now call production function and capture reason.
try:
    merged = fetch_m1_delta(_Src(rows), SYM, cached=cached, bars_required=180000)
    print("fetch_m1_delta OK merged len", len(merged))
except Exception as exc:  # noqa: BLE001
    print("fetch_m1_delta raised:", type(exc).__name__, exc)
