import csv
import json
import math
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

import numpy as np

from bybit_spot.backtesting.report import Trade, metrics
from bybit_spot.po3_research import Position, _round_increment
from po3_fvg_replay_validator import Bar
from scan import COUNT, END, PRICE, ROOT, SOURCE, START

CAPITAL, RISK, LEVERAGE = 100_000, 1_000, 10


def run(period, datasets):
    candidates = defaultdict(list)
    for symbol in datasets:
        path = ROOT / "cache" / symbol / "signals.json"
        for stamp, key, stop, score, side in json.loads(path.read_text())[str(period)]:
            candidates[(stamp - START) // 60].append((score, key, symbol, stop, side))
    cash = peak = CAPITAL
    peak_index = -1
    max_dd, dd_start, dd_end = 0.0, -1, -1
    max_margin_ratio = max_exposure = max_positions = 0
    open_positions, seen, ledger, trade_events = {}, set(), [], []
    counts = Counter()
    end_of_day, month_end = {}, {}
    equity_csv = ROOT / f"m{period // 60}_equity.csv"

    def close(symbol, closing, stamp, reason):
        nonlocal cash
        p, opened, key, _ = open_positions.pop(symbol)
        gain = p.profit_at(closing)
        cash += gain
        trade_events.append((stamp, gain))
        ledger.append((symbol, p.side, opened, stamp, key, p.entry, p.stop, p.target, closing,
                       p.quantity, abs(p.entry - p.stop) * p.quantity, gain, reason))

    with equity_csv.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("time_utc_epoch", "equity_usdt", "realized_balance_usdt",
                         "gross_notional_usdt", "initial_margin_usdt", "positions"))
        for index in range(COUNT):
            stamp = START + index * 60
            current = {}
            for symbol, (p, opened, key, mark) in list(open_positions.items()):
                candles, _, _, _, _, _, last_index = datasets[symbol]
                ohlc = candles[index]
                if not math.isfinite(ohlc[0]):
                    continue
                current[symbol] = ohlc
                opening = float(ohlc[0])
                if index > 0 and not math.isfinite(candles[index - 1, 0]):
                    close(symbol, opening, stamp, "gap")
                    continue
                open_positions[symbol] = p, opened, key, opening

            if index in candidates:
                unrealized = math.fsum(p.profit_at(mark) for p, _, _, mark in open_positions.values())
                gross = math.fsum(p.quantity * mark for p, _, _, mark in open_positions.values())
                opening_equity = cash + unrealized
                free_margin = max(0.0, opening_equity - gross / LEVERAGE)
                # Same timestamp uses score first, then stable setup identity.
                for score, key, symbol, raw_stop, side in sorted(candidates[index], key=lambda row: (-row[0], row[1])):
                    if key in seen or symbol in open_positions:
                        continue
                    candles, tick, step, min_qty, min_value, max_qty, _ = datasets[symbol]
                    ohlc = candles[index]
                    opening = float(ohlc[0])
                    if not math.isfinite(opening):
                        continue
                    long = side == "long"
                    stop = _round_increment(raw_stop, tick, ROUND_FLOOR if long else ROUND_CEILING)
                    distance = opening - stop if long else stop - opening
                    if distance <= 0 or stop <= 0:
                        continue
                    target = _round_increment(opening + (1 if long else -1) * PRICE.target_rr * distance, tick,
                                              ROUND_CEILING if long else ROUND_FLOOR)
                    if target <= 0:
                        continue
                    wanted = RISK / distance
                    capacity = free_margin * LEVERAGE / opening
                    quantity = _round_increment(min(wanted, capacity, max_qty), step, ROUND_FLOOR)
                    if quantity < min_qty or quantity * opening < min_value:
                        counts["margin_or_minimum_rejections"] += 1
                        continue
                    if quantity * distance < 0.99 * RISK:
                        counts["sized_below_99_percent_of_risk"] += 1
                    if capacity < min(wanted, max_qty):
                        counts["margin_limited_entries"] += 1
                    if max_qty < min(wanted, capacity):
                        counts["contract_size_limited_entries"] += 1
                    position = Position(opening, stop, target, quantity, 0, side)
                    open_positions[symbol] = position, stamp, key, opening
                    current[symbol] = ohlc
                    seen.add(key)
                    free_margin -= quantity * opening / LEVERAGE
                    gross += quantity * opening
                if opening_equity > 0:
                    max_margin_ratio = max(max_margin_ratio, gross / LEVERAGE / opening_equity)
                    max_exposure = max(max_exposure, gross / opening_equity)
                max_positions = max(max_positions, len(open_positions))

            for symbol, (p, opened, key, mark) in list(open_positions.items()):
                if symbol not in current:
                    continue
                opening, high, low, closing = map(float, current[symbol])
                candle = Bar(str(stamp), opening, high, low, closing, 0.0)
                exit_price = p.protective_exit(candle)
                if exit_price is not None:
                    stopped = low <= p.stop if p.side == "long" else high >= p.stop
                    close(symbol, exit_price, stamp, "stop" if stopped else "target")
                elif index == datasets[symbol][-1]:
                    close(symbol, closing, stamp + 60, "end_of_history")
                else:
                    open_positions[symbol] = p, opened, key, closing

            equity = cash + math.fsum(p.profit_at(mark) for p, _, _, mark in open_positions.values())
            gross = math.fsum(p.quantity * mark for p, _, _, mark in open_positions.values())
            margin = gross / LEVERAGE
            if equity > 0:
                max_margin_ratio = max(max_margin_ratio, margin / equity)
                max_exposure = max(max_exposure, gross / equity)
            if margin > equity:
                counts["minute_closes_above_margin_capacity"] += 1
            if equity > peak:
                peak, peak_index = equity, index
            drawdown = (peak - equity) / peak
            if drawdown > max_dd:
                max_dd, dd_start, dd_end = drawdown, peak_index, index
            writer.writerow((stamp + 60, round(equity, 8), round(cash, 8), round(gross, 8),
                             round(margin, 8), len(open_positions)))
            if (index + 1) % 1440 == 0:
                day = datetime.fromtimestamp(stamp, UTC).date().isoformat()
                end_of_day[day] = equity
                month_end[day[:7]] = equity

    assert not open_positions
    trades = [Trade(row[0], row[2], row[3], row[4], row[11], 0, row[1]) for row in ledger]
    result = metrics(trades, trade_events, CAPITAL, date(2026, 1, 1), date(2026, 12, 10))
    assert math.isclose(cash - CAPITAL, math.fsum(row[11] for row in ledger), abs_tol=1e-6)
    assert math.isclose(result["net"], cash - CAPITAL, abs_tol=1e-6)
    actual_risks = [row[10] for row in ledger]
    assert all(0 < risk <= RISK + 1e-7 for risk in actual_risks)
    result["realized_drawdown_percent"] = result.pop("max_drawdown_percent")
    result.update(final_equity=cash, max_equity_drawdown_percent=100 * max_dd,
                  drawdown_peak_utc=datetime.fromtimestamp(START + (dd_start + 1) * 60, UTC).isoformat(),
                  drawdown_trough_utc=datetime.fromtimestamp(START + (dd_end + 1) * 60, UTC).isoformat(),
                  max_positions=max_positions, max_effective_leverage=max_exposure,
                  max_margin_percent=100 * max_margin_ratio, wins=sum(t.net > 0 for t in trades),
                  losses=sum(t.net < 0 for t in trades), average_stop_risk=float(np.mean(actual_risks)),
                  counters=dict(counts), month_end_equity=month_end)
    with (ROOT / f"m{period // 60}_trades.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("contract", "side", "opened_epoch", "closed_epoch", "setup", "entry", "stop",
                         "target", "exit", "quantity", "stop_risk_usdt", "pnl_usdt", "exit_reason"))
        writer.writerows(ledger)
    return result


if __name__ == "__main__":
    universe = json.loads((SOURCE / "resume_status.json").read_text())
    datasets = {}
    for value in universe.values():
        if value["status"] not in ("ready", "partial"):
            continue
        symbol, info = value["contract"], value["history"]
        data = np.load(ROOT / "cache" / symbol / "minute.npy", mmap_mode="r")
        tick, step = Decimal(info["tick_size"]), Decimal(info["quantity_step"])
        datasets[symbol] = (
            data, tick, step, float(info["minimum_quantity"]), float(info.get("min_order_value") or 0),
            float(info.get("max_quantity") or float("inf")), int(np.flatnonzero(np.isfinite(data[:, 0]))[-1]),
        )
    assert len(datasets) == 38
    summary = {"capital_usdt": CAPITAL, "fixed_stop_risk_usdt": RISK, "margin_leverage": LEVERAGE,
               "period_utc": ["2026-01-01", "2026-12-10 exclusive"], "sweep_rvol": 2.0,
               "reaction_rvol": 1.3, "displacement_rvol": 1.5, "symbols": len(datasets),
               "coverage": "37 full, DEGEN partial, DOGS unavailable",
               "costs": "No commissions, slippage, funding or exchange liquidation model",
               "equity": "One shared balance plus open PnL at last traded one-minute close",
               "results": {}}
    previous_summary = ROOT / "summary.json"
    if previous_summary.exists():
        summary["results"].update(json.loads(previous_summary.read_text())["results"])
    for period in (3600, 86400):
        key = f"M{period // 60}"
        result = run(period, datasets)
        summary["results"][key] = result
        print(key, json.dumps(result), flush=True)
    (ROOT / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
