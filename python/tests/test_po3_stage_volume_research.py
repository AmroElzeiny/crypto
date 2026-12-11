from __future__ import annotations

import csv
import hashlib
import json
import struct
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_gate import _compact_bybit_context, _freeze_request_for_provider
from bybit_spot.backtest import MODES, VOLUME_VARIANTS, main, variants, windows
from bybit_spot.backtesting.report import Trade, generate_report, metrics, summarize, trade_outcomes
from bybit_spot import historical
from bybit_spot.historical import fetch_history, select_instruments
from bybit_spot.market_data import MarketDataBridge, normalize_contiguous_bars, parse_rest_kline
from bybit_spot.po3_research import Bar, Market, Opportunity, PriceConfig, find_opportunities, replay
from bybit_spot.stage_volume import Baseline, Mode, Rule, STAGE_NAMES, VolumeConfig, Window, evaluate, measure
from bybit_spot.volume import encode_executed_volume_series
from tests.test_bybit_spot_universe_market import instrument


def _raw(start, volume="0.000123456789012345"):
    return [str(start), "1", "2", "1", "2", volume, "1"]


def test_executed_wire_preserves_fractional_volume_gaps_and_category():
    bars = [parse_rest_kline(_raw(60_000)), parse_rest_kline(_raw(180_000, "0"))]
    normalized = normalize_contiguous_bars(bars, limit=3)
    assert not normalized[1].volume_observed
    expected = (b"PV01", 3, 60, 3, float(Decimal("0.000123456789012345")), -1.0, 0.0)
    assert struct.unpack("<4sIqI3d", encode_executed_volume_series(normalized, "inverse")) == expected
    assert encode_executed_volume_series(bars, "inverse") == encode_executed_volume_series(normalized, "inverse")


def test_live_publication_does_not_promote_a_forming_rest_candle_after_clock_rollover(tmp_path):
    clock = [179_999]

    def klines(*_args, **_kwargs):
        clock[0] = 180_001
        return [_raw(120_000, "0.5"), _raw(60_000, "0.000123456789012345")]

    bridge = MarketDataBridge(tmp_path, stale_after_sec=60, clock_ms=lambda: clock[0])
    bridge.bootstrap(SimpleNamespace(klines=klines), instrument("DOGEUSDT"), bars_required=2)
    data = (tmp_path / "DOGEUSDT.volume.bin").read_bytes()
    assert struct.unpack("<4sIqId", data) == (b"PV01", 1, 60, 1, 0.000123456789012345)
    raw = {"start": 120_000, "open": "1", "high": "2", "low": "1", "close": "2",
           "volume": "0.5973456789012345", "turnover": "1.1", "confirm": True}
    assert bridge.on_kline("DOGEUSDT", raw, event_ms=180_002)
    tail = (tmp_path / "DOGEUSDT.volume-tail.bin").read_bytes()
    assert struct.unpack("<4sIqId", tail)[2:] == (120, 1, 0.5973456789012345)


@pytest.mark.parametrize(("method", "expected"), [
    (Baseline.SMA, 6), (Baseline.EMA, 6.648), (Baseline.MEDIAN, 6), (Baseline.TRIMMED_MEAN, 6)
])
def test_matched_duration_excludes_event_and_future_for_each_baseline(method, expected):
    history = [1., 2., 3., 4., 5., 7., 9., 100_000.]
    result = measure(history, Window(5, 6), 6, VolumeConfig(4, 4, method, 0.25))
    assert result.event_volume == 16
    assert result.baseline_volume == pytest.approx(expected)
    assert result.rvol == pytest.approx(16 / expected)
    assert result.historical_percentile == 100
    assert result.volume_acceleration == pytest.approx(16 / 9 - 1)
    assert measure(history, Window(5, 6), 5, VolumeConfig(4, 4)).data_quality == "INCOMPLETE_EVENT"


def test_baseline_rolls_and_handles_confirmed_zero_independently_of_missing():
    history = [0.1, 0.1, 0.1, 0.2, 0.4, None, 0.0]
    assert measure(history, Window(3, 3), 3, VolumeConfig(3, 2)).rvol == pytest.approx(2)
    assert measure(history, Window(4, 4), 4, VolumeConfig(3, 2)).rvol == pytest.approx(3)
    assert measure(history, Window(5, 5), 5, VolumeConfig(3, 2)).data_quality == "MISSING_EVENT_VOLUME"
    assert measure(history, Window(6, 6), 6, VolumeConfig(3, 2)).rvol == 0
    assert measure([0, 0, 1], Window(2, 2), 2, VolumeConfig(2, 2)).data_quality == "ZERO_OR_INVALID_BASELINE"
    assert measure([1, 1], Window(1, 1), 1, VolumeConfig(48, 30)).data_quality == "INSUFFICIENT_VALID_HISTORY"


def test_strict_sweep_cannot_be_compensated_by_high_displacement_or_soft_rewards():
    volumes = [10.0] * 40 + [9.0, 20.0, 30.0, 40.0]
    rules = {stage: Rule(Mode.DISABLED, None) for stage in STAGE_NAMES}
    rules["liquidity_sweep"] = Rule(Mode.HARD_FILTER, 1.2)
    rules["reaction"] = Rule(Mode.SOFT_FILTER, 1.3)
    rules["displacement"] = Rule(Mode.SOFT_FILTER, 1.5)
    result = evaluate(
        volumes, {"liquidity_sweep": Window(40, 40), "reaction": Window(41, 41),
                  "displacement": Window(41, 42)}, 42, VolumeConfig(30, 30), rules, 0, 60,
    )
    assert result["hard_rejection"] == "po3_stage_volume_liquidity_sweep:RVOL_THRESHOLD"
    assert result["score_delta"] == 2  # correlated passing soft stages count once
    assert result["reaction_to_sweep_rvol"] > 2
    rules["liquidity_sweep"] = Rule(Mode.OBSERVATION_ONLY, 1.2)
    result = evaluate(volumes, {"liquidity_sweep": Window(40, 40)}, 40, VolumeConfig(30, 30), rules, 0, 60)
    assert not result["hard_rejection"]
    assert result["stages"]["liquidity_sweep"]["result"] == "FAIL"


def test_percentile_rules_supply_adaptive_relative_thresholds():
    volumes = [float(x) for x in range(1, 41)]
    rules = {stage: Rule(Mode.DISABLED, None) for stage in STAGE_NAMES}
    rules["liquidity_sweep"] = Rule(Mode.HARD_FILTER, None, 90)
    result = evaluate(volumes, {"liquidity_sweep": Window(39, 39)}, 39, VolumeConfig(30, 30), rules, 0, 60)
    assert result["stages"]["liquidity_sweep"]["result"] == "PASS"
    assert result["stages"]["liquidity_sweep"]["historical_percentile"] == 100


def test_median_preserves_a_robust_baseline_despite_a_historical_spike():
    volumes = [10.0] * 29 + [1_000_000.0, 15.0]
    median_result = measure(volumes, Window(30, 30), 30, VolumeConfig(30, 30, Baseline.MEDIAN))
    sma_result = measure(volumes, Window(30, 30), 30, VolumeConfig(30, 30, Baseline.SMA))
    assert median_result.baseline_spike_present and sma_result.baseline_spike_present
    assert median_result.rvol == 1.5
    assert sma_result.rvol < 0.001


@pytest.mark.parametrize("invalid", ("", "NaN", "Infinity", "-1", None, True))
def test_rest_volume_rejects_missing_or_nonfinite_values(invalid):
    with pytest.raises(ValueError, match="invalid_executed_volume"):
        parse_rest_kline(_raw(60_000, invalid))


def test_pager_excludes_future_and_does_not_invent_missing_minutes():
    calls = []

    def klines(symbol, **kwargs):
        assert symbol == "DOGEUSDT" and kwargs["category"] == "spot"
        calls.append(kwargs["end_ms"])
        return [_raw(180_000)] if len(calls) == 1 else [_raw(60_000)]

    bars = fetch_history(SimpleNamespace(klines=klines), "DOGEUSDT", "spot", 60_000, 240_000, delay=0)
    assert [bar.start_ms for bar in bars] == [60_000, 180_000]
    assert calls == [239_999, 179_999]

    broken = SimpleNamespace(klines=lambda *_a, **_kw: [_raw(240_000)])
    with pytest.raises(ValueError, match="outside requested"):
        fetch_history(broken, "DOGEUSDT", "spot", 60_000, 240_000, delay=0)


def test_theme_resolves_base_assets_and_discloses_unknown_symbols(tmp_path):
    catalog = tmp_path / "themes.json"
    catalog.write_text(json.dumps({"categories": {"test": {
        "as_of": "2025-01-01", "source": "fixture catalog", "symbols": ["DOGE", "EXAMPLE"]
    }}}), encoding="utf-8")
    instruments = SimpleNamespace(instruments=lambda **_kw: [
        {"symbol": "DOGEUSDT", "baseCoin": "DOGE", "quoteCoin": "USDT"},
        {"symbol": "DOGEUSDC", "baseCoin": "DOGE", "quoteCoin": "USDC"},
    ])
    matched, missing, taxonomy = select_instruments(instruments, "spot", "USDT", [], "test", catalog)
    assert tuple(matched) == ("DOGEUSDT",)
    assert missing == ["EXAMPLE"]
    assert taxonomy["as_of"] == "2025-01-01"


def test_current_theme_matches_exchange_coin_ids_instead_of_ambiguous_tickers(monkeypatch):
    def public_category(path, **query):
        assert query["page"] == 1
        if path == "coins/markets":
            assert query["category"] == "meme-token"
            return [{"id": "dogecoin"}, {"id": "pepe"}]
        assert path == "exchanges/bybit_spot/tickers"
        exchange = {"identifier": "bybit_spot"}
        return {"tickers": [
            {"base": "DOGE", "target": "USDT", "coin_id": "dogecoin", "market": exchange},
            {"base": "PEPE", "target": "USDT", "coin_id": "other-pepe", "market": exchange},
            {"base": "PEPE", "target": "USDC", "coin_id": "pepe", "market": exchange},
            {"base": "UNKNOWN", "target": "USDT", "market": exchange},
        ]}

    monkeypatch.setattr(historical, "_category_get", public_category)
    catalog = historical.coingecko_category("meme", "USDT")
    assert catalog["symbols"] == ["DOGEUSDT"]
    assert catalog["exchange_coin_ids"] == {"DOGEUSDT": "dogecoin"}
    assert catalog["unidentified_pairs"] == ["UNKNOWNUSDT"]


def test_configuration_matrix_and_non_overlapping_oos_folds():
    assert len(VOLUME_VARIANTS) == 8
    assert VOLUME_VARIANTS["combined_hard"] == {MODES[stage]: 3 for stage in ("Sweep", "Reaction", "Displacement")}
    assert VOLUME_VARIANTS["original"] == {}
    matrix = variants(["original"], {"InpPO3VolumeLookback": [20, 48], "InpPO3VolumeMinSamples": [20, 30]})
    assert len(matrix) == 4
    split = windows(date(2025, 1, 1), date(2025, 1, 7), 2, 2)
    assert split[2][2] == split[4][1]
    assert split[2][1] == split[1][2]


def test_invalid_hard_volume_is_rejected_before_provider_identity_call():
    stage = {"mode": "PO3_VOLUME_HARD_FILTER", "data_quality": "MISSING_EVENT_VOLUME", "result": "UNAVAILABLE"}
    volume = {"schema_version": "po3_stage_volume_v1", "stages": {"liquidity_sweep": stage}}
    with pytest.raises(ValueError, match="deterministic_stage_volume"):
        _freeze_request_for_provider({"candidates": [{"bybit_context": {"stage_volume": volume}}]}, object())
    compact = _compact_bybit_context({"stage_volume": volume})
    assert compact["stage_volume"]["stages"]["liquidity_sweep"]["result"] == "UNAVAILABLE"
    assert "compare raw volume" in compact["stage_volume"]["interpretation"]


def _write_deals(path: Path) -> None:
    with path.open("w", newline="", encoding="ascii") as stream:
        rows = csv.writer(stream)
        rows.writerow(("time", "symbol", "position", "order", "entry", "type", "quantity",
                       "price", "profit", "commission", "swap", "fee"))
        rows.writerow((1735689600, "P3_DOGEUSDT", 1, 10, "DEAL_ENTRY_IN", "DEAL_TYPE_BUY", 10, 1, 0, 0, 0, 0))
        rows.writerow((1735689700, "P3_DOGEUSDT", 1, 11, "DEAL_ENTRY_OUT", "DEAL_TYPE_SELL", 4, 2, 4, 0, 0, 0))
        rows.writerow((1735689800, "P3_DOGEUSDT", 1, 12, "DEAL_ENTRY_OUT", "DEAL_TYPE_SELL", 6, 2, 6, 0, 0, 0))


def test_actual_deal_export_pipeline_costs_partials_and_trade_pairing(tmp_path):
    path = tmp_path / "test.deals.csv"
    _write_deals(path)
    trades, cash, unclosed = trade_outcomes(path, {"10": "same_setup"}, fee_bps=10, slippage_bps=5)
    assert unclosed == 0
    assert trades == [Trade("P3_DOGEUSDT", 1735689600, 1735689800, "same_setup", 10, pytest.approx(0.045))]
    result = metrics(trades, cash, 1000, date(2025, 1, 1), date(2025, 1, 4))
    assert result["net"] == pytest.approx(9.955)
    assert result["max_drawdown_percent"] == pytest.approx(0.0015)
    original = {"symbol": "DOGEUSDT", "variant": "original", "segment": "all",
                "start": "2025-01-01", "end_exclusive": "2025-01-04", "trades": trades,
                "cashflows": cash, "rejected": set(), "metrics": result}
    strict = {**original, "variant": "combined_hard", "trades": [], "cashflows": [],
              "rejected": {"same_setup", "other"},
              "metrics": metrics([], [], 1000, date(2025, 1, 1), date(2025, 1, 4))}
    summary, _ = summarize([original, strict], 1000)
    assert summary[1]["false_rejection_percent"] == 50


_LONG_SEQUENCE = [(105, 110, 100, 105)] * 3 + [
    (105, 109, 97, 103),
    (103, 110, 103, 109),
    (109, 113, 109, 112),
    (112, 117, 112, 116),
    (115, 117, 111, 113),
    (113, 115, 112, 113),
]
_SHORT_SEQUENCE = [(300 - o, 300 - low, 300 - high, 300 - c) for o, high, low, c in _LONG_SEQUENCE]


def test_short_price_sequence_matches_mirrored_long_and_requires_closed_retrace():
    price = PriceConfig(lookback=3, swing_span=2, minimum_displacement_atr=0.35, stop_buffer_bps=0)

    def scan(sequence, sides=("long", "short")):
        bars = tuple(Bar(str(i * 60), *prices, 1) for i, prices in enumerate(sequence))
        return find_opportunities(Market({}, bars, (1,) * len(bars), 0, 60), "TESTUSDT", price, sides=sides)

    long, = scan(_LONG_SEQUENCE)
    short, = scan(_SHORT_SEQUENCE)
    assert (long.side, short.side) == ("long", "short")
    assert long.time == short.time == 8 * 60
    assert short.windows == long.windows
    assert short.stop == 300 - long.stop
    assert short.key == long.key.replace("|buy|", "|sell|")
    assert not scan(_SHORT_SEQUENCE[:7])
    assert not scan(_SHORT_SEQUENCE, ("long",))


@pytest.mark.parametrize(
    "minutes, close, closed_at, costs",
    [
        ([(60, 100, 104, 83, 90)], 84.0, 60, (10, 5)),
        ([(60, 100, 113, 83, 90)], 110.5, 60, (0, 0)),
        ([(60, 100, 104, 90, 99), (120, 114, 116, 113, 115)], 114, 120, (0, 0)),
        ([(60, 100, 104, 90, 99), (180, 98, 102, 97, 101)], 98, 180, (0, 0)),
        ([(60, 100, 104, 90, 99)], 99, 120, (0, 0)),
    ],
)
def test_short_fills_use_signed_profit_and_buy_to_close(tmp_path, minutes, close, closed_at, costs):
    bars = {stamp: Bar(str(stamp), o, high, low, c, 1) for stamp, o, high, low, c in minutes}
    market = Market(bars, (), (), 0, 60)
    candidate = Opportunity("TESTUSDT|sell|0|0|0", 60, 0, 110.1, 5, {}, "short")
    fee, slippage = costs
    replay(market, "TESTUSDT", [candidate], 60, max(bars) + 60,
           PriceConfig(risk_fraction=0.1), VolumeConfig(), {}, 1000, fee, slippage, 0.5, 0.1,
           0.1, 5, 100, tmp_path, "short", product="linear")
    ledger = tmp_path / "short.deals.csv"
    with ledger.open(newline="") as stream:
        opened, closed = list(csv.DictReader(stream))
    assert opened["type"] == "DEAL_TYPE_SELL"
    assert closed["type"] == "DEAL_TYPE_BUY"
    assert float(closed["price"]) == close
    trades, _, unclosed = trade_outcomes(ledger, {}, fee, slippage)
    trade, = trades
    quantity = float(opened["quantity"])
    assert quantity == (9.2 if fee else 9.5)
    assert (trade.side, trade.closed, unclosed) == ("short", closed_at, 0)
    assert trade.gross == pytest.approx((100 - close) * quantity)
    assert trade.cost == pytest.approx(quantity * (100 + close) * (fee + slippage) / 10_000)


def test_cli_runs_both_perpetual_directions_and_blocks_spot_shorts(tmp_path):
    date_start = date(2026, 10, 1)
    start = historical.epoch_ms(date_start) // 1000
    history = tmp_path / "history"
    history.mkdir()
    manifest = {
        "format": "po3_bybit_history_v1", "product": "linear", "quote": "USDT",
        "start": str(date_start), "end_exclusive": "2026-10-02", "symbols": {},
        "universe_note": "Synthetic fixture", "missing_or_ambiguous_symbols": [],
    }
    for symbol, sequence in (("TESTLONGUSDT", _LONG_SEQUENCE), ("TESTSHORTUSDT", _SHORT_SEQUENCE)):
        native = "P3_" + symbol
        candles = "".join(
            f"{start + i * 60},{o},{high},{low},{c},1,1\n" for i, (o, high, low, c) in enumerate(sequence)
        ).encode("ascii")
        (history / f"{native}.history.csv").write_bytes(candles)
        manifest["symbols"][symbol] = {
            "status": "ready", "native_symbol": native, "history_sha256": hashlib.sha256(candles).hexdigest(),
            "tick_size": "0.01", "quantity_step": "0.001", "minimum_quantity": "0.001",
            "contract_type": "LinearPerpetual", "settle_coin": "USDT",
        }
    (history / "history.json").write_text(json.dumps(manifest), encoding="utf-8")
    parameters = tmp_path / "params.json"
    parameters.write_text(json.dumps({"lookback": 3, "minimum_displacement_atr": 0.35}), encoding="utf-8")
    args = [
        "run", "--history", str(history), "--period", "M1", "--parameters", str(parameters),
        "--variants", "original", "--fee-bps", "0", "--slippage-bps", "0",
    ]
    output = tmp_path / "linear"
    assert main([*args, "--output", str(output)]) == 0
    performance = json.loads((output / "performance.json").read_text())
    assert performance["experiment"]["side"] == "both"
    comparison, = performance["comparison"]
    assert (comparison["trades"], comparison["long_trades"], comparison["short_trades"]) == (2, 1, 1)
    assert (output / "performance.pdf").is_file()
    short_output = tmp_path / "short_only"
    assert main([*args, "--output", str(short_output), "--side", "short"]) == 0
    result, = json.loads((short_output / "performance.json").read_text())["comparison"]
    assert (result["long_trades"], result["short_trades"]) == (0, 1)

    manifest["symbols"]["TESTLONGUSDT"]["contract_type"] = "LinearFutures"
    (history / "history.json").write_text(json.dumps(manifest), encoding="utf-8")
    perpetual_output = tmp_path / "perpetual_only"
    assert main([*args, "--output", str(perpetual_output)]) == 0
    audited = json.loads((perpetual_output / "runs.json").read_text())
    assert audited["symbols"] == ["TESTSHORTUSDT"]
    assert audited["excluded_unsupported_contracts"] == ["TESTLONGUSDT"]

    manifest["product"] = "spot"
    (history / "history.json").write_text(json.dumps(manifest), encoding="utf-8")
    spot_output = tmp_path / "spot"
    with pytest.raises(ValueError, match="short replay requires linear"):
        main([*args, "--output", str(spot_output), "--side", "both"])
    assert not spot_output.exists()


def test_missing_replay_creates_pdf_without_fabricated_trades(tmp_path):
    pytest.importorskip("reportlab")
    from pypdf import PdfReader

    path = tmp_path / "runs.json"
    path.write_text(json.dumps({
        "format": "po3_bybit_replay_v1", "model": "Bybit Spot offline", "runs": [],
        "replay_error": "history unavailable in fixture",
        "deposit_per_symbol": 1000, "fee_bps_per_side": 10, "slippage_bps_per_side": 5,
        "configurations": VOLUME_VARIANTS, "base_inputs": {}, "history": {
            "product": "spot", "quote": "USDT", "start": "2025-01-01", "end_exclusive": "2025-01-04",
            "universe_note": "Snapshot", "symbols": {}, "missing_or_ambiguous_symbols": [],
        },
    }), encoding="utf-8")
    output = generate_report(path, tmp_path / "report.pdf")
    pages = "\n".join(page.extract_text() for page in PdfReader(output).pages)
    assert "No trading performance was measured." in pages
    assert "history unavailable in fixture" in pages
    assert "combined hard" in pages
