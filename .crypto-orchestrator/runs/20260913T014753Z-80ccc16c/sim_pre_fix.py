"""Simulate the 3-write production timeline with the CURRENT code to prove the
resync one-sided append is the producer of the stale interior bar.

Phase model (matches deployed AAVEUSDT: generation 1 bootstrap tail 01:42,
generation 2 resync tail 01:47, generation 3 resync tail 01:49):
  phase1 bootstrap: minute 3 still forming -> volume 1
  phase2 resync   : minute 3 now final (volume 5); minute 4 forming (volume 1)
  phase3 restart  : minute 3 final 5, minute 4 final 5, minute 5 forming 1
"""
from __future__ import annotations

import logging
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(r"C:\Users\amroe\Downloads\NovaAIS_Systems\Trading\PO3_Codex\crypto\python")))

from bybit_spot.market_data import MarketDataBridge  # noqa: E402
from bybit_spot.models import Instrument  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


class HistorySource:
    def __init__(self, rows):
        self.rows = rows

    def klines(self, symbol, **kwargs):
        end = kwargs.get("end_ms")
        eligible = self.rows if end is None else [r for r in self.rows if int(r[0]) <= int(end)]
        return list(reversed(eligible[-1000:]))


def raw_bar(start, price, volume="1"):
    return [str(start), price, price, price, price, volume, str(Decimal(price) * Decimal(volume))]


inst = Instrument(
    symbol="AAAUSDT", base_coin="AAA", quote_coin="USDT", status="Trading",
    tick_size=Decimal("0.01"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.01"),
    max_limit_qty=Decimal("999999"), max_market_qty=Decimal("999999"), min_notional=Decimal("1"),
)

phase1 = [raw_bar(60_000, "10", "1"), raw_bar(120_000, "11", "1"), raw_bar(180_000, "12", "1")]
phase2 = phase1 + [raw_bar(180_000, "12", "5"), raw_bar(240_000, "13", "1")]
phase2 = [raw_bar(60_000, "10", "1"), raw_bar(120_000, "11", "1"), raw_bar(180_000, "12", "5"), raw_bar(240_000, "13", "1")]
phase3 = [raw_bar(60_000, "10", "1"), raw_bar(120_000, "11", "1"), raw_bar(180_000, "12", "5"),
          raw_bar(240_000, "13", "5"), raw_bar(300_000, "14", "1")]

tmp = Path(tempfile.mkdtemp(prefix="sim_"))
now = [1_000_000]
b1 = MarketDataBridge(tmp, clock_ms=lambda: now[0])
s = b1.bootstrap(HistorySource(phase1), inst, bars_required=2)
print("after bootstrap:", [(b.start_ms, b.volume) for b in s.history])
now[0] = 1_060_000
s = b1.resync(HistorySource(phase2), inst)
print("after resync   :", [(b.start_ms, b.volume) for b in s.history])

b2 = MarketDataBridge(tmp, clock_ms=lambda: 1_120_000)
s2 = b2.bootstrap(HistorySource(phase3), inst, bars_required=2)
print("after restart  :", s2.history_origin, "pages", s2.history_rest_pages,
      [(b.start_ms, b.volume) for b in s2.history])
