"""Shared, cost-aware linear-perpetual account replay with fail-closed data gates."""

from __future__ import annotations

import csv
import gzip
import json
import math
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

import numpy as np

from ..io import atomic_write_json
from ..po3_research import _round_increment
from .robust_config import ResearchConfig, code_identity, file_hash, fingerprint, write_compressed_json, save_code_snapshot

_CLUSTER_CACHE = {}


@dataclass
class Asset:
    symbol: str
    start: int
    trade: np.ndarray
    mark: np.ndarray
    funding: dict[int, float]
    tick: Decimal
    step: Decimal
    minimum_quantity: float
    minimum_value: float
    maximum_quantity: float
    tiers: list[dict]
    provenance: dict
    historical_tiers: bool

    def row(self, stamp: int):
        i = (stamp-self.start)//60
        if stamp < self.start or i >= len(self.trade) or stamp % 60:
            raise ValueError(f"{self.symbol}: data outside coverage")
        return self.trade[i], self.mark[i]

    def tier(self, notional: float, stamp: int | None = None):
        highest = None
        for row in self.tiers:
            if "effective_start" in row and (stamp is None or not row["effective_start"] <= stamp < row["effective_end"]):
                continue
            highest = row
            if notional <= float(row["riskLimitValue"]):
                return row
        if highest is not None:
            return {**highest, "above_exchange_limit": True}
        raise ValueError("position above available risk tiers")

    def maintenance(self, quantity: float, mark: float, stamp: int | None = None):
        notional = abs(quantity)*mark
        row = self.tier(notional, stamp)
        return max(0, notional*float(row["maintenanceMargin"])-float(row["mmDeduction"]))


@dataclass
class OpenTrade:
    signal: dict
    quantity: float
    entry: float
    stop: float
    target: float
    opened: int
    entry_fee: float
    entry_slippage: float
    stop_risk: float
    funding_cost: float = 0
    mfe: float = 0
    mae: float = 0
    initial_stop: float = 0
    break_even_activated: bool = False
    trail_extreme: float | None = None
    stop_kind: str = "initial"
    stop_updates: list = field(default_factory=list)

    @property
    def sign(self):
        return 1 if self.signal["side"] == "long" else -1

    def pnl(self, mark):
        return self.quantity*self.sign*(mark-self.entry)


def trailing_atr_series(asset: Asset, period: int):
    """Wilder ATR on complete M15 trade candles; keyed by their closing timestamp."""
    result, seed, smoothed, previous = {}, [], None, None
    first = (asset.start+899)//900*900
    end = asset.start+len(asset.trade)*60
    for boundary in range(first, end-899, 900):
        block = asset.trade[(boundary-asset.start)//60:(boundary-asset.start)//60+15]
        high, low, close = float(block[:, 1].max()), float(block[:, 2].min()), float(block[-1, 3])
        tr = high-low if previous is None else max(high-low, abs(high-previous), abs(low-previous))
        previous = close
        if smoothed is None:
            seed.append(tr)
            if len(seed) == period:
                smoothed = sum(seed)/period
        else:
            smoothed = (smoothed*(period-1)+tr)/period
        if smoothed is not None:
            result[boundary+900] = smoothed
    return result


def correlation_clusters(assets: dict[str, Asset], stamp: int, config: ResearchConfig, dataset_key=None):
    """Connected components from preceding complete UTC daily returns only."""
    symbols = sorted(assets)
    if config.correlation_stress:
        return {symbol: "all" for symbol in symbols}
    boundary = stamp//86400*86400
    if dataset_key is None:
        dataset_key = tuple((s, fingerprint(a.provenance)) for s, a in sorted(assets.items()))
    identity = (dataset_key,
                boundary, config.correlation_threshold, config.correlation_days)
    if identity in _CLUSTER_CACHE:
        return _CLUSTER_CACHE[identity]
    returns = {}
    for symbol, asset in assets.items():
        closes = []
        for t in range(boundary-(config.correlation_days+1)*86400, boundary, 86400):
            i = (t+86400-60-asset.start)//60
            closes.append(float(asset.trade[i, 3]) if 0 <= i < len(asset.trade) else np.nan)
        values = np.asarray(closes)
        returns[symbol] = np.diff(np.log(values))
    parent = {s: s for s in symbols}

    def root(s):
        while parent[s] != s:
            s = parent[s]
        return s

    matrix = np.asarray(list(returns.values()))
    common = np.isfinite(matrix[0])
    aligned = np.all(np.isfinite(matrix) == common)
    sample_count = np.count_nonzero(common)
    if aligned and sample_count < min(20, config.correlation_days):
        result = dict.fromkeys(symbols, symbols[0])
        _CLUSTER_CACHE[identity] = result
        return result
    correlations, nonconstant = None, None
    if aligned and len(symbols) > 1:
        aligned_returns = matrix[:, common]
        nonconstant = np.std(aligned_returns, axis=1) > 0
        with np.errstate(divide="ignore", invalid="ignore"):
            correlations = np.corrcoef(aligned_returns)

    for i, left in enumerate(symbols):
        for j, right in enumerate(symbols[i+1:], i+1):
            if correlations is not None:
                correlation = float(correlations[i, j]) if nonconstant[i] and nonconstant[j] else 1.0
                if abs(abs(correlation)-config.correlation_threshold) > 1e-12:
                    if abs(correlation) >= config.correlation_threshold:
                        parent[root(right)] = root(left)
                    continue
            mask = np.isfinite(returns[left]) & np.isfinite(returns[right])
            # Unknown correlations are conservatively grouped together.
            if np.count_nonzero(mask) < min(20, config.correlation_days):
                parent[root(right)] = root(left)
                continue
            a, b = returns[left][mask], returns[right][mask]
            correlation = float(np.corrcoef(a, b)[0, 1]) if np.std(a) and np.std(b) else 1.0
            if abs(correlation) >= config.correlation_threshold:
                parent[root(right)] = root(left)
    result = {s: root(s) for s in symbols}
    _CLUSTER_CACHE[identity] = result
    return result


def entry_protection(signal, asset, raw_entry, config):
    sign = 1 if signal["side"] == "long" else -1
    slip = config.slippage_bps*config.cost_multiplier/10000
    opening = raw_entry*(1+sign*slip)
    stop = _round_increment(signal["stop"], asset.tick, ROUND_FLOOR if sign == 1 else ROUND_CEILING)
    distance = sign*(opening-stop)
    target = _round_increment(opening+sign*config.reward_to_risk(signal["side"])*distance, asset.tick,
                              ROUND_CEILING if sign == 1 else ROUND_FLOOR)
    return sign, opening, stop, distance, target


def trade_metrics(trades):
    gains = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
    losses = [-t["net_pnl"] for t in trades if t["net_pnl"] < 0]
    net = math.fsum(t["net_pnl"] for t in trades)
    risk_returns = [t["net_pnl"]/t["entry_stop_risk"] for t in trades]
    win_r = [r for r in risk_returns if r > 0]
    loss_r = [-r for r in risk_returns if r < 0]
    return {
        "trades": len(trades), "net_pnl": net,
        "gross_pnl": math.fsum(t["gross_pnl_before_slippage"] for t in trades),
        "profit_factor": math.fsum(gains)/math.fsum(losses) if losses else None,
        "win_rate": len(gains)/len(trades) if trades else None,
        "average_realized_rr": (math.fsum(win_r)/len(win_r))/(math.fsum(loss_r)/len(loss_r))
            if win_r and loss_r else None,
        "expectancy": net/len(trades) if trades else None,
        "expectancy_r": math.fsum(risk_returns)/len(risk_returns) if trades else None,
        "commissions": math.fsum(t["entry_commission"]+t["exit_commission"]+t["liquidation_fee"] for t in trades),
        "slippage_cost": math.fsum(t["slippage_cost"] for t in trades),
        "funding_cost": math.fsum(t["funding_cost"] for t in trades),
    }


def replay_portfolio(assets: dict[str, Asset], signals: list[dict], config: ResearchConfig,
                     start: int, end: int, output: Path, split: dict, allow_current_tiers=False, *,
                     ai_decisions=None, universe_schedule=None, risk_policy=None):
    if not assets or start >= end or start % 60 or end % 60:
        raise ValueError("invalid portfolio inputs")
    if any(not a.historical_tiers for a in assets.values()) and not allow_current_tiers:
        raise ValueError("Historical maintenance tiers unverified; verified experiment refused")
    if (config.ai_filter == "OFF") != (ai_decisions is None):
        raise ValueError("research AI mode and decision evidence disagree")
    if risk_policy not in (None, "entry_reserved", "soft_emergency", "partial", "headroom"):
        raise ValueError("unknown portfolio risk research policy")
    admission_fraction = config.open_risk_fraction * {"soft_emergency": .8, "headroom": .9}.get(risk_policy, 1)
    for asset in assets.values():
        if start < asset.start or end > asset.start+len(asset.trade)*60:
            raise ValueError("incomplete asset coverage")
        for values in (asset.trade, asset.mark):
            if values.ndim != 2 or values.shape[1] != 4 or not np.all(np.isfinite(values)) or np.any(values <= 0):
                raise ValueError("invalid/missing trade or mark data")
        if len(asset.trade) != len(asset.mark):
            raise ValueError("trade/mark alignment mismatch")
    # Strip the memmap subclass from local views. It retains the mapping while
    # avoiding a new memmap object for each one-minute row access.
    trade_data = {s: np.asarray(a.trade) for s, a in assets.items()}
    mark_data = {s: np.asarray(a.mark) for s, a in assets.items()}
    asset_starts = {s: a.start for s, a in assets.items()}
    initial_margin_rate = 1/config.max_leverage
    adjust_stops = config.break_even_r is not None or config.trailing_stop != "OFF"
    volume_config, volume_rules = config.volume()
    atr_values = {s: trailing_atr_series(a, config.trailing_atr_period) for s, a in assets.items()} if config.trailing_stop == "ATR" else {}
    identity = {"schema": 1, "code": code_identity(), "parameters": asdict(config),
                "resolved_price_inputs": asdict(config.price()),
                "resolved_volume_inputs": asdict(volume_config),
                "resolved_volume_rules": {name: asdict(rule) for name, rule in volume_rules.items()},
                "split": split,
                "start": start, "end": end, "assets": {s: a.provenance for s, a in sorted(assets.items())},
                "signals": fingerprint(signals), "ai_decisions": fingerprint(ai_decisions),
                "universe_schedule": fingerprint(universe_schedule),
                "allow_current_tiers": allow_current_tiers}
    if risk_policy is not None:
        identity["risk_policy"] = {"name": risk_policy, "admission_fraction": admission_fraction,
                                   "emergency_fraction": config.open_risk_fraction,
                                   "partial_reduction_fraction": .25 if risk_policy == "partial" else None}
    experiment_id = fingerprint(identity)
    save_code_snapshot(identity["code"], output.parent/"code_snapshots")
    if output.exists():
        existing = json.loads((output/"manifest.json").read_text())
        if existing["fingerprint"] != experiment_id:
            raise ValueError("refusing stale performance directory")
        summary_path = output/"summary.json"
        if summary_path.exists():
            saved = json.loads(summary_path.read_text())
            expected = saved.pop("summary_hash", None)
            if expected != fingerprint(saved) or saved.get("experiment") != experiment_id:
                raise ValueError("performance summary identity or content corruption")
            for name, digest in saved["artifact_hashes"].items():
                if file_hash(output/name) != digest:
                    raise ValueError("performance artifact corruption")
            return {**saved, "summary_hash": expected}
        raise ValueError("incomplete experiment directory; preserve and use a new output directory")
    output.mkdir(parents=True)
    atomic_write_json(output/"manifest.json", {"fingerprint": experiment_id, **identity})
    if universe_schedule is not None:
        atomic_write_json(output/"universe_schedule.json", universe_schedule)
    by_time = defaultdict(list)
    for signal in signals:
        if signal["symbol"] in assets and start <= signal["time"] < end:
            by_time[signal["time"]].append(signal)
    fee = config.fee_bps*config.cost_multiplier/10000
    slip = config.slippage_bps*config.cost_multiplier/10000
    cash, peak, max_dd = config.capital, config.capital, 0.0
    cash_peak, realized_dd = config.capital, 0.0
    high_water_time, recovery_seconds = start, 0
    open_trades, seen, ledger, rejected = {}, set(), [], []
    counters = Counter()
    exchange_limit_observations = set()
    max_open_risk = max_effective_leverage = max_concurrency = 0
    liquidations = 0
    daily_equity, monthly_equity = {}, {}
    clusters, last_day = {}, None
    schedules = iter(sorted((int(s), set(names)) for s, names in (universe_schedule or {}).items()))
    next_schedule = next(schedules, None)
    eligible_symbols = set(assets) if universe_schedule is None else set()
    dataset_key = tuple((s, fingerprint(a.provenance)) for s, a in sorted(assets.items()))
    equity_path = output/"equity.csv.gz"

    def marks(stamp, column):
        return {s: float(mark_data[s][(stamp-asset_starts[s])//60, column]) for s in open_trades}

    def account(prices):
        equity = cash+math.fsum(t.pnl(prices[s]) for s, t in open_trades.items())
        notionals = {s: t.quantity*prices[s] for s, t in open_trades.items()}
        risk = math.fsum(t.quantity*max(0, t.sign*(prices[s]-t.stop)) +
                        t.quantity*(prices[s]+t.stop)*fee + t.quantity*t.stop*slip
                        for s, t in open_trades.items())
        directional, clustered = defaultdict(float), defaultdict(float)
        initial = maintenance = 0.0
        for s, t in open_trades.items():
            tier = assets[s].tier(notionals[s], stamp)
            if tier.get("above_exchange_limit"):
                exchange_limit_observations.add((s, stamp))
                initial = float("inf")
            else:
                initial += notionals[s]*max(initial_margin_rate, float(tier["initialMargin"]))+notionals[s]*fee
            maintenance += max(0, notionals[s]*float(tier["maintenanceMargin"])-float(tier["mmDeduction"]))+notionals[s]*fee
            directional[t.signal["side"]] += notionals[s]
            clustered[clusters.get(s, s)] += notionals[s]
        return equity, sum(notionals.values()), risk, initial, maintenance, directional, clustered

    def exit_trade(symbol, raw_price, stamp, reason, quantity=None):
        nonlocal cash
        trade = open_trades.pop(symbol)
        if quantity is not None and quantity < trade.quantity:
            ratio = quantity/trade.quantity
            def proportional(position, amount, share):
                return replace(position, quantity=amount, entry_fee=position.entry_fee*share,
                               entry_slippage=position.entry_slippage*share, stop_risk=position.stop_risk*share,
                               funding_cost=position.funding_cost*share, mfe=position.mfe*share, mae=position.mae*share)
            remainder = float(Decimal(str(trade.quantity))-Decimal(str(quantity)))
            open_trades[symbol] = proportional(trade, remainder, 1-ratio)
            trade = proportional(trade, quantity, ratio)
        closing = raw_price*(1-trade.sign*slip)
        exit_fee = trade.quantity*closing*fee
        extra_fee = trade.quantity*closing*config.liquidation_fee_bps/10000 if reason == "liquidation" else 0
        gross = trade.pnl(closing)
        cash += gross-exit_fee-extra_fee
        net = gross-trade.entry_fee-exit_fee-extra_fee-trade.funding_cost
        ledger.append({
            **trade.signal, "experiment": experiment_id, "opened": trade.opened, "closed": stamp,
            "entry": trade.entry, "exit": closing, "stop": trade.stop, "target": trade.target,
            "initial_stop": trade.initial_stop, "exit_stop_kind": trade.stop_kind,
            "break_even_activated": trade.break_even_activated, "stop_updates": trade.stop_updates,
            "quantity": trade.quantity, "stop_distance": abs(trade.entry-trade.initial_stop),
            "stop_distance_fraction": abs(trade.entry-trade.initial_stop)/trade.entry,
            "configured_rr": config.reward_to_risk(trade.signal["side"]),
            "entry_stop_risk": trade.stop_risk, "gross_pnl": gross,
            "gross_pnl_before_slippage": gross+trade.entry_slippage+trade.quantity*abs(raw_price-closing),
            "entry_commission": trade.entry_fee, "exit_commission": exit_fee, "liquidation_fee": extra_fee,
            "slippage_cost": trade.entry_slippage+trade.quantity*abs(raw_price-closing),
            "funding_cost": trade.funding_cost, "net_pnl": net, "mfe_usdt": trade.mfe,
            "mae_usdt": trade.mae, "reason": reason,
        })

    def reject(signal, reason):
        counters[reason] += 1
        rejected.append({**signal, "experiment": experiment_id, "reason": reason})

    def budgeted_risk(mark_risk):
        if risk_policy == "entry_reserved":
            return math.fsum(t.stop_risk for t in open_trades.values())
        return mark_risk

    def breaches(state, admission=False):
        equity, gross, risk, initial, maintenance, directional, clustered = state
        cap = admission_fraction if admission else config.open_risk_fraction
        return (equity <= 0 or budgeted_risk(risk) > equity*cap+1e-6 or
                gross > equity*config.max_leverage+1e-6 or initial > equity+1e-6 or
                max(directional.values(), default=0) > equity*config.directional_leverage+1e-6 or
                max(clustered.values(), default=0) > equity*config.cluster_leverage+1e-6 or
                len(open_trades) > config.max_positions)

    def reduce_risk(prices, column, closing_time, state):
        while open_trades and breaches(state):
            symbol = max(open_trades, key=lambda s: open_trades[s].quantity*prices[s])
            raw = float(trade_data[symbol][(stamp-asset_starts[symbol])//60, column])
            reason, cut = "portfolio_risk_reduction", None
            if risk_policy == "partial":
                trade, asset = open_trades[symbol], assets[symbol]
                cut = _round_increment(max(.25*trade.quantity, asset.minimum_quantity, asset.minimum_value/raw),
                                       asset.step, ROUND_CEILING)
                if (trade.quantity-cut >= asset.minimum_quantity and
                        (trade.quantity-cut)*raw >= asset.minimum_value):
                    reason = "portfolio_partial_risk_reduction"
                else:
                    cut = None
            exit_trade(symbol, raw, closing_time, reason, cut)
            counters[reason] += 1
            prices = marks(stamp, column)
            state = account(prices)
        return state

    def observe(state):
        nonlocal max_open_risk, max_effective_leverage, max_concurrency
        equity, gross, risk, _, _, _, _ = state
        max_open_risk = max(max_open_risk, risk/equity if equity > 0 else 0)
        max_effective_leverage = max(max_effective_leverage, gross/equity if equity > 0 else 0)
        max_concurrency = max(max_concurrency, len(open_trades))

    def observe_equity(stamp, equity):
        nonlocal peak, max_dd, cash_peak, realized_dd, high_water_time, recovery_seconds
        if equity >= peak:
            if high_water_time < stamp-60:
                recovery_seconds = max(recovery_seconds, stamp-high_water_time)
            high_water_time = stamp
        peak = max(peak, equity)
        cash_peak = max(cash_peak, cash)
        max_dd = max(max_dd, (peak-equity)/peak)
        realized_dd = max(realized_dd, (cash_peak-cash)/cash_peak)

    with gzip.open(equity_path, "wt", newline="", compresslevel=4) as stream:
        writer = csv.writer(stream)
        writer.writerow(("time", "equity", "cash", "open_pnl", "stop_risk", "effective_leverage",
                         "initial_margin", "maintenance_margin", "positions", "cumulative_funding"))
        cumulative_funding = 0.0
        flat_state, flat_fields = None, ""
        for stamp in range(start, end, 60):
            if next_schedule is not None and stamp >= next_schedule[0]:
                eligible_symbols = next_schedule[1]
                next_schedule = next(schedules, None)
            if not open_trades and stamp not in by_time:
                # Identical mark/cash state until the next opportunity. Keep every minute in the export.
                equity_key = (cash, cumulative_funding)
                if equity_key != flat_state:
                    flat_state = equity_key
                    flat_fields = f",{cash},{cash},0.0,0.0,0.0,0.0,0.0,0,{cumulative_funding}\r\n"
                if cash >= peak:
                    observe_equity(stamp+60, cash)
                stream.write(f"{stamp+60}{flat_fields}")
                if (stamp+60) % 86400 == 0 or stamp+60 == end:
                    day_key = datetime.fromtimestamp(stamp, UTC).date().isoformat()
                    daily_equity[day_key] = cash
                    monthly_equity[day_key[:7]] = cash
                continue
            day = stamp//86400
            if day != last_day:
                clusters = correlation_clusters(assets, stamp, config, dataset_key)
                last_day = day
            # Funding at the boundary belongs to positions held before new entries.
            prices = marks(stamp, 0)
            for symbol, trade in open_trades.items():
                rate = assets[symbol].funding.get(stamp)
                if rate is not None:
                    charge = trade.sign*trade.quantity*prices[symbol]*rate
                    trade.funding_cost += charge
                    cumulative_funding += charge
                    cash -= charge
            state = account(prices)
            if open_trades and state[0] <= state[4]:
                liquidations += 1
                for symbol in list(open_trades):
                    exit_trade(symbol, float(trade_data[symbol][(stamp-asset_starts[symbol])//60, 0]), stamp, "liquidation")
                state = account({})
            # Dynamic caps are enforced through complete position reductions.
            state = reduce_risk(prices, 0, stamp, state)
            for signal in sorted(by_time.get(stamp, []), key=lambda s: (-s["score"], s["id"])):
                symbol = signal["symbol"]
                if signal["rejection"]:
                    reject(signal, signal["rejection"])
                    continue
                if symbol not in eligible_symbols:
                    reject(signal, "dynamic_universe_exclusion")
                    continue
                if ai_decisions is not None:
                    decision = ai_decisions.get(f"{signal['id']}@{signal['time']}")
                    if decision is None:
                        raise ValueError(f"missing historical AI decision for {signal['id']}")
                    signal = {**signal, "ai_decision": decision}
                    if not decision["allow"]:
                        reject(signal, "research_ai_veto")
                        continue
                if signal["id"] in seen:
                    reject(signal, "duplicate_setup")
                    continue
                if symbol in open_trades:
                    reject(signal, "symbol_position_open")
                    continue
                if len(open_trades) >= config.max_positions:
                    reject(signal, "max_concurrent_positions")
                    continue
                prices = marks(stamp, 0)
                equity, gross, risk, initial, maintenance, directional, clustered = account(prices)
                if equity <= 0:
                    reject(signal, "account_insolvent")
                    continue
                asset = assets[symbol]
                ohlc, mark = asset.row(stamp)
                sign, opening, stop, distance, target = entry_protection(signal, asset, float(ohlc[0]), config)
                if distance <= 0 or stop <= 0 or target <= 0:
                    reject(signal, "invalid_protection")
                    continue
                if distance/opening+1e-12 < config.minimum_stop_fraction:
                    reject(signal, "minimum_stop_distance")
                    continue
                if config.regime_filter == "btc_bias":
                    btc = assets.get("BTCUSDT")
                    boundary = stamp//86400*86400
                    i = (boundary-btc.start)//60 if btc else -1
                    if not btc or i < 1440*config.trend_period:
                        reject(signal, "btc_bias_history")
                        continue
                    closes = btc.trade[i-config.trend_period*1440+1439:i:1440, 3]
                    bias = 1 if closes[-1] > np.mean(closes) else -1
                    if sign != bias:
                        reject(signal, "btc_bias")
                        continue
                # Entry+exit fees and adverse stop execution are part of the risk budget.
                adverse_stop = stop*(1-sign*slip)
                unit_loss = sign*(opening-adverse_stop)+(opening+adverse_stop)*fee
                remaining_budget = equity*admission_fraction-budgeted_risk(risk)
                if risk_policy == "headroom" and remaining_budget < equity*config.risk_fraction:
                    reject(signal, "portfolio_risk_headroom")
                    continue
                budget = min(equity*config.risk_fraction, remaining_budget)
                if unit_loss <= 0 or budget <= 0:
                    reject(signal, "portfolio_open_risk")
                    continue
                marked = float(mark[0])
                cluster = clusters.get(symbol, symbol)
                exposure_capacity = min(
                    equity*config.max_leverage-gross,
                    equity*config.directional_leverage-directional.get(signal["side"], 0),
                    equity*config.cluster_leverage-clustered.get(cluster, 0),
                    max(float(t["riskLimitValue"]) for t in asset.tiers
                        if "effective_start" not in t or t["effective_start"] <= stamp < t["effective_end"]),
                )
                quantity = min(budget/unit_loss, exposure_capacity/marked, asset.maximum_quantity)
                quantity = _round_increment(max(0, quantity), asset.step, ROUND_FLOOR)
                if quantity < asset.minimum_quantity or quantity*opening < asset.minimum_value:
                    reject(signal, "exposure_or_instrument_minimum")
                    continue
                entry_fee = quantity*opening*fee
                trade = OpenTrade(signal, quantity, opening, stop, target, stamp, entry_fee,
                                  quantity*abs(opening-float(ohlc[0])), quantity*unit_loss,
                                  initial_stop=stop, trail_extreme=opening)
                cash -= entry_fee
                open_trades[symbol] = trade
                state = account(marks(stamp, 0))
                if breaches(state, admission=True) or state[0] <= state[4]:
                    del open_trades[symbol]
                    cash += entry_fee
                    reject(signal, "post_cost_margin_or_risk")
                    continue
                seen.add(signal["id"])
                observe(state)
            # Conservative simultaneous adverse mark bounds can overestimate account liquidation.
            adverse_marks = {s: float(mark_data[s][(stamp-asset_starts[s])//60, 2 if t.sign == 1 else 1])
                             for s, t in open_trades.items()}
            adverse_state = account(adverse_marks) if open_trades else None
            if adverse_state is not None and adverse_state[0] <= adverse_state[4]:
                liquidations += 1
                for symbol, trade in list(open_trades.items()):
                    raw = float(trade_data[symbol][(stamp-asset_starts[symbol])//60, 2 if trade.sign == 1 else 1])
                    exit_trade(symbol, raw, stamp, "liquidation")
            for symbol, trade in list(open_trades.items()):
                o, high, low, close = map(float, trade_data[symbol][(stamp-asset_starts[symbol])//60])
                stopped = low <= trade.stop if trade.sign == 1 else high >= trade.stop
                target_hit = high >= trade.target if trade.sign == 1 else low <= trade.target
                if stopped:
                    raw = min(o, trade.stop) if trade.sign == 1 else max(o, trade.stop)
                    trade.mae = min(trade.mae, trade.pnl(raw))
                    exit_trade(symbol, raw, stamp+60, "stop")
                elif target_hit:
                    trade.mfe = max(trade.mfe, trade.pnl(trade.target))
                    adverse = low if trade.sign == 1 else high
                    trade.mae = min(trade.mae, trade.pnl(adverse))
                    exit_trade(symbol, trade.target, stamp+60, "target")
                else:
                    favorable = high if trade.sign == 1 else low
                    adverse = low if trade.sign == 1 else high
                    trade.mfe = max(trade.mfe, trade.pnl(favorable))
                    trade.mae = min(trade.mae, trade.pnl(adverse))
                    if not adjust_stops:
                        continue
                    # The old stop/target always resolve this minute first. A stop
                    # calculated from its observations becomes active next minute.
                    trade.trail_extreme = (max(trade.trail_extreme, high) if trade.sign == 1
                                           else min(trade.trail_extreme, low))
                    proposals = []
                    initial_distance = abs(trade.entry-trade.initial_stop)
                    excursion = trade.sign*((high if trade.sign == 1 else low)-trade.entry)
                    if (config.break_even_r is not None and not trade.break_even_activated
                            and excursion >= config.break_even_r*initial_distance):
                        # Cost-neutral stop includes paid funding and both fill costs.
                        neutral = (trade.entry+trade.sign*(trade.entry_fee+trade.funding_cost)/trade.quantity)/(1-trade.sign*fee)
                        neutral /= 1-trade.sign*slip
                        proposals.append((neutral, "break_even"))
                        trade.break_even_activated = True
                    if config.trailing_stop == "ATR" and (stamp+60) % 900 == 0:
                        atr = atr_values[symbol].get(stamp+60)
                        if atr is None:
                            atr = trade.signal.get("atr")
                        if atr is not None and math.isfinite(atr) and atr > 0:
                            proposals.append((trade.trail_extreme-trade.sign*config.trailing_atr_multiplier*atr,
                                              "atr_trailing"))
                    for proposed, kind in proposals:
                        proposed = _round_increment(proposed, assets[symbol].tick,
                            ROUND_CEILING if trade.sign == 1 else ROUND_FLOOR)
                        if proposed > 0 and trade.sign*(proposed-trade.stop) > 0:
                            trade.stop_updates.append({"observed_through": stamp+60, "effective_from": stamp+60,
                                                       "old_stop": trade.stop, "new_stop": proposed, "kind": kind})
                            trade.stop, trade.stop_kind = proposed, kind
            if stamp+60 == end:
                for symbol in list(open_trades):
                    exit_trade(symbol, float(trade_data[symbol][(stamp-asset_starts[symbol])//60, 3]), end, "window_end")
            prices = marks(stamp, 3)
            # Close-based dynamic exposure control also respects cash costs.
            state = account(prices)
            state = reduce_risk(prices, 3, stamp+60, state)
            equity, gross, risk, initial, maintenance, _, _ = state
            observe_equity(stamp+60, equity)
            observe(state)
            writer.writerow((stamp+60, equity, cash, equity-cash, risk, gross/equity if equity > 0 else 0,
                             initial, maintenance, len(open_trades), cumulative_funding))
            if (stamp+60) % 86400 == 0 or stamp+60 == end:
                day_key = datetime.fromtimestamp(stamp, UTC).date().isoformat()
                daily_equity[day_key] = equity
                monthly_equity[day_key[:7]] = equity
    if not math.isclose(cash-config.capital, math.fsum(t["net_pnl"] for t in ledger), abs_tol=1e-6):
        raise AssertionError("ledger/cash reconciliation failed")
    write_compressed_json(output/"trades.json.gz", ledger)
    write_compressed_json(output/"rejections.json.gz", rejected)
    atomic_write_json(output/"daily_equity.json", daily_equity)
    previous = config.capital
    monthly = []
    for month, equity in monthly_equity.items():
        monthly.append({"month": month, "equity": equity, "pnl": equity-previous,
                        "return": equity/previous-1 if previous > 0 else None})
        previous = equity
    atomic_write_json(output/"monthly.json", monthly)
    quarters = {}
    for row in monthly:
        year, month = row["month"].split("-")
        key = f"{year}-Q{(int(month)-1)//3+1}"
        quarter = quarters.setdefault(key, {"quarter": key, "start_equity": row["equity"]-row["pnl"]})
        quarter.update(equity=row["equity"], pnl=row["equity"]-quarter["start_equity"],
                       returns=row["equity"]/quarter["start_equity"]-1 if quarter["start_equity"] > 0 else None)
    atomic_write_json(output/"quarterly.json", list(quarters.values()))
    previous = config.capital
    returns = []
    for equity in daily_equity.values():
        returns.append(equity/previous-1 if previous > 0 else 0)
        previous = equity
    mu, sigma = float(np.mean(returns)), float(np.std(returns, ddof=1)) if len(returns) > 1 else 0
    downside = float(np.sqrt(np.mean(np.minimum(returns, 0)**2)))
    win = math.fsum(max(0, t["net_pnl"]) for t in ledger)
    loss = -math.fsum(min(0, t["net_pnl"]) for t in ledger)
    growth = cash/config.capital-1
    annualized = None
    if end-start >= 30*86400:
        annualized = math.expm1(math.log(cash/config.capital)*365*86400/(end-start)) if cash > 0 else -1
    grouped = {}
    for dimension in ("symbol", "period", "side", "symbol_side", "htf_trend", "market_structure"):
        totals = defaultdict(list)
        for trade in ledger:
            key = f"{trade['symbol']}|{trade['side']}" if dimension == "symbol_side" else str(trade.get(dimension, "unknown"))
            totals[key].append(trade)
        grouped[dimension] = {key: trade_metrics(values) for key, values in totals.items()}
    metrics = trade_metrics(ledger)
    streak = longest_streak = 0
    for trade in ledger:
        streak = streak+1 if trade["net_pnl"] < 0 else 0
        longest_streak = max(longest_streak, streak)
    summary = {
        **metrics,
        "experiment": experiment_id, "trades": len(ledger), "final_equity": cash, "net_return": growth,
        "max_equity_drawdown": max_dd, "profit_factor": win/loss if loss else None,
        "gross_return": metrics["gross_pnl"]/config.capital,
        "max_realized_drawdown": realized_dd,
        "max_drawdown_recovery_days": max(recovery_seconds, end-high_water_time)/86400,
        "drawdown_unrecovered_at_end": cash < peak,
        "longest_losing_trade_streak": longest_streak,
        "average_trades_per_week": len(ledger)*604800/(end-start),
        "expectancy": (win-loss)/len(ledger) if ledger else None,
        "sharpe": math.sqrt(365)*mu/sigma if sigma else None,
        "sortino": math.sqrt(365)*mu/downside if downside else None,
        "calmar": annualized/max_dd if max_dd and annualized is not None else None, "liquidations": liquidations,
        "production_eligible": False,
        "research_constraints_pass": liquidations == 0 and not exchange_limit_observations,
        "historical_margin_verified": all(a.historical_tiers for a in assets.values()),
        "liquidation_model": "full-account conservative adverse one-minute mark bounds, full flatten",
        "limitations": [
            "Intraminute mark extremes across assets need not be simultaneous.",
            "Full account flatten is conservative and does not reproduce Bybit partial tier reductions.",
            "Historical instrument limits and dated maintenance tiers require independent provenance.",
        ],
        "maximum_open_risk_fraction": max_open_risk, "maximum_leverage": max_effective_leverage,
        "maximum_concurrent_positions": max_concurrency, "rejections": dict(counters),
        "exchange_risk_limit_violation_minutes": len(exchange_limit_observations),
        "funding_cost": math.fsum(t["funding_cost"] for t in ledger),
        "commissions": math.fsum(t["entry_commission"]+t["exit_commission"]+t["liquidation_fee"] for t in ledger),
        "slippage_cost": math.fsum(t["slippage_cost"] for t in ledger), "grouped": grouped,
        "largest_winning_trade_share": max((t["net_pnl"] for t in ledger), default=0)/win if win else None,
        "artifact_hashes": {p.name: file_hash(p) for p in output.iterdir() if p.name != "summary.json"},
    }
    summary["summary_hash"] = fingerprint(summary)
    atomic_write_json(output/"summary.json", summary)
    return summary
