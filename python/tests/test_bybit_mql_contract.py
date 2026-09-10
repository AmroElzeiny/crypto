from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8-sig")


def function_slice(source: str, signature: str, next_signature: str) -> str:
    start = source.index(signature)
    end = source.index(next_signature, start + len(signature))
    return source[start:end]


def test_explicit_venue_and_python_manifest_are_scan_authority() -> None:
    config = read("MT5_PO3_Codex Include/Config.mqh")
    ea = read("MT5_PO3_Codex Experts/PO3_AIGate_ScannerEA.mq5")
    scanner = read("MT5_PO3_Codex Include/MarketWatchScanner.mqh")
    assert "InpExecutionVenue = PO3_EXECUTION_MT5" in config
    assert "g_bybit_bridge.LoadScanSnapshot" in ea
    assert "g_bybit_bridge.ValidateVenueSelection" in ea
    assert "execution_venue_authority_mismatch" in read("MT5_PO3_Codex Include/BybitBridge.mqh")
    authoritative = function_slice(scanner, "void RefreshAuthoritative", "int Total()")
    assert "SymbolsTotal" not in authoritative and "SymbolName" not in authoritative
    assert "_AddEligible(symbols[i]" in authoritative
    assert "m_scan_manifest = m_manifest" in read("MT5_PO3_Codex Include/BybitBridge.mqh")
    assert "g_bybit_bridge.EndScanSnapshot" in ea


def test_custom_symbol_bridge_has_history_ticks_metadata_and_fail_closed_checks() -> None:
    bridge = read("MT5_PO3_Codex Include/BybitBridge.mqh")
    for contract in (
        "CustomSymbolCreate", "CustomRatesReplace", "CustomRatesUpdate", "CustomTicksAdd",
        "SYMBOL_TRADE_TICK_SIZE", "SYMBOL_VOLUME_STEP", "SYMBOL_VOLUME_MIN", "SYMBOL_VOLUME_MAX",
        "min_notional", "live_market_update_out_of_order", "live_market_data_stale_or_clock_invalid",
        "derived_strategy_history_insufficient", "service_instance_id",
    ):
        assert contract in bridge


def test_bybit_execution_branch_cannot_reach_ctrade_or_mt5_account_sizing() -> None:
    engine = read("MT5_PO3_Codex Include/TradeEngine.mqh")
    bybit = function_slice(engine, "bool _PlaceBybitSpot", "bool _PlaceMarket")
    assert "m_trade." not in bybit
    assert "AccountInfo" not in bybit
    assert "CalcDesiredRiskMoney" not in bybit
    assert "CalcVolumeForRisk" not in bybit
    assert "QueueOpenLimit" in bybit
    place_start = engine.index("bool _PlaceMarket")
    branch = engine.index("return _PlaceBybitSpot(p)", place_start)
    first_mt5_account_gate = engine.index("_ShouldSkipForGlobalOpenPositions", branch)
    first_ctrade = engine.index("m_trade.Buy(", branch)
    assert branch < first_mt5_account_gate < first_ctrade


def test_mt5_order_position_rollover_and_account_recovery_are_disabled_for_bybit() -> None:
    engine = read("MT5_PO3_Codex Include/TradeEngine.mqh")
    ea = read("MT5_PO3_Codex Experts/PO3_AIGate_ScannerEA.mq5")
    assert "if(InpExecutionVenue == PO3_EXECUTION_BYBIT) return;" in function_slice(
        engine, "void MaintainOrders()", "void ObserveChartTick"
    )
    assert "if(InpExecutionVenue == PO3_EXECUTION_BYBIT) return;" in function_slice(
        engine, "void MaintainPositions()", "void _MaintainPositionsBody"
    )
    assert "if(InpExecutionVenue == PO3_EXECUTION_MT5){\n      CTrade tmp;" in ea
    assert "if(InpExecutionVenue == PO3_EXECUTION_MT5)\n         _RecoverManagedExposureOnInit();" in engine
