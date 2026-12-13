"""Verified historical execution, mark and funding inputs for offline research."""

from __future__ import annotations

import json
import argparse
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import numpy as np
import requests

from ..io import atomic_write_json
from .robust_config import file_hash


class PublicData:
    def __init__(self, destination: Path):
        self.destination = destination
        self.session = requests.Session()
        self.next_request = 0.0

    def get(self, endpoint: str, **params):
        for attempt in range(8):
            time.sleep(max(0, self.next_request - time.monotonic()))
            delay = min(300, 10 * 2 ** attempt)
            try:
                response = self.session.get("https://api.bybit.com" + endpoint, params=params, timeout=30)
                self.next_request = time.monotonic() + 1
                if response.status_code == 403:
                    delay = 610
                response.raise_for_status()
                body = response.json()
                if body.get("retCode") == 0:
                    return body["result"]
                if body.get("retCode") not in (10000, 10006, 10016, 10429):
                    raise ValueError(f"Bybit response {body}")
                reset = float(response.headers.get("X-Bapi-Limit-Reset-Timestamp", 0)) / 1000
                delay = max(delay, reset - time.time() + 2)
            except requests.RequestException:
                if attempt == 7:
                    raise
            if attempt == 7:
                raise RuntimeError(f"Public data retries exhausted for {endpoint}")
            print(f"Waiting {delay:.0f}s before retrying {params.get('symbol')}", flush=True)
            time.sleep(delay)

    def marks(self, symbol: str, start: int, end: int) -> Path:
        folder = self.destination / symbol / "mark_pages"
        folder.mkdir(parents=True, exist_ok=True)
        collected = []
        for left in range(start, end, 1000 * 60):
            right = min(end, left + 1000 * 60)
            page = folder / f"{left}.json"
            if page.exists():
                body = json.loads(page.read_text())
            else:
                body = self.get("/v5/market/mark-price-kline", category="linear", symbol=symbol,
                                interval="1", start=left * 1000, end=right * 1000 - 1, limit=1000)
                if body.get("symbol") != symbol or body.get("category") != "linear":
                    raise ValueError("mark identity mismatch")
                atomic_write_json(page, body)
            if body.get("symbol") != symbol or body.get("category") != "linear":
                raise ValueError("cached mark identity mismatch")
            rows = sorted(body["list"], key=lambda row: int(row[0]))
            stamps = [int(row[0]) // 1000 for row in rows]
            if stamps != list(range(left, right, 60)):
                raise ValueError(f"{symbol} missing mark minutes in {left}..{right}")
            prices = np.asarray([[float(value) for value in row[1:5]] for row in rows])
            if not np.all(np.isfinite(prices)) or np.any(prices <= 0):
                raise ValueError("invalid mark prices")
            if np.any(prices[:, 2] > np.minimum(prices[:, 0], prices[:, 3])) or np.any(
                prices[:, 1] < np.maximum(prices[:, 0], prices[:, 3])
            ):
                raise ValueError("invalid mark OHLC")
            collected.append(prices)
            if len(collected) % 100 == 0:
                print(symbol, "mark pages", len(collected), flush=True)
        target = self.destination / symbol / "marks.npy"
        with target.with_suffix(".tmp").open("wb") as stream:
            np.save(stream, np.concatenate(collected))
        target.with_suffix(".tmp").replace(target)
        atomic_write_json(target.with_suffix(".json"), {
            "symbol": symbol, "category": "linear", "start": start, "end_exclusive": end,
            "interval_seconds": 60, "sha256": file_hash(target), "rows": (end-start)//60,
        })
        return target


def load_marks(path: Path, start: int, end: int):
    info = json.loads(path.with_suffix(".json").read_text())
    if info["sha256"] != file_hash(path) or info["start"] > start or info["end_exclusive"] < end:
        raise ValueError("mark dataset fingerprint or coverage mismatch")
    values = np.load(path, mmap_mode="r")
    offset = (start - info["start"]) // 60
    result = values[offset:offset+(end-start)//60]
    if result.shape != ((end-start)//60, 4):
        raise ValueError("mark dataset shape mismatch")
    return result, info


def load_tiers(path: Path, require_historical: bool = True):
    body = json.loads(path.read_text())
    if require_historical and not body.get("historical"):
        raise ValueError("Dated historical risk-tier schedule required for verified liquidation research")
    if body.get("historical"):
        if not body.get("source") or not body.get("schedules"):
            raise ValueError("historical risk tiers require source attribution and effective schedules")
        rows = []
        prior_end = None
        def epoch(value):
            stamp = datetime.fromisoformat(value)
            return int((stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)).timestamp())

        for schedule in sorted(body["schedules"], key=lambda s: epoch(s["start_utc"])):
            left = epoch(schedule["start_utc"])
            right = epoch(schedule["end_exclusive_utc"])
            if left >= right or (prior_end is not None and left != prior_end):
                raise ValueError("historical tier schedule gap or overlap")
            if not schedule["tiers"]:
                raise ValueError("empty historical maintenance schedule")
            rows.extend({**row, "effective_start": left, "effective_end": right} for row in schedule["tiers"])
            prior_end = right
    else:
        rows = body["response"]["list"]
    rows = sorted((dict(row) for row in rows), key=lambda row: (
        row.get("effective_start", -1), Decimal(row["riskLimitValue"])))
    if not rows:
        raise ValueError("missing maintenance-margin tiers")
    previous = {}
    for row in rows:
        for key in ("riskLimitValue", "maintenanceMargin", "initialMargin", "maxLeverage", "mmDeduction"):
            if key not in row:
                raise ValueError(f"maintenance tier missing {key}")
        try:
            numbers = {key: Decimal(str(row[key])) for key in (
                "riskLimitValue", "maintenanceMargin", "initialMargin", "maxLeverage")}
        except InvalidOperation as exc:
            raise ValueError("invalid maintenance margin input") from exc
        if not all(value.is_finite() for value in numbers.values()):
            raise ValueError("nonfinite maintenance margin input")
        group = (row.get("effective_start"), row.get("effective_end"), row.get("symbol"))
        prior = previous.get(group)
        limit, rate = numbers["riskLimitValue"], numbers["maintenanceMargin"]
        if prior and (limit <= prior[0] or rate < prior[1]):
            raise ValueError("nonmonotonic maintenance margin schedule")
        if row["mmDeduction"] == "":
            if prior is None:
                if row.get("isLowestRisk") != 1:
                    raise ValueError("missing deduction without proven lowest risk tier")
                deduction = Decimal(0)
            else:
                deduction = prior[2]+prior[0]*(rate-prior[1])
            row["mmDeduction"] = str(deduction)
            row["mmDeductionSource"] = "derived_from_exchange_tier_formula"
            row["mmDeductionFormulaSource"] = "https://www.bybit.com/en/help-center/article/Maintenance-Margin-USDT-Contract"
        else:
            row["mmDeductionSource"] = "exchange_supplied"
        for key in ("riskLimitValue", "maintenanceMargin", "initialMargin", "maxLeverage", "mmDeduction"):
            if not np.isfinite(float(row[key])):
                raise ValueError("nonfinite maintenance margin input")
        if not (0 <= float(row["maintenanceMargin"]) <= float(row["initialMargin"]) <= 1
                and float(row["maxLeverage"]) > 0 and float(row["riskLimitValue"]) > 0
                and float(row["mmDeduction"]) >= 0):
            raise ValueError("invalid maintenance margin tier")
        previous[group] = (limit, rate, Decimal(str(row["mmDeduction"])))
    return rows, body


def collect_sources(universe_path: Path, destination: Path, start: int, end: int):
    """Sequential public collection, durable per-page and per-symbol checkpoints."""
    api = PublicData(destination)
    universe = json.loads(universe_path.read_text())
    status = {}
    for spot, item in universe.items():
        if item["status"] != "ready":
            status[spot] = {"status": "excluded_incomplete_trade_history"}
            continue
        symbol = item["contract"]
        folder = destination/symbol
        folder.mkdir(parents=True, exist_ok=True)
        try:
            funding_path = folder/"funding.json"
            if not funding_path.exists():
                events, cursor = {}, end*1000-1
                while cursor >= start*1000:
                    body = api.get("/v5/market/funding/history", category="linear", symbol=symbol,
                                   startTime=start*1000, endTime=cursor, limit=200)
                    rows = body["list"]
                    if not rows:
                        break
                    for row in rows:
                        stamp = int(row["fundingRateTimestamp"])
                        if row["symbol"] != symbol or not start*1000 <= stamp <= cursor:
                            raise ValueError("funding identity mismatch")
                        if stamp in events and events[stamp] != row:
                            raise ValueError("conflicting duplicate funding event")
                        events[stamp] = row
                    cursor = min(int(row["fundingRateTimestamp"]) for row in rows)-1
                atomic_write_json(funding_path, [events[t] for t in sorted(events)])
            tier_path = folder/"current_risk_tiers.json"
            if not tier_path.exists():
                body = api.get("/v5/market/risk-limit", category="linear", symbol=symbol)
                atomic_write_json(tier_path, {"historical": False,
                                  "retrieved_utc": datetime.now(UTC).isoformat(), "response": body})
            mark_path = folder/"marks.npy"
            if not mark_path.exists() or not mark_path.with_suffix(".json").exists():
                api.marks(symbol, start, end)
            load_marks(mark_path, start, end)
            status[spot] = {"status": "market_sources_collected", "contract": symbol,
                            "historical_margin_verified": False}
            print(symbol, "market sources collected", flush=True)
        except (ValueError, KeyError, OSError, requests.RequestException, RuntimeError) as exc:
            status[spot] = {"status": "blocked", "reason": str(exc), "contract": symbol}
            print(symbol, "collection blocked", str(exc), flush=True)
        atomic_write_json(destination/"collection_status.json", status)
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--universe", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default="2026-12-10")
    args = parser.parse_args()
    start = int(datetime.fromisoformat(args.start).replace(tzinfo=UTC).timestamp())
    end = int(datetime.fromisoformat(args.end).replace(tzinfo=UTC).timestamp())
    if start >= end or start % 60 or end % 60:
        raise ValueError("invalid collection window")
    collect_sources(args.universe, args.destination, start, end)
