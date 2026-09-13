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
    config = read("CRYPTO_PO3_Codex Include/Config.mqh")
    ea = read("CRYPTO_PO3_Codex Experts/PO3_AIGate_ScannerEA.mq5")
    scanner = read("CRYPTO_PO3_Codex Include/MarketWatchScanner.mqh")
    assert "InpExecutionVenue = PO3_EXECUTION_MT5" in config
    assert "g_bybit_bridge.LoadScanSnapshot" in ea
    assert "g_bybit_bridge.ValidateVenueSelection" in ea
    assert "execution_venue_authority_mismatch" in read("CRYPTO_PO3_Codex Include/BybitBridge.mqh")
    assert "bybit_derivative_or_credit_authority_forbidden" in read("CRYPTO_PO3_Codex Include/BybitBridge.mqh")
    authoritative = function_slice(scanner, "void RefreshAuthoritative", "int Total()")
    assert "SymbolsTotal" not in authoritative and "SymbolName" not in authoritative
    assert "_AddEligible(symbols[i]" in authoritative
    assert "m_scan_manifest = m_manifest" in read("CRYPTO_PO3_Codex Include/BybitBridge.mqh")
    assert "g_bybit_bridge.EndScanSnapshot" in ea
    assert "bool Done() const { return (m_idx>=m_total); }" in scanner


def test_custom_symbol_bridge_has_history_ticks_metadata_and_fail_closed_checks() -> None:
    bridge = read("CRYPTO_PO3_Codex Include/BybitBridge.mqh")
    for contract in (
        "CustomSymbolCreate", "CustomRatesReplace", "CustomRatesUpdate", "CustomTicksAdd",
        "SYMBOL_TRADE_TICK_SIZE", "SYMBOL_VOLUME_STEP", "SYMBOL_VOLUME_MIN", "SYMBOL_VOLUME_MAX",
        "min_notional", "live_market_update_out_of_order", "live_market_data_stale_or_clock_invalid",
        "derived_strategy_history_insufficient", "service_instance_id", "m_cache_last_ticker_ms",
        "InpBybitClockSkewToleranceSec", "_FreshTimestamp", "D'3000.12.31 23:59:59'",
    ):
        assert contract in bridge


def test_quote_has_its_own_clock_across_the_bridge_contract() -> None:
    """Spot best bid/ask arrives on orderbook.1, so it cannot ride the ticker clock."""

    bridge = read("CRYPTO_PO3_Codex Include/BybitBridge.mqh")
    market = (ROOT / "python" / "bybit_spot" / "market_data.py").read_text(encoding="utf-8")
    service = (ROOT / "python" / "bybit_spot" / "service.py").read_text(encoding="utf-8")

    # Python publishes the quote clock and subscribes to the only topic that carries it.
    assert '"last_quote_ms": state.last_quote_ms' in market
    assert "def on_orderbook(" in market
    assert 'f"orderbook.1.{row.instrument.symbol}"' in service
    assert 'topic.startswith("orderbook.1.")' in service

    # MQL keeps a separate cache slot for it, and staleness/ordering consult it.
    assert "m_cache_last_quote_ms" in bridge
    assert 'long quote_ms = (long)JsonGetNumber(json, "last_quote_ms", 0.0);' in bridge
    apply_live = function_slice(bridge, "bool _ApplyLive", "bool _FindItemIn")
    # R3: each clock is bounded by its own feed's contract.  The old shared
    # ``MathMin(event_ms, ticker_ms, quote_ms)`` bound contradicted Bybit's
    # documented 1-60 s kline push cadence; the split below is deliberate, and
    # the absence of the shared-minimum variable is part of the pin.
    assert "freshest_safe" not in apply_live
    assert "_FreshTimestamp(event_ms, InpBybitKlineMaxAgeSec)" in apply_live
    assert 'reason = "live_market_kline_stale_or_clock_invalid";' in apply_live
    assert "_FreshTimestamp(ticker_ms, InpBybitManifestMaxAgeSec)" in apply_live
    assert "_FreshTimestamp(quote_ms, InpBybitManifestMaxAgeSec)" in apply_live
    assert "m_cache_last_quote_ms[cache] > quote_ms" in apply_live
    # The tick is stamped with the quote's clock, not the ticker's.
    assert "if(quote_ms > m_cache_last_quote_ms[cache]){" in apply_live
    assert "ticks[0].time_msc = quote_ms;" in apply_live
    assert "ticks[0].time_msc = ticker_ms;" not in apply_live
    # A service restart and a fresh cache slot both zero the quote clock.
    assert apply_live.index("CustomTicksAdd") < apply_live.index("m_cache_last_quote_ms[cache] = quote_ms;")
    assert bridge.count("m_cache_last_quote_ms[i] = 0;") == 1
    assert bridge.count("m_cache_last_quote_ms[n] = 0;") == 1


def test_bybit_execution_branch_cannot_reach_ctrade_or_mt5_account_sizing() -> None:
    engine = read("CRYPTO_PO3_Codex Include/TradeEngine.mqh")
    bybit = function_slice(engine, "bool _PlaceBybitSpot", "bool _PlaceMarket")
    assert "m_trade." not in bybit
    assert "AccountInfo" not in bybit
    assert "CalcDesiredRiskMoney" not in bybit
    assert "CalcVolumeForRisk" not in bybit
    assert "QueueOpen(" in bybit
    assert "QueueOpenLimit" not in engine  # the name asserted an intent it no longer owns
    place_start = engine.index("bool _PlaceMarket")
    branch = engine.index("return _PlaceBybitSpot(p)", place_start)
    first_mt5_account_gate = engine.index("_ShouldSkipForGlobalOpenPositions", branch)
    first_ctrade = engine.index("m_trade.Buy(", branch)
    assert branch < first_mt5_account_gate < first_ctrade


def test_bybit_entry_intent_mirrors_the_mt5_market_ok_rule() -> None:
    """MARKET is genuine MT5 intent; the limit drift guard binds limits only."""

    engine = read("CRYPTO_PO3_Codex Include/TradeEngine.mqh")
    bridge = read("CRYPTO_PO3_Codex Include/BybitBridge.mqh")
    bybit = function_slice(engine, "bool _PlaceBybitSpot", "bool _PlaceMarket")
    market = function_slice(engine, "bool _PlaceMarket", "bool _CandleConfirmOk")
    # The identical rule text must appear in both placement paths.
    rule = "double market_tol_r = MathMax(InpMarketEntryToleranceR, InpEntryZoneToleranceR);"
    micro = "if(_IsMicroFamily(p)) market_tol_r = MathMax(market_tol_r, InpMicroMarketEntryToleranceR);"
    assert rule in bybit and rule in market
    assert micro in bybit and micro in market
    assert "bool market_ok = (adverse_drift <= market_tol);" in bybit
    # The pre-existing limit guard survives, but only on the limit branch.
    guard = bybit.index("bybit_limit_entry_adverse_drift_exceeded")
    assert bybit.index("bool market_ok =") < bybit.index("else {") < guard
    assert "bybit_market_entry_price_outside_protection_geometry" in bybit
    assert "[bybit_entry_intent]" in bybit and "basis=mt5_market_ok_rule" in bybit
    assert "BYBIT_SPOT_MARKET_BUY" in bybit and "BYBIT_SPOT_LIMIT_BUY" in bybit
    assert 'order_type=" + bybit_order_type' in bybit
    # MQL never sends a quantity; Python owns sizing from the Bybit wallet.
    assert '"qty"' not in bridge and "JsonKVNum(\"quantity\"" not in bridge
    assert 'JsonKVStr("order_type", order_type)' in bridge
    assert 'if(is_market) json += JsonKVNum("max_entry_price"' in bridge
    assert "bybit_market_entry_tolerance_invalid" in bridge


def test_bybit_asset_and_cost_metadata_do_not_fall_back_to_mt5_inference() -> None:
    config = read("CRYPTO_PO3_Codex Include/Config.mqh")
    engine = read("CRYPTO_PO3_Codex Include/TradeEngine.mqh")
    pair = function_slice(engine, "bool _ExtractFxPair", "string _AssetClassForSymbol")
    asset = function_slice(engine, "string _AssetClassForSymbol", "string _UsdExposureKey")
    costs = function_slice(engine, "void _EstimateExecutionCosts", "double _ExecutionRR2")
    assert "SYMBOL_CURRENCY_BASE" in pair and "SYMBOL_CURRENCY_PROFIT" in pair
    assert 'InpExecutionVenue == PO3_EXECUTION_BYBIT) return "crypto"' in asset
    assert "BYBIT_SPOT_COST_MODEL_VERSION" in config
    assert "? BYBIT_SPOT_COST_MODEL_VERSION" in costs


def test_mt5_order_position_rollover_and_account_recovery_are_disabled_for_bybit() -> None:
    engine = read("CRYPTO_PO3_Codex Include/TradeEngine.mqh")
    ea = read("CRYPTO_PO3_Codex Experts/PO3_AIGate_ScannerEA.mq5")
    assert "if(InpExecutionVenue == PO3_EXECUTION_BYBIT) return;" in function_slice(
        engine, "void MaintainOrders()", "void ObserveChartTick"
    )
    assert "if(InpExecutionVenue == PO3_EXECUTION_BYBIT) return;" in function_slice(
        engine, "void MaintainPositions()", "void _MaintainPositionsBody"
    )
    assert "if(InpExecutionVenue == PO3_EXECUTION_MT5){\n      CTrade tmp;" in ea
    assert "if(InpExecutionVenue == PO3_EXECUTION_MT5)\n         _RecoverManagedExposureOnInit();" in engine
