import csv
import gzip
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import requests

from bybit_spot.historical import MINUTE, epoch_ms
from bybit_spot.io import atomic_write_json
from bybit_spot.market_data import parse_rest_kline

ROOT = Path(__file__).resolve().parent
API = "https://api.bybit.com"
START, END = date(2026, 1, 1), date(2026, 12, 10)
WARMUP = 94
LEFT = epoch_ms(START) - WARMUP * 1440 * MINUTE
RIGHT = epoch_ms(END)
session = requests.Session()


def get(path, **params):
    for attempt in range(10):
        delay = min(300, 10 * 2 ** attempt)
        try:
            response = session.get(API + path, params=params, timeout=25)
            if response.status_code == 403:
                session.close()
                delay = 610
                raise RuntimeError("HTTP 403")
            if response.status_code == 429:
                delay = max(delay, float(response.headers.get("Retry-After", "0") or "0"))
                raise RuntimeError("HTTP 429")
            response.raise_for_status()
            payload = response.json()
            code = payload.get("retCode")
            if code == 0:
                time.sleep(0.65)
                return payload["result"]
            if code == 10001 and path.endswith("instruments-info"):
                return {"list": []}
            if code not in (10000, 10006, 10016, 10429):
                raise ValueError(f"Bybit {code}: {payload.get('retMsg')}")
            reset = float(response.headers.get("X-Bapi-Limit-Reset-Timestamp", "0"))
            if reset:
                delay = max(delay, reset / 1000 - time.time() + 2)
            raise RuntimeError(f"Bybit {code}: {payload.get('retMsg')}")
        except (requests.RequestException, RuntimeError) as error:
            print(f"{params.get('symbol')} {params.get('start')} {error}, waiting {delay:.0f}s", flush=True)
            if attempt == 9:
                raise
            time.sleep(delay)


def instrument(symbol):
    result = get("/v5/market/instruments-info", category="linear", symbol=symbol)
    return next((row for row in result["list"] if row["symbol"] == symbol
                 and row["settleCoin"] == "USDT" and row["contractType"] == "LinearPerpetual"), None)


def prepare(symbol, meta):
    dest = ROOT / "history" / symbol
    manifest = dest / "history.json"
    if manifest.exists():
        return
    pages = ROOT / "pages" / symbol
    pages.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    launch = int(meta.get("launchTime") or 0)
    delivery = int(meta.get("deliveryTime") or 0)
    left = max(LEFT, launch // MINUTE * MINUTE)
    right = min(RIGHT, (delivery + MINUTE - 1) // MINUTE * MINUTE) if delivery else RIGHT
    if left >= right or right <= epoch_ms(START):
        raise ValueError("No listing overlap with the requested test window")
    span = 1000 * MINUTE
    bounds = range(left, right, span)
    count = (right - left + span - 1) // span
    for index, start in enumerate(bounds, 1):
        page = pages / f"{start}.csv.gz"
        if page.exists():
            continue
        end = min(right, start + span)
        result = get("/v5/market/kline", category="linear", symbol=symbol,
                     interval="1", start=start, end=end-1, limit=1000)
        if result.get("symbol") != symbol or result.get("category") != "linear":
            raise ValueError("Kline identity mismatch")
        bars = [parse_rest_kline(row) for row in reversed(result["list"])]
        stamps = [bar.start_ms for bar in bars]
        if stamps != sorted(set(stamps)) or any(not start <= stamp < end or stamp % MINUTE for stamp in stamps):
            raise ValueError("Invalid page timestamp or duplication")
        temp = page.with_suffix(".tmp")
        with gzip.open(temp, "wt", encoding="ascii", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerows((bar.start_ms // 1000, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.turnover) for bar in bars)
        os.replace(temp, page)
        if index % 100 == 0 or index == count:
            print(f"{symbol} pages {index}/{count}", flush=True)

    alias = "P3_" + symbol
    target = dest / f"{alias}.history.csv"
    digest = hashlib.sha256()
    observed = warmup = 0
    first = last = None
    with target.with_suffix(".tmp").open("wb") as stream:
        for start in bounds:
            with gzip.open(pages / f"{start}.csv.gz", "rb") as page:
                for line in page:
                    stamp = int(line.split(b",", 1)[0]) * 1000
                    if last is not None and stamp <= last:
                        raise ValueError("Non-increasing assembled history")
                    first = stamp if first is None else first
                    last = stamp
                    observed += 1
                    warmup += stamp < epoch_ms(START)
                    digest.update(line)
                    stream.write(line)
    if observed == warmup:
        raise ValueError("No in-period candles")
    os.replace(target.with_suffix(".tmp"), target)
    lot = meta["lotSizeFilter"]
    missing = (RIGHT - LEFT) // MINUTE - observed
    info = dict(status="partial" if missing else "ready", native_symbol=alias, base=meta["baseCoin"], quote="USDT",
                contract_type=meta["contractType"], settle_coin=meta["settleCoin"], instrument_status=meta["status"],
                tick_size=meta["priceFilter"]["tickSize"], quantity_step=lot["qtyStep"], minimum_quantity=lot["minOrderQty"],
                min_order_value=lot.get("minNotionalValue"), max_quantity=lot.get("maxOrderQty") or lot.get("maxLimitOrderQty"),
                first_ms=first, last_ms=last, observed_minutes=observed, missing_minutes=missing,
                requested_period_observations=observed-warmup, warmup_observations=warmup, history_sha256=digest.hexdigest(),
                launch_time_ms=launch, delivery_time_ms=delivery)
    atomic_write_json(manifest, dict(format="po3_bybit_history_v1", source=API, product="linear", quote="USDT",
                      start=str(START), end_exclusive=str(END), warmup_days=WARMUP, volume_unit="base_coin",
                      symbols={symbol: info}, theme=None, taxonomy=None, missing_or_ambiguous_symbols=[],
                      universe_note="Bybit public one-minute candles and instrument metadata at collection. Missing minutes retained."))
    print(f"{symbol} {info['status']} {observed} candles, {missing} missing", flush=True)


def main():
    mapping = json.loads((ROOT / "mapping.json").read_text())
    original = json.loads((ROOT.parent / "year_dec_2025_2026/history/history.json").read_text())
    status = {}
    progress = ROOT / "resume_status.json"
    for spot in original["symbols"]:
        symbol = mapping.get(spot, spot)
        out = ROOT / "study" / symbol
        try:
            if not (out / "performance.json").exists():
                meta = instrument(symbol)
                if meta is None:
                    for alt in ("1000" + spot, spot.removesuffix("USDT") + "1000USDT"):
                        meta = instrument(alt)
                        if meta:
                            symbol = alt
                            out = ROOT / "study" / symbol
                            break
                if meta is None:
                    raise ValueError("No matching Bybit USDT perpetual")
                prepare(symbol, meta)
                subprocess.run([sys.executable, "-m", "bybit_spot.backtest", "run",
                    "--history", str(ROOT / "history" / symbol), "--output", str(out), "--period", "M15",
                    "--side", "both", "--parameters", str(ROOT / "parameters.json"), "--variants", "combined_hard",
                    "--train-days", "0", "--test-days", "0", "--fee-bps", "0", "--slippage-bps", "0", "--allow-partial"], check=True)
            report = json.loads((out / "performance.json").read_text())
            result, = report["comparison"]
            history = report["experiment"]["history"]["symbols"][symbol]
            status[spot] = {"contract":symbol, "status":history["status"], "history":history, "metrics":result}
            print(f"{spot} {symbol} tested {result['trades']} trades", flush=True)
        except (ValueError, KeyError) as error:
            status[spot] = {"contract":symbol, "status":"unavailable", "reason":str(error)}
            print(f"{spot} {symbol} unavailable: {error}", flush=True)
        except (RuntimeError, requests.RequestException, subprocess.CalledProcessError) as error:
            status[spot] = {"contract":symbol, "status":"retry_required", "reason":str(error)}
            print(f"{spot} {symbol} retry required: {error}", flush=True)
        atomic_write_json(progress, status)
    print("Queue finished", flush=True)


if __name__ == "__main__":
    main()
