import json
from dataclasses import asdict, replace
from decimal import Decimal

import numpy as np
import pytest

from bybit_spot.backtesting.robust_config import ResearchConfig, fingerprint, read_compressed_json, write_compressed_json
from bybit_spot.backtesting.robust_portfolio import Asset, replay_portfolio, correlation_clusters, trailing_atr_series
from bybit_spot.backtesting.robust_validation import baseline_specs, block_bootstrap, frontier, elapsed_time_configs
from bybit_spot.backtesting.robust_data import load_tiers
from bybit_spot.backtesting.robust_signals import prepare_signals
from bybit_spot.stage_volume import STAGE_NAMES


START = 1767225600


def asset(symbol="BTCUSDT", prices=None, funding=None, historical=True):
    if prices is None:
        prices = [[100, 100.2, 99.8, 100], [100, 104, 99.9, 103]]
    values = np.asarray(prices, dtype=float)
    return Asset(symbol, START, values, values.copy(), funding or {}, Decimal("0.01"),
                 Decimal("0.001"), 0.001, 0, 1000000,
                 [{"riskLimitValue": "100000000", "maintenanceMargin": "0.005",
                   "initialMargin": "0.01", "maxLeverage": "100", "mmDeduction": "0"}],
                 {"fixture": symbol, "prices": fingerprint(prices), "funding": funding or {},
                  "historical": historical}, historical)


def signal(symbol="BTCUSDT", side="long", stamp=START, stop=None):
    return {"id": symbol+"|"+side+"|"+str(stamp), "time": stamp, "symbol": symbol, "period": "M5",
            "side": side, "stop": stop if stop is not None else (98 if side == "long" else 102),
            "score": 5, "rejection": "", "htf_trend": "bull" if side == "long" else "bear"}


def run(tmp_path, assets, signals, config=None, **kwargs):
    config = config or ResearchConfig(fee_bps=0, slippage_bps=0)
    end = START+len(next(iter(assets.values())).trade)*60
    return replay_portfolio(assets, signals, config, START, end, tmp_path/"run", {"fixture": True}, **kwargs)


def test_fees_slippage_and_funding_reconcile_to_shared_cash(tmp_path):
    a = asset(funding={START+60: 0.01})
    result = run(tmp_path, {"BTCUSDT": a}, [signal()], ResearchConfig(fee_bps=5.5, slippage_bps=3))
    trades = read_compressed_json(tmp_path/"run/trades.json.gz")
    trade, = trades
    assert trade["entry"] > 100
    assert trade["entry_commission"] > 0 and trade["exit_commission"] > 0
    assert trade["funding_cost"] > 0 and trade["slippage_cost"] > 0
    assert trade["entry_stop_risk"] <= 100000*0.0025
    assert result["final_equity"] == pytest.approx(100000+trade["net_pnl"])
    assert trade["gross_pnl_before_slippage"]-trade["slippage_cost"] == pytest.approx(trade["gross_pnl"])


def test_short_receives_positive_funding_and_buys_back_profitably(tmp_path):
    a = asset(prices=[[100,100.2,99.8,100], [100,100.1,96,97]], funding={START+60: 0.01})
    result = run(tmp_path, {"BTCUSDT": a}, [signal(side="short")])
    assert result["funding_cost"] < 0 and result["final_equity"] > 100000
    trade, = read_compressed_json(tmp_path/"run/trades.json.gz")
    assert trade["reason"] == "target" and trade["exit"] < trade["entry"]


def test_new_entry_does_not_collect_funding_at_same_timestamp(tmp_path):
    a = asset(funding={START: 0.01})
    result = run(tmp_path, {"BTCUSDT": a}, [signal()])
    assert result["funding_cost"] == 0


def test_stop_first_on_ambiguous_minute(tmp_path):
    a = asset(prices=[[100,104,97,100]])
    result = run(tmp_path, {"BTCUSDT": a}, [signal()])
    trade, = read_compressed_json(tmp_path/"run/trades.json.gz")
    assert trade["reason"] == "stop" and trade["exit"] == 98
    assert result["net_return"] < 0


def test_asymmetric_targets_and_identity(tmp_path):
    assets = {s: asset(s, [[100,107,99,105]] if s == "AAA" else [[100,101,95,96]])
              for s in ("AAA", "BBB")}
    signals = [signal("AAA"), signal("BBB", side="short")]
    config = ResearchConfig(fee_bps=0, slippage_bps=0, long_target_rr=3, short_target_rr=2,
                            minimum_stop_fraction=.02)
    original = run(tmp_path/"original", assets, signals, config)
    ledger = read_compressed_json(tmp_path/"original/run/trades.json.gz")
    assert {t["side"]: t["target"] for t in ledger} == {"long": 106, "short": 96}
    for field in ("short_target_rr", "long_target_rr"):
        changed = run(tmp_path/field, assets, signals, replace(config, **{field: 2.5}))
        assert changed["experiment"] != original["experiment"]
    rejected = run(tmp_path/"distance", assets, signals, replace(config, minimum_stop_fraction=.0201))
    assert rejected["trades"] == 0 and rejected["rejections"] == {"minimum_stop_distance": 2}


def test_model_training_and_dynamic_selection_exclude_unmatured_labels():
    from bybit_spot.backtesting.robust_asymmetric_ai import dynamic_universe, train_model

    raw = [(signal(stamp=START), START+60, 2), (signal(stamp=START+60), START+120, -100)]
    _, model = train_model(raw, START+60)
    assert model["training_trades"] == 1
    result = dynamic_universe(raw, START+60, ["BTCUSDT"])["BTCUSDT"]
    assert result["expectancy_r"] == 2 and result["trades"] == 1 and not result["selected"]


def test_mark_liquidation_blocks_profitable_trade_price_outcome(tmp_path):
    a = asset()
    a.mark[0] = [100,100,1,1]
    config = ResearchConfig(fee_bps=0, slippage_bps=0, risk_fraction=0.1, open_risk_fraction=0.2,
                            max_leverage=5, directional_leverage=5, cluster_leverage=5)
    result = run(tmp_path, {"BTCUSDT": a}, [signal(stop=99)], config)
    assert result["liquidations"] == 1
    assert not result["research_constraints_pass"] and not result["production_eligible"]


def test_partial_risk_reduction_keeps_residual_and_reconciles_entry_costs(tmp_path):
    a = asset(prices=[[100, 100.1, 99.9, 100], [100, 101.1, 100, 101], [101, 120.1, 101, 120]],
              funding={START+60: .0001, START+120: .0001})
    config = ResearchConfig(fee_bps=5.5, slippage_bps=3, risk_fraction=.0025, open_risk_fraction=.003,
                            long_target_rr=5)
    result = run(tmp_path/'partial', {'BTCUSDT': a}, [signal()], config, risk_policy='partial')
    rows = read_compressed_json(tmp_path/'partial/run/trades.json.gz')
    assert {r['id'] for r in rows} == {signal()['id']}
    partial = [r for r in rows if r['reason'] == 'portfolio_partial_risk_reduction']
    assert partial and rows[-1]['reason'] == 'target'
    assert sum(r['entry_commission'] for r in rows) == pytest.approx(sum(r['quantity'] for r in rows)*rows[0]['entry']*.00055)
    assert sum(r['funding_cost'] for r in rows) == pytest.approx(
        sum(r['quantity'] for r in rows)*100*.0001+rows[-1]['quantity']*101*.0001)
    assert result['final_equity']-config.capital == pytest.approx(sum(r['net_pnl'] for r in rows))
    assert result['maximum_open_risk_fraction'] <= config.open_risk_fraction+1e-8


def test_mark_to_market_equity_sizes_next_entry(tmp_path):
    a = asset("AAA", [[100,100.1,99.9,100],[100,103.1,100,103],[103,103.1,102.9,103]])
    b = asset("BBB", [[100,100.1,99.9,100]]*3)
    config = ResearchConfig(fee_bps=0,slippage_bps=0, open_risk_fraction=0.02)
    run(tmp_path, {"AAA":a,"BBB":b}, [signal("AAA"),signal("BBB",stamp=START+120)], config)
    trades = read_compressed_json(tmp_path/"run/trades.json.gz")
    first = next(t for t in trades if t["symbol"]=="AAA")
    second = next(t for t in trades if t["symbol"]=="BBB")
    assert second["entry_stop_risk"] == pytest.approx((100000+first["net_pnl"])*0.0025, abs=.003)


def test_concurrency_and_shared_risk_rejections_have_stable_ids(tmp_path):
    assets = {s:asset(s) for s in ("AAA","BBB")}
    result = run(tmp_path, assets, [signal("AAA"),signal("BBB")], ResearchConfig(
        fee_bps=0,slippage_bps=0,max_positions=1))
    assert result["maximum_concurrent_positions"] == 1
    rejected = read_compressed_json(tmp_path/"run/rejections.json.gz")
    assert rejected[0]["id"] == signal("BBB")["id"]
    assert rejected[0]["reason"] == "max_concurrent_positions"


def test_open_pnl_drawdown_differs_from_realized_balance(tmp_path):
    a = asset(prices=[[100,100.1,99.9,100],[100,100.1,99,99.1],[99.1,100,99,100]])
    result = run(tmp_path, {"BTCUSDT":a}, [signal(stop=90)])
    assert result["max_equity_drawdown"] > 0


def test_unverified_tiers_refused_and_performance_cache_invalidated(tmp_path):
    a = asset(historical=False)
    with pytest.raises(ValueError,match="Historical maintenance"):
        run(tmp_path, {"BTCUSDT":a}, [signal()])
    result = run(tmp_path, {"BTCUSDT":a}, [signal()], allow_current_tiers=True)
    assert not result["production_eligible"]
    assert run(tmp_path, {"BTCUSDT":a}, [signal()], allow_current_tiers=True) == result
    with pytest.raises(ValueError,match="stale performance"):
        run(tmp_path, {"BTCUSDT":a}, [signal()], ResearchConfig(risk_fraction=.001), allow_current_tiers=True)


def test_daily_correlation_uses_only_preceding_data():
    assets = {s:asset(s) for s in ("AAA","BBB")}
    before = correlation_clusters(assets,START,ResearchConfig())
    assets["BBB"].trade[:] *= 2
    assert before == correlation_clusters(assets,START,ResearchConfig())


def test_plan_baselines_duration_and_bootstrap_are_deterministic():
    assert len(baseline_specs()) == 19
    assert {k:v.setup_bars for k,v in elapsed_time_configs(ResearchConfig()).items()} == {
        "M5":84,"M15":28,"M30":14}
    returns = np.linspace(-.01,.012,70)
    assert block_bootstrap(returns,30) == block_bootstrap(returns,30)
    assert not block_bootstrap([.01])["available"]


def test_pareto_respects_drawdown_and_return():
    a = dict(net_return=.1,profit_factor=1.5,sharpe=1,sortino=2,calmar=2,max_equity_drawdown=.05,
             research_constraints_pass=True)
    b = {**a,"net_return":.08,"max_equity_drawdown":.06}
    assert frontier([a,b]) == [a]
    assert frontier([{**a, "research_constraints_pass": False}]) == []


def test_btc_bias_uses_completed_daily_closes(tmp_path):
    btc = asset(prices=[[100,100.2,99.8,100]]*(2880+2))
    btc.start = START-2880*60
    # Daily opening-minute observations imply bearishness; actual completed
    # daily closes imply bullishness. Today's later prices must not be used.
    btc.trade[0, 3], btc.trade[1440, 3] = 120, 80
    btc.trade[1439, 3], btc.trade[2879, 3] = 90, 110
    btc.trade[2881, 3] = 1
    a = asset("AAA")
    result = replay_portfolio({"BTCUSDT":btc,"AAA":a}, [signal("AAA")],
        ResearchConfig(fee_bps=0,slippage_bps=0,regime_filter="btc_bias",trend_period=2),
        START, START+120, tmp_path/"run", {"fixture":True})
    assert result["trades"] == 1
    assert "btc_bias" not in result["rejections"]


def test_current_tier_snapshot_is_explicit_and_lowest_deduction_is_zero(tmp_path):
    a = asset()
    a.tiers[0]["mmDeduction"] = ""
    a.tiers[0]["isLowestRisk"] = 1
    path = tmp_path/"tiers.json"
    path.write_text(json.dumps({"historical": False, "response": {"list": a.tiers}}))
    with pytest.raises(ValueError, match="Dated historical"):
        load_tiers(path)
    rows, _ = load_tiers(path, require_historical=False)
    assert rows[0]["mmDeduction"] == "0"


def test_missing_upper_tier_deductions_follow_exchange_recurrence(tmp_path):
    base = {**asset().tiers[0], "symbol":"AAA", "isLowestRisk":1, "mmDeduction":""}
    tiers = [{**base,"riskLimitValue":"1000","maintenanceMargin":".005"},
             {**base,"isLowestRisk":0,"riskLimitValue":"2000","maintenanceMargin":".005"},
             {**base,"isLowestRisk":0,"riskLimitValue":"5000","maintenanceMargin":".01"}]
    path=tmp_path/"tiers.json"
    original=json.dumps({"historical":False,"response":{"list":tiers}})
    path.write_text(original)
    rows,raw=load_tiers(path,require_historical=False)
    assert [Decimal(r["mmDeduction"]) for r in rows] == [0,0,10]
    assert rows[-1]["mmDeductionSource"] == "derived_from_exchange_tier_formula"
    assert all(r["mmDeduction"] == "" for r in raw["response"]["list"])
    assert path.read_text() == original


@pytest.mark.parametrize("problem",["missing_lowest","falling_rate","duplicate_limit"])
def test_missing_deduction_derivation_refuses_invalid_schedules(tmp_path,problem):
    base={**asset().tiers[0],"symbol":"AAA","isLowestRisk":1,"mmDeduction":"","riskLimitValue":"1000"}
    second={**base,"isLowestRisk":0,"riskLimitValue":"2000"}
    if problem == "missing_lowest": base["isLowestRisk"]=0
    elif problem == "falling_rate": second["maintenanceMargin"]=".001"
    else: second["riskLimitValue"]="1000"
    path=tmp_path/"tiers.json"
    path.write_text(json.dumps({"historical":False,"response":{"list":[base,second]}}))
    with pytest.raises(ValueError): load_tiers(path,require_historical=False)


def test_derived_deductions_reset_between_historical_schedules(tmp_path):
    base={**asset().tiers[0],"symbol":"AAA","mmDeduction":"","isLowestRisk":1}
    schedules=[]
    for start,end,upper_rate in [("2026-01-01","2026-02-01",".01"),("2026-02-01","2026-03-01",".007")]:
        schedules.append({"start_utc":start,"end_exclusive_utc":end,"tiers":[
            {**base,"riskLimitValue":"1000"},
            {**base,"isLowestRisk":0,"riskLimitValue":"2000","maintenanceMargin":upper_rate}]})
    path=tmp_path/"tiers.json"
    path.write_text(json.dumps({"historical":True,"source":"fixture","schedules":schedules}))
    rows,_=load_tiers(path)
    assert [Decimal(r["mmDeduction"]) for r in rows] == [0,5,0,2]


def test_strategy_and_portfolio_parameter_fingerprints_are_separate(tmp_path):
    config = ResearchConfig()
    assert set(config.volume()[1]) == set(STAGE_NAMES)
    assert replace(config, risk_fraction=.001).strategy_inputs() == config.strategy_inputs()
    for key, value in {
        "target_rr": 2, "sweep_rvol": 3, "reaction_rvol": 2, "displacement_rvol": 2,
        "volume_lookback": 96, "volume_baseline": "EMA", "setup_bars": 42,
        "displacement_atr": 1.5, "displacement_body": .75, "regime_filter": "adx",
    }.items():
        changed = replace(config, **{key: value})
        assert fingerprint(changed.strategy_inputs()) != fingerprint(config.strategy_inputs())
        if key == "target_rr":
            assert changed.price().target_rr == 2
        elif key == "setup_bars":
            assert changed.price().max_setup_bars == 42
        elif key == "displacement_atr":
            assert changed.price().minimum_displacement_atr == 1.5
        elif key == "displacement_body":
            assert changed.price().minimum_displacement_body == .75
        elif key.endswith("_rvol"):
            stage = {"sweep_rvol":"liquidity_sweep","reaction_rvol":"reaction","displacement_rvol":"displacement"}[key]
            assert changed.volume()[1][stage].rvol == value
        elif key == "volume_lookback":
            assert changed.volume()[0].lookback == 96
        elif key == "volume_baseline":
            assert changed.volume()[0].baseline.name == "EMA"


def test_signal_cache_rejects_mutated_results(tmp_path):
    import hashlib
    history = tmp_path/"history"
    history.mkdir()
    raw = "".join(f"{START+i*300+j*60},100,101,99,100,1,100\n"
                  for i in range(60) for j in range(5)).encode("ascii")
    (history/"P3_BTCUSDT.history.csv").write_bytes(raw)
    (history/"history.json").write_text(json.dumps({
        "product":"linear","symbols":{"BTCUSDT":{"contract_type":"LinearPerpetual",
        "native_symbol":"P3_BTCUSDT","history_sha256":hashlib.sha256(raw).hexdigest()}}}))
    config = ResearchConfig()
    result = prepare_signals(history, "BTCUSDT", "M5", config, tmp_path/"cache")
    changed = prepare_signals(history, "BTCUSDT", "M5", replace(config, sweep_rvol=3), tmp_path/"cache")
    assert result["fingerprint"] != changed["fingerprint"]
    path = tmp_path/"cache"/result["fingerprint"]/"signals.json.gz"
    result["signals"] = [{"tampered":True}]
    write_compressed_json(path, result)
    with pytest.raises(ValueError,match="corruption"):
        prepare_signals(history, "BTCUSDT", "M5", config, tmp_path/"cache")


def test_portfolio_stop_risk_budget_is_shared(tmp_path):
    assets = {s:asset(s) for s in ("AAA","BBB")}
    result = run(tmp_path, assets, [signal("AAA"),signal("BBB")], ResearchConfig(
        fee_bps=0,slippage_bps=0,risk_fraction=.0025,open_risk_fraction=.0025))
    assert result["maximum_open_risk_fraction"] <= .0025+1e-10
    assert result["rejections"]["portfolio_open_risk"] == 1


def test_mark_data_missing_or_invalid_is_refused(tmp_path):
    a = asset()
    a.mark[1, 0] = np.nan
    with pytest.raises(ValueError, match="invalid/missing"):
        run(tmp_path, {"BTCUSDT":a}, [signal()])


def test_effective_dated_tiers_change_maintenance_with_time(tmp_path):
    a = asset()
    low, high = dict(a.tiers[0]), dict(a.tiers[0])
    low.update(effective_start=START,effective_end=START+60)
    high.update(effective_start=START+60,effective_end=START+120,maintenanceMargin=".01")
    a.tiers = [low,high]
    assert a.maintenance(10,100,START) == 5
    assert a.maintenance(10,100,START+60) == 10
    with pytest.raises(ValueError,match="available risk tiers"):
        a.maintenance(10,100,START+120)


def test_cached_summary_tampering_is_refused(tmp_path):
    a=asset()
    run(tmp_path, {"BTCUSDT":a}, [signal()])
    path=tmp_path/"run/summary.json"
    saved=json.loads(path.read_text())
    saved["final_equity"] += 1
    path.write_text(json.dumps(saved))
    with pytest.raises(ValueError,match="summary identity or content"):
        run(tmp_path, {"BTCUSDT":a}, [signal()])


def test_stop_buffer_is_wired_to_strategy_and_signal_cache():
    reference = ResearchConfig()
    changed = replace(reference, stop_buffer_bps=20)
    assert changed.price().stop_buffer_bps == 20
    assert fingerprint(changed.strategy_inputs()) != fingerprint(reference.strategy_inputs())
    for changed in (replace(reference, minimum_stop_fraction=.005), replace(reference, break_even_r=1),
                    replace(reference, trailing_stop="ATR")):
        assert changed.strategy_inputs() == reference.strategy_inputs()
        assert fingerprint(asdict(changed)) != fingerprint(asdict(reference))


def test_minimum_stop_distance_rejects_instead_of_widening(tmp_path):
    a = asset()
    result = run(tmp_path, {"BTCUSDT":a}, [signal(stop=99.9)], ResearchConfig(
        fee_bps=0,slippage_bps=0,minimum_stop_fraction=.0025))
    assert result["trades"] == 0
    assert result["rejections"]["minimum_stop_distance"] == 1


@pytest.mark.parametrize("side", ["long", "short"])
def test_break_even_is_cost_neutral_and_only_effective_next_minute(tmp_path, side):
    prices = [[100,102.5,99,101],[101,101.2,99.8,100]]
    if side == "short":
        prices = [[200-o,200-low,200-high,200-close] for o,high,low,close in prices]
    result = run(tmp_path, {"BTCUSDT":asset(prices=prices)}, [signal(side=side)],
        ResearchConfig(break_even_r=1,fee_bps=5.5,slippage_bps=3))
    trade, = read_compressed_json(tmp_path/"run/trades.json.gz")
    assert trade["closed"] == START+120  # first minute crosses the future stop too
    assert trade["exit_stop_kind"] == "break_even"
    assert trade["initial_stop"] == (98 if side == "long" else 102)
    assert trade["stop_updates"][0]["effective_from"] == START+60
    assert 0 <= trade["net_pnl"] < trade["quantity"]*.011
    assert result["liquidations"] == 0


def test_original_stop_wins_before_break_even_activation(tmp_path):
    a=asset(prices=[[100,102.8,97,101]])
    run(tmp_path,{"BTCUSDT":a},[signal()],ResearchConfig(fee_bps=0,slippage_bps=0,break_even_r=1))
    trade,=read_compressed_json(tmp_path/"run/trades.json.gz")
    assert trade["exit"] == 98 and not trade["break_even_activated"]


def test_break_even_125r_does_not_activate_at_1r(tmp_path):
    a=asset(prices=[[100,102.2,99,101],[101,101.1,99,100]])
    run(tmp_path,{"BTCUSDT":a},[signal()],ResearchConfig(fee_bps=0,slippage_bps=0,break_even_r=1.25))
    trade,=read_compressed_json(tmp_path/"run/trades.json.gz")
    assert not trade["break_even_activated"] and not trade["stop_updates"]


@pytest.mark.parametrize("side", ["long", "short"])
def test_atr_trailing_uses_completed_m15_bar_and_never_retroactively_stops(tmp_path, side):
    prices=[[100,101,99,100]]*14+[[100,102.5,99.5,102],[102,102.1,100,101]]
    if side == "short":
        prices=[[200-o,200-low,200-high,200-close] for o,high,low,close in prices]
    setup={**signal(side=side),"atr":1.0}
    run(tmp_path,{"BTCUSDT":asset(prices=prices)},[setup],ResearchConfig(
        fee_bps=0,slippage_bps=0,trailing_stop="ATR"))
    trade,=read_compressed_json(tmp_path/"run/trades.json.gz")
    assert trade["closed"] == START+960
    assert trade["exit_stop_kind"] == "atr_trailing"
    assert trade["exit"] == (100.5 if side == "long" else 99.5)
    assert trade["stop_updates"][0]["effective_from"] == START+900


def test_trailing_atr_does_not_use_forming_or_future_candles():
    prices=[[100,101,99,100]]*45
    a=asset(prices=prices)
    before=trailing_atr_series(a,2)
    a.trade[30:,1]=1000
    after=trailing_atr_series(a,2)
    assert START+900 not in before
    assert before[START+1800] == after[START+1800] == 2
    assert after[START+2700] > before[START+2700]


def test_exit_sweep_keeps_one_reference_and_finishes_each_family(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from bybit_spot.backtesting import robust_exit_sweeps as sweep
    reference=ResearchConfig()
    settings=list(sweep.ordered_settings(reference))
    assert len(settings) == 19
    assert [value for name,value,_ in settings[:6]] == [1.25,1.5,1.75,2,2.5,3]
    for name,value,config in settings:
        assert all(key == name or asdict(config)[key] == original for key,original in asdict(reference).items())
    history=tmp_path/"history"
    history.mkdir()
    (history/"resume_status.json").write_text(json.dumps({"BTCUSDT":{"status":"ready","contract":"BTCUSDT"}}))
    monkeypatch.setattr(sweep,"SPLITS",[])
    monkeypatch.setattr(sweep.research,"load_assets",lambda *_: ({"BTCUSDT":object()},{}))
    selected=[]
    def build(_history,_cache,selection,config):
        status=json.loads((args.output/"status.json").read_text())
        assert status["status"] == "PREPARING_SIGNALS"
        assert status["value"] == asdict(config)[status["family"]]
        selected.extend(selection)
        return []
    monkeypatch.setattr(sweep.research,"build_signals",build)
    calls=[]
    def experiment(_assets,_signals,config,span,output,label,_allow):
        calls.append(label["family"])
        return {"net_return":0,"max_equity_drawdown":0,"profit_factor":None,"trades":0},output
    monkeypatch.setattr(sweep.research,"experiment",experiment)
    output=tmp_path/"study"
    args=SimpleNamespace(history=history,sources=tmp_path,output=output,parameters=None,allow_current_tiers=True)
    assert sweep.run_exit_sweeps(args) == 0
    assert calls == [name for name,_,_ in settings]
    assert all(period == "M15" and direction == "BOTH" for _,_,period,direction in selected)
    assert json.loads((output/"completed_families.json").read_text()) == list(sweep.EXIT_FAMILIES)
