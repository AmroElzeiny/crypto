"""Cost-adjusted PO3 research metrics and a self-contained performance PDF."""

from __future__ import annotations

import csv
import json
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from ..io import atomic_write_json


@dataclass(frozen=True)
class Trade:
    symbol: str
    opened: int
    closed: int
    opportunity: str
    gross: float
    cost: float
    side: str = "long"

    @property
    def net(self) -> float:
        return self.gross - self.cost


def _trace(path: Path) -> tuple[set[str], set[str], dict[str, str]]:
    eligible, rejected, orders = set(), set(), {}
    if path.exists():
        with path.open(newline="", encoding="ascii") as stream:
            for action, opportunity, order, *_ in csv.reader(stream):
                if action == "order":
                    orders[order] = opportunity
                elif action == "volume_rejected":
                    rejected.add(opportunity)
                elif action == "eligible":
                    eligible.add(opportunity)
    return eligible, rejected - eligible, orders


def trade_outcomes(
    deals: Path, orders: dict[str, str], fee_bps: float, slippage_bps: float
) -> tuple[list[Trade], list[tuple[int, float]], int]:
    grouped = defaultdict(list)
    cashflows = []
    with deals.open(newline="", encoding="ascii") as stream:
        for item in csv.DictReader(stream):
            number = lambda key: float(item[key])
            quantity, price = number("quantity"), number("price")
            gross = number("profit") + number("swap")
            # Use explicit native amounts when present. The configured
            # per-side fee is the fallback for a commission-free tester feed.
            posted_cost = -(number("commission") + number("fee"))
            cost = (posted_cost if posted_cost else quantity * price * fee_bps / 10_000)
            cost += quantity * price * slippage_bps / 10_000
            epoch = int(item["time"])
            grouped[item["position"]].append((epoch, item, gross, cost))
            cashflows.append((epoch, gross - cost))
    trades, unclosed = [], 0
    for rows in grouped.values():
        ordered = sorted(rows, key=lambda row: row[0])
        first, last = ordered[0], ordered[-1]
        entry_type = first[1]["type"]
        exit_type = {"DEAL_TYPE_BUY": "DEAL_TYPE_SELL", "DEAL_TYPE_SELL": "DEAL_TYPE_BUY"}.get(entry_type)
        if first[1]["entry"] != "DEAL_ENTRY_IN" or exit_type is None:
            unclosed += 1
            continue
        opened, closed = [], []
        valid = True
        for _, item, _, _ in ordered:
            if item["entry"] == "DEAL_ENTRY_IN" and item["type"] == entry_type:
                opened.append(float(item["quantity"]))
            elif item["entry"] in ("DEAL_ENTRY_OUT", "DEAL_ENTRY_OUT_BY") and item["type"] == exit_type:
                closed.append(float(item["quantity"]))
            else:
                valid = False
                break
        if not valid or not closed or not math.isclose(math.fsum(opened), math.fsum(closed), rel_tol=1e-8, abs_tol=1e-10):
            unclosed += 1
            continue
        side = "long" if entry_type == "DEAL_TYPE_BUY" else "short"
        trades.append(Trade(first[1]["symbol"], first[0], last[0], orders.get(first[1]["order"], ""),
                            math.fsum(row[2] for row in rows), math.fsum(row[3] for row in rows), side))
    return sorted(trades, key=lambda trade: trade.closed), cashflows, unclosed


def metrics(
    trades: list[Trade], events: list[tuple[int, float]], deposit: float, start: date, end: date
) -> dict[str, float | int | None]:
    win = math.fsum(max(0.0, trade.net) for trade in trades)
    loss = math.fsum(max(0.0, -trade.net) for trade in trades)
    equity, peak, drawdown = deposit, deposit, 0.0
    by_timestamp, returns_by_date = defaultdict(float), defaultdict(float)
    for stamp, pnl in events:
        by_timestamp[stamp] += pnl
    for stamp, pnl in sorted(by_timestamp.items()):
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        returns_by_date[datetime.fromtimestamp(stamp, UTC).date()] += pnl / deposit
    days = max(1, (end - start).days)
    # End-of-test liquidation, if posted at the exclusive boundary, belongs
    # to the final trading day of the period.
    returns_by_date[end - timedelta(days=1)] += returns_by_date.pop(end, 0.0)
    returns = [returns_by_date[start + timedelta(days=i)] for i in range(days)]
    mean = statistics.fmean(returns)
    std = statistics.stdev(returns) if days > 1 else 0.0
    downside = math.sqrt(statistics.fmean(min(0.0, item) ** 2 for item in returns))
    longs = [trade for trade in trades if trade.side == "long"]
    shorts = [trade for trade in trades if trade.side == "short"]
    return {
        "trades": len(trades), "trades_per_week": len(trades) * 7 / days,
        "long_trades": len(longs), "long_net": math.fsum(trade.net for trade in longs),
        "short_trades": len(shorts), "short_net": math.fsum(trade.net for trade in shorts),
        "net": equity - deposit, "costs_closed_trades": math.fsum(trade.cost for trade in trades),
        "net_return_percent": 100 * (equity - deposit) / deposit,
        "profit_factor": win / loss if loss else None,
        "expectancy": (win - loss) / len(trades) if trades else None,
        "max_drawdown_percent": 100 * drawdown,
        "sharpe": math.sqrt(365) * mean / std if std else None,
        "sortino": math.sqrt(365) * mean / downside if downside else None,
    }


def _regimes(history: Path, native: str) -> dict[date, str]:
    file = history / f"{native}.history.csv"
    if not file.exists():
        return {}
    closes: dict[date, float] = {}
    minute_counts: dict[date, int] = defaultdict(int)
    with file.open(newline="", encoding="ascii") as stream:
        for row in csv.reader(stream):
            day = datetime.fromtimestamp(int(row[0]), UTC).date()
            closes[day] = float(row[4])
            minute_counts[day] += 1
    regimes = {}
    for day in closes:
        previous = closes.get(day - timedelta(days=1))
        earlier = closes.get(day - timedelta(days=8))
        if previous is not None and earlier and all(minute_counts[day - timedelta(days=i)] == 1440 for i in range(1, 9)):
            change = previous / earlier - 1
            regimes[day] = "Uptrend" if change > 0.02 else "Downtrend" if change < -0.02 else "Sideways"
    return regimes


def _collected(path: Path, manifest: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    complete, incomplete = [], []
    sources: dict[str, dict[date, str]] = {}
    for run in manifest["runs"]:
        deals = path / f'{run["id"]}.deals.csv'
        if run["status"] != "completed" or not deals.exists():
            incomplete.append(run)
            continue
        eligible, rejected, orders = _trace(path / f'{run["id"]}.trace.csv')
        trades, events, unclosed = trade_outcomes(deals, orders, manifest["fee_bps_per_side"], manifest["slippage_bps_per_side"])
        start, end = date.fromisoformat(run["start"]), date.fromisoformat(run["end_exclusive"])
        native = manifest["history"]["symbols"][run["symbol"]]["native_symbol"]
        if native not in sources:
            sources[native] = _regimes(Path(manifest["source_history"]), native)
        regimes = defaultdict(list)
        for trade in trades:
            day = datetime.fromtimestamp(trade.opened, UTC).date()
            regimes[sources[native].get(day, "Unknown")].append(trade)
        complete.append({
            **run, "metrics": metrics(trades, events, manifest["deposit_per_symbol"], start, end),
            "rejected": rejected, "eligible": eligible, "trades": trades, "cashflows": events,
            "unclosed_positions": unclosed, "regimes": dict(regimes)
        })
    return complete, incomplete


def summarize(results: list[dict[str, Any]], deposit: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_experiment = defaultdict(list)
    baseline = {}
    for row in results:
        by_experiment[row["variant"], row["segment"]].append(row)
        if row["variant"] == "original":
            baseline[row["symbol"], row["segment"]] = {
                trade.opportunity for trade in row["trades"] if trade.opportunity and trade.net > 0
            }
    summary = []
    for (variant, segment), rows in by_experiment.items():
        start, end = date.fromisoformat(rows[0]["start"]), date.fromisoformat(rows[0]["end_exclusive"])
        pooled = metrics([trade for row in rows for trade in row["trades"]],
                         [event for row in rows for event in row["cashflows"]], deposit * len(rows), start, end)
        rejected = sum(len(row["rejected"]) for row in rows)
        profitable_matches = 0
        paired = 0
        for row in rows:
            key = row["symbol"], segment
            if key in baseline:
                paired += len(row["rejected"])
                profitable_matches += len(row["rejected"] & baseline[key])
        summary.append({
            "variant": variant, "segment": segment, "symbol_count": len(rows),
            "rejected": rejected, "baseline_winner_matches": profitable_matches,
            "false_rejection_percent": 100 * profitable_matches / paired if paired else None,
            "positive_symbols": sum(row["metrics"]["net"] > 0 for row in rows),
            "worst_symbol_return_percent": min(row["metrics"]["net_return_percent"] for row in rows),
            **pooled,
        })
    folds = []
    for segment in sorted({item["segment"] for item in summary if item["segment"].startswith("train_")}):
        test = segment.replace("train_", "oos_")
        candidates = [item for item in summary if item["segment"] == segment and item["trades"] >= 5 and item["sharpe"] is not None]
        if not candidates:
            folds.append({"train": segment, "test": test, "selected": None})
            continue
        # Favor train-only breadth and downside robustness before pooled Sharpe.
        winner = max(candidates, key=lambda row: (row["symbol_count"], row["positive_symbols"],
                                                    row["worst_symbol_return_percent"], row["sharpe"],
                                                    -row["max_drawdown_percent"]))
        held_out = next((row for row in summary if row["segment"] == test and row["variant"] == winner["variant"]), None)
        folds.append({"train": segment, "test": test, "selected": winner["variant"], "results": held_out})
    return summary, folds


def _num(value: float | int | None, digits: int = 2) -> str:
    return "N/A" if value is None else f"{value:,.{digits}f}"


def generate_report(run_file: Path, output: Path) -> Path:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import CondPageBreak, LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    manifest = json.loads(run_file.read_text(encoding="utf-8-sig"))
    if manifest.get("format") != "po3_bybit_replay_v1":
        raise ValueError("unsupported experiment manifest")
    results, incomplete = _collected(run_file.parent, manifest)
    comparison, folds = summarize(results, manifest["deposit_per_symbol"])
    dataset = manifest["history"]
    output.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(output.with_suffix(".json"), {
        "experiment": manifest, "comparison": comparison, "walk_forward": folds,
        "by_symbol": [{key: row[key] for key in ("symbol", "variant", "segment", "metrics", "unclosed_positions")} for row in results],
    })
    styles = getSampleStyleSheet()
    styles["Title"].alignment = TA_LEFT
    styles["Title"].textColor = colors.HexColor("#122846")
    styles["Heading2"].textColor = colors.HexColor("#174D61")
    cell = ParagraphStyle("Cell", parent=styles["BodyText"], fontSize=8, leading=10, spaceAfter=0)
    head = ParagraphStyle("CellHeader", parent=cell, textColor=colors.white, fontName="Helvetica-Bold")
    story = []

    def paragraph(value: str, style: str = "BodyText") -> None:
        if style == "Heading2":
            story.append(CondPageBreak(68))
        story.append(Paragraph(escape(value), styles[style]))

    def table(headers: list[str], rows: list[list[Any]], widths: list[int]) -> None:
        if not rows:
            paragraph("No completed results for this section.")
            return
        contents = [[Paragraph(escape(str(item)), head) for item in headers]]
        contents += [[Paragraph(escape(str(item)), cell) for item in row] for row in rows]
        grid = LongTable(contents, colWidths=widths, repeatRows=1, hAlign="LEFT", splitByRow=True)
        grid.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#174D61")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#EDF4F7")]),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
            ("TOPPADDING", (0, 0), (-1, -1), 4.5),
            ("LINEBELOW", (0, -1), (-1, -1), 0.5, colors.HexColor("#A9BAC3")),
        ]))
        story.extend((grid, Spacer(1, 10)))

    paragraph("PO3 backtest performance", "Title")
    paragraph(f"Bybit {dataset['product']} | {dataset['quote']} | {manifest.get('period', 'Unspecified timeframe')} | "
              f"{dataset['start']} to {dataset['end_exclusive']} (UTC, end exclusive)")
    if "side" in manifest:
        paragraph(f"Trade direction: {manifest['side']}")
    paragraph(f"{len(results)} completed tests, {len(incomplete)} incomplete attempts | "
              f"{manifest['fee_bps_per_side']} bps fee and {manifest['slippage_bps_per_side']} bps slippage per side | "
              f"{_num(manifest['deposit_per_symbol'])} starting capital per symbol")
    if manifest.get("replay_error"):
        paragraph("Replay incomplete. " + manifest["replay_error"])
    if not results:
        paragraph("No trading performance was measured. Import coverage is reported below.")
    paragraph("Configuration comparison", "Heading2")
    def window_order(row: dict[str, Any]) -> tuple[int, bool]:
        window = row["segment"]
        return (0, False) if window == "all" else (int(window.split("_", 1)[1]), window.startswith("oos"))

    ordered_comparison = sorted(comparison, key=window_order)
    table(["Variant", "Window", "Coins", "Trades", "Trades/wk", "Net P&L", "PF", "Expectancy",
           "Drawdown %", "Sharpe", "Sortino", "Rejected", "Winner matches %"],
          [[row["variant"].replace("_", " "), row["segment"], row["symbol_count"], row["trades"],
            _num(row["trades_per_week"]), _num(row["net"]), _num(row["profit_factor"]), _num(row["expectancy"]),
            _num(row["max_drawdown_percent"]), _num(row["sharpe"]), _num(row["sortino"]), row["rejected"],
            _num(row["false_rejection_percent"])] for row in ordered_comparison],
          [125, 45, 37, 39, 56, 61, 35, 63, 63, 42, 44, 51, 72])
    paragraph("Walk-forward selection", "Heading2")
    table(["Train", "Out of sample", "Selected using train", "Test trades", "Test net", "Test drawdown %"],
          [[fold["train"], fold["test"], (fold["selected"] or "Insufficient train trades").replace("_", " "),
            (fold.get("results") or {}).get("trades", "N/A"), _num((fold.get("results") or {}).get("net")),
            _num((fold.get("results") or {}).get("max_drawdown_percent"))] for fold in folds],
          [85, 100, 220, 100, 105, 90])
    paragraph("By coin and configuration", "Heading2")
    table(["Coin", "Variant", "Window", "Trades", "Net P&L", "Costs", "Return %", "DD %", "Unclosed"],
          [[row["symbol"], row["variant"].replace("_", " "), row["segment"], row["metrics"]["trades"],
            _num(row["metrics"]["net"]), _num(row["metrics"]["costs_closed_trades"]),
            _num(row["metrics"]["net_return_percent"]), _num(row["metrics"]["max_drawdown_percent"]),
            row["unclosed_positions"]] for row in results],
          [83, 171, 75, 58, 68, 61, 58, 58, 54])
    if dataset["product"] == "linear":
        paragraph("Profit and loss by trade direction", "Heading2")
        table(["Coin", "Variant", "Window", "Long trades", "Long net P&L", "Short trades", "Short net P&L"],
              [[row["symbol"], row["variant"].replace("_", " "), row["segment"], row["metrics"]["long_trades"],
                _num(row["metrics"]["long_net"]), row["metrics"]["short_trades"], _num(row["metrics"]["short_net"])]
               for row in results], [90, 150, 70, 75, 105, 75, 105])
    paragraph("Market regimes", "Heading2")
    table(["Coin", "Variant", "Window", "Regime at entry", "Trades", "Net closed P&L"],
          [[row["symbol"], row["variant"].replace("_", " "), row["segment"], regime, len(trades),
            _num(math.fsum(trade.net for trade in trades))]
           for row in results for regime, trades in sorted(row["regimes"].items())],
          [95, 205, 85, 143, 72, 100])
    paragraph("Data coverage and reproducibility", "Heading2")
    paragraph(dataset["universe_note"])
    if dataset.get("taxonomy"):
        taxonomy = dataset["taxonomy"]
        paragraph(f"Theme {dataset['theme']} | taxonomy date {taxonomy['as_of']} | {taxonomy['source']}")
    if dataset["missing_or_ambiguous_symbols"]:
        paragraph("Missing or ambiguous instruments: " + ", ".join(dataset["missing_or_ambiguous_symbols"]))
    if manifest.get("excluded_unsupported_contracts"):
        paragraph("Unsupported or unverified contracts: " + ", ".join(manifest["excluded_unsupported_contracts"]))
    table(["Instrument", "Status", "Observed minutes", "Missing minutes", "Warmup minutes", "Import issue"],
          [[coin, row["status"], row.get("observed_minutes", "N/A"), row.get("missing_minutes", "N/A"),
            row.get("warmup_observations", "N/A"), row.get("reason", "")]
           for coin, row in dataset["symbols"].items()], [100, 84, 105, 100, 108, 200])
    paragraph("Methodology and limits", "Heading2")
    paragraph(manifest["model"])
    paragraph("Entries use the next observed M1 open after a closed signal. Position sizing respects modeled quote balance and risk. "
              "The stop takes priority when the stop and target both trade within an M1 candle. "
              "Positions remaining at the window boundary are marked out at the last available close.")
    paragraph("Fees and slippage are charged per fill using simulated notional. No order book, queue position, network latency or account restrictions are modeled.")
    paragraph("The comparison replays the repository's PO3/FVG price-sequence rules. Results do not cover the production scanner's "
              "other setup families, AI approvals, live order routing or full execution and risk policies.")
    paragraph("Maximum drawdown uses realized cash flows. Daily Sharpe and Sortino use fixed starting capital, "
              "zero risk-free return and 365-day annualization. Profit factor is unavailable when there are no losing closed trades.")
    paragraph("The false-rejection proxy is the share of unique covered volume rejects matching a profitable original-strategy trade "
              "by symbol, direction, branch, FVG, sweep and displacement. It cannot measure profitable opportunities the original never traded.")
    paragraph("Regime uses the preceding seven completed UTC daily closes. Moves above +2% are uptrend, below -2% downtrend, and the rest sideways.")
    paragraph("Walk-forward selection requires at least five training trades. It ranks candidates on symbol coverage, profitable-symbol "
              "breadth and the weakest symbol return before pooled Sharpe and drawdown. It uses training data only.")
    paragraph("Parameters by variant", "Heading2")
    table(["Variant", "Volume input overrides"], [
        [variant.replace("_", " "), ", ".join(f"{key}={value}" for key, value in setting.items()) or "Volume disabled"]
        for variant, setting in manifest["configurations"].items()
    ], [180, 520])
    if manifest["base_inputs"]:
        paragraph("Common Strategy Tester inputs: " + json.dumps(manifest["base_inputs"], sort_keys=True))

    def footer(canvas, document) -> None:
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#506778"))
        canvas.drawString(40, 20, "PO3 research  /  Bybit historical data")
        canvas.drawRightString(document.pagesize[0] - 40, 20, str(document.page))

    document = SimpleDocTemplate(str(output), pagesize=landscape(A4), leftMargin=40, rightMargin=40,
                                 topMargin=34, bottomMargin=36, title="PO3 backtest performance")
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return output
