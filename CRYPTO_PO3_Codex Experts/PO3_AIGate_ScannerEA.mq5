//+------------------------------------------------------------------+
//| PO3_AIGate_ScannerEA.mq5                                          |
//| Single-chart EA scanning all Market Watch symbols every X minutes |
//| and maintaining watchlist + penalties continuously.               |
//+------------------------------------------------------------------+
#property strict
#property version   "5.00"

#include <Trade/Trade.mqh>
// This fork deploys under its own terminal namespace.  Include\MT5_PO3_Codex
// in the shared FxPro terminal is the sibling MT5 fork's live build.
#include "../../Include/CRYPTO_PO3_Codex/Config.mqh"
#include "../../Include/CRYPTO_PO3_Codex/MarketWatchScanner.mqh"
#include "../../Include/CRYPTO_PO3_Codex/TradeEngine.mqh"

CTradeEngine         g_engine;
CMarketWatchScanner  g_scanner;
CBybitBridge         g_bybit_bridge;

datetime g_next_scan_time = 0;
bool     g_scan_active = false;
datetime g_last_ai_pause_log = 0;
datetime g_last_busy_pause_log = 0;
datetime g_last_persist_time = 0;
datetime g_tester_start_sim_time = 0;
bool     g_tester_live_wait_duration_warning_logged = false;
// Scan timing and bridge journaling (see _NextScanTime and OnTimer).
ulong    g_scan_started_ms = 0;
long     g_scan_slot_lag_sec = 0;
string   g_last_bridge_reason = "";
datetime g_last_bridge_reason_log = 0;
datetime g_last_import_hold_slot = 0;

bool _ShouldJournalEA() {
   if(!InpVerboseJournal) return false;
   if(InpJournalTesterOnly && !MQLInfoInteger(MQL_TESTER)) return false;
   return true;
}

void _JournalEA(const string msg) {
   if(!_ShouldJournalEA()) return;
   Print("[PO3_AIGate] ", msg);
}

// The first scan slot strictly after ``now`` (a TimeLocal value).
// Aligned, slots sit InpScanBoundaryDelaySec after every InpScanIntervalMinutes
// boundary of the UTC clock -- hh:00:20, hh:15:20, hh:30:20 and hh:45:20 for
// 15/20 -- the clock the Bybit service refreshes its universe on.  The delay
// lets the boundary's entry-timeframe bar close and reach the custom symbols
// first.  The boundary is found on TimeGMT, because the terminal's own zone can
// sit at any offset, and handed back as TimeLocal for the scheduler.  A scan
// that overruns its interval moves to the next free slot instead of starting
// back-to-back.  Unaligned keeps the old "one interval after now".
datetime _NextScanTime(const datetime now) {
   long interval = (long)MathMax(1, InpScanIntervalMinutes) * 60;
   if(!InpScanAlignToIntervalBoundary) return (datetime)((long)now + interval);
   long delay = (long)InpScanBoundaryDelaySec;
   if(delay < 0) delay = 0;
   if(delay > interval - 1) delay = interval - 1;
   // Zone offsets are whole minutes; rounding removes the second that can tick
   // over between the two clock reads.
   long local_minus_gmt = (long)MathRound((double)((long)TimeLocal() - (long)TimeGMT()) / 60.0) * 60;
   long gmt_now = (long)now - local_minus_gmt;
   long next_gmt = ((gmt_now - delay) / interval + 1) * interval + delay;
   return (datetime)(next_gmt + local_minus_gmt);
}

bool _TesterLiveAiWaitMode() {
   return (MQLInfoInteger(MQL_TESTER) && InpUseAI && InpAiWaitInTester && InpTesterAiMode == TESTER_AI_LIVE_WAIT_DEBUG);
}

string _TesterAiModeName(const TesterAiMode mode) {
   if(mode == TESTER_AI_BOOTSTRAP_RULE_ONLY) return "TESTER_AI_BOOTSTRAP_RULE_ONLY";
   if(mode == TESTER_AI_LIVE_WAIT_DEBUG) return "TESTER_AI_LIVE_WAIT_DEBUG";
   if(mode == TESTER_AI_CACHE_ONLY) return "TESTER_AI_CACHE_ONLY";
   if(mode == TESTER_AI_RECORD_ONLY) return "TESTER_AI_RECORD_ONLY";
   return "TESTER_AI_UNKNOWN";
}

string _TesterAiModeLabel(const TesterAiMode mode) {
   if(mode == TESTER_AI_BOOTSTRAP_RULE_ONLY) return "bootstrap_rule_only";
   if(mode == TESTER_AI_CACHE_ONLY) return "cache_only";
   if(mode == TESTER_AI_RECORD_ONLY) return "record_only";
   if(mode == TESTER_AI_LIVE_WAIT_DEBUG) return "live_wait_debug";
   return "unknown";
}

string _TesterAiModeLabel() {
   return _TesterAiModeLabel(InpTesterAiMode);
}

bool _EffectivePauseScanWhilePendingAI() {
   if(_TesterLiveAiWaitMode()) return true;
   return InpPauseScanWhilePendingAI;
}

bool _ShouldPauseScanForAI() {
   if(!g_engine.HasPendingAI()) return false;
   if(_EffectivePauseScanWhilePendingAI()) return true;
   int cap = MathMax(0, InpMaxPendingAiRequests);
   return (cap > 0 && g_engine.PendingAIRequestCount() >= cap);
}

bool _WaitForPendingAIInTester() {
   if(!MQLInfoInteger(MQL_TESTER)) return false;
   if(!InpAiWaitInTester) return false;
   if(!g_engine.HasPendingAI()) return false;

   string req_ids = g_engine.PendingAIRequestIds();
   bool snapshot_saved = g_engine.PendingAISnapshotSaved();
   int poll_ms = MathMax(50, InpAiWaitPollMs);
   int progress_ms = MathMax(1000, InpAiWaitSliceSeconds * 1000);
   int timeout_ms = MathMax(1000, InpAiWaitTimeoutRealMin * 60 * 1000);
   ulong started_ms = g_engine.PendingAIOldestWallStartMs();
   if(started_ms == 0) started_ms = (ulong)GetTickCount64();
   ulong deadline_ms = started_ms + (ulong)timeout_ms;
   ulong next_progress_ms = (ulong)progress_ms;
   int timeout_total_before = g_engine.TesterAiWaitTimeoutTotal();

   g_engine.NoteTesterAiWaitStarted();
   _JournalEA("[tester_ai_wait_started] request_id=" + req_ids
              + " wall_start_ms=" + IntegerToString((long)started_ms)
              + " timeout_ms=" + IntegerToString(timeout_ms)
              + " deadline_ms=" + IntegerToString((long)deadline_ms)
              + " pause_scan=true"
              + " snapshot_saved=" + (snapshot_saved ? "true" : "false")
              + " pending_candidates=" + IntegerToString(g_engine.PendingAICount())
              + " requests=" + IntegerToString(g_engine.PendingAIRequestCount())
              + " poll_ms=" + IntegerToString(poll_ms)
              + " simulated_time=" + TimeToString(TimeCurrent(), TIME_DATE|TIME_SECONDS));

   while(g_engine.HasPendingAI() && !IsStopped()){
      ulong now_ms = (ulong)GetTickCount64();
      ulong elapsed_ms = (now_ms >= started_ms ? now_ms - started_ms : 0);
      if(elapsed_ms >= (ulong)timeout_ms) break;
      if(elapsed_ms >= next_progress_ms){
         _JournalEA("[tester_ai_wait_progress] request_id=" + req_ids
                    + " elapsed_wall_ms=" + IntegerToString((long)elapsed_ms)
                    + " remaining_wall_ms=" + IntegerToString((long)((ulong)timeout_ms - elapsed_ms))
                    + " simulated_elapsed_sec=diagnostic_only"
                    + " response_present=" + (g_engine.PendingAIResponsePresent() ? "true" : "false")
                    + " response_valid=false"
                    + " pending_candidates=" + IntegerToString(g_engine.PendingAICount())
                    + " requests=" + IntegerToString(g_engine.PendingAIRequestCount())
                    + " pause_scan=true");
         next_progress_ms += (ulong)progress_ms;
      }
      int sleep_ms = (int)MathMin((long)poll_ms, (long)((ulong)timeout_ms - elapsed_ms));
      if(sleep_ms > 0) Sleep(sleep_ms);
      g_engine.ProcessPendingAI();
   }
   g_engine.ProcessPendingAI();

   ulong finished_ms = (ulong)GetTickCount64();
   ulong elapsed_final_ms = (finished_ms >= started_ms ? finished_ms - started_ms : 0);
   bool engine_timed_out = (g_engine.TesterAiWaitTimeoutTotal() > timeout_total_before);
   if(g_engine.HasPendingAI()){
      g_engine.NoteTesterAiWaitTimeout();
      _JournalEA("[tester_ai_wait_completed] request_id=" + req_ids
                 + " result=timeout"
                 + " elapsed_wall_ms=" + IntegerToString((long)elapsed_final_ms)
                 + " configured_timeout_ms=" + IntegerToString(timeout_ms));
   } else if(engine_timed_out){
      _JournalEA("[tester_ai_wait_completed] request_id=" + req_ids
                 + " result=timeout"
                 + " elapsed_wall_ms=" + IntegerToString((long)elapsed_final_ms)
                 + " configured_timeout_ms=" + IntegerToString(timeout_ms));
   } else {
      g_engine.NoteTesterAiWaitCompleted();
      _JournalEA("[tester_ai_wait_completed] request_id=" + req_ids
                 + " result=response_applied"
                 + " elapsed_wall_ms=" + IntegerToString((long)elapsed_final_ms)
                 + " configured_timeout_ms=" + IntegerToString(timeout_ms));
      _JournalEA("[tester_ai_wait] scan_resumed req_id=" + req_ids);
   }
   return !g_engine.HasPendingAI();
}

int OnInit() {
   if(!PO3StageVolumeInputsValid()){
      Print("[PO3_STAGE_VOLUME] invalid executed-volume inputs");
      return INIT_PARAMETERS_INCORRECT;
   }
   Print("[PO3_AIGate] ENGINE_VERSION=", ENGINE_VERSION, " input_schema=", ENGINE_INPUT_SCHEMA);
   Print("[PO3_AIGate] [contract_compatibility] compatible=awaiting_python_request_validation",
         " manifest_hash=", PO3ContractManifestHash(),
         " mql_schema=", AI_DECISION_SCHEMA_VERSION,
         " engine_version=", ENGINE_VERSION);
   Print("[PO3_AIGate] Exclusive model mode: ", (InpOnlyBreakerRetestVirginStrongOrigin ? "ON" : "OFF"));
   Print("[PO3_AIGate] Exclusive model: breaker_retest + virgin_fvg + strong_origin");
   Print("[PO3_AIGate] Strong origin min score: ", DoubleToString(InpStrongOriginMinScore, 2));
   if(MQLInfoInteger(MQL_TESTER)){
      Print("[PO3_AIGate] [tester_ai_mode] raw_value=", IntegerToString((int)InpTesterAiMode),
            " raw_name=", _TesterAiModeName(InpTesterAiMode),
            " effective_name=", _TesterAiModeName(InpTesterAiMode),
            " allow_live_wait_debug_trading=", (InpTesterAllowLiveWaitDebugTrading ? "true" : "false"));
   }
   if(!g_bybit_bridge.Init()) return INIT_FAILED;
   string venue_contract_reason = "";
   if(!g_bybit_bridge.ValidateVenueSelection(venue_contract_reason)){
      Print("[PO3_AIGate] [startup_reject] reason=", venue_contract_reason);
      return INIT_FAILED;
   }
   if(!g_engine.Init()) return INIT_FAILED;

   EventSetTimer(InpTimerTickSeconds);

   g_next_scan_time = TimeLocal(); // start immediately
   g_last_persist_time = TimeLocal();
   g_tester_start_sim_time = TimeCurrent();
   g_tester_live_wait_duration_warning_logged = false;
   g_scan_active = false;
   bool effective_pause = _EffectivePauseScanWhilePendingAI();
   if(_TesterLiveAiWaitMode() && !InpPauseScanWhilePendingAI){
      _JournalEA("[tester_ai_wait] forcing_pause_scan_while_pending_ai=true"
                 + " reason=tester_live_ai_sync raw_input_pause=false effective_pause=true");
   }
   if(MQLInfoInteger(MQL_TESTER)){
      string tester_mode = _TesterAiModeLabel();
      _JournalEA("[tester_ai_mode] raw_value=" + IntegerToString((int)InpTesterAiMode)
                 + " raw_name=" + _TesterAiModeName(InpTesterAiMode)
                 + " effective_name=" + _TesterAiModeName(InpTesterAiMode)
                 + " allow_live_wait_debug_trading=" + (InpTesterAllowLiveWaitDebugTrading ? "true" : "false"));
      _JournalEA("[tester_ai_workflow] clean_backtest_requires_cache_replay=true");
      _JournalEA("[tester_ai_workflow] Step 1: run RECORD_ONLY to export requests.");
      _JournalEA("[tester_ai_workflow] Step 2: run python ai_gate.py / batch processor to fill cache.");
      _JournalEA("[tester_ai_workflow] Step 3: rerun with CACHE_ONLY and InpTesterAiCache=true.");
      if(InpTesterAiMode == TESTER_AI_BOOTSTRAP_RULE_ONLY){
         _JournalEA("[tester_ai_mode] bootstrap_rule_only=true live_ai_calls=false wall_clock_wait=false simulated_trading=true tester_only=true");
      } else if(InpTesterAiMode == TESTER_AI_CACHE_ONLY){
         _JournalEA("[tester_ai_mode] mode=cache_only"
                    + " cache_enabled=" + (InpTesterAiCache ? "true" : "false")
                    + " live_ai_calls=false backtest_safe=true");
         if(!InpTesterAiCache)
            _JournalEA("[runtime_input_mismatch] field=InpTesterAiCache expected=true actual=false reason=cache_only_requires_cache");
      } else if(InpTesterAiMode == TESTER_AI_RECORD_ONLY){
         _JournalEA("[tester_ai_mode] mode=record_only cache_lookup=false cache_export=true live_ai_calls=false trading=false backtest_safe=true");
      } else {
         _JournalEA("[tester_ai_mode] mode=live_wait_debug warning=tester_live_ai_wait_not_backtest_safe"
                    + " allow_trading=" + (InpTesterAllowLiveWaitDebugTrading ? "true" : "false")
                    + " default_action=" + (InpTesterAllowLiveWaitDebugTrading ? "trade_only_if_sim_age_safe" : "record_response_do_not_trade"));
      }
      _JournalEA("[runtime_inputs] InpTesterAiCache=" + (InpTesterAiCache ? "true" : "false"));
      _JournalEA("[runtime_inputs] InpTesterAiMode=" + tester_mode);
      _JournalEA("[runtime_inputs] InpTesterAllowLiveWaitDebugTrading=" + (InpTesterAllowLiveWaitDebugTrading ? "true" : "false"));
      _JournalEA("[runtime_inputs] InpFallbackRR2=" + DoubleToString(InpFallbackRR2, 4));
      _JournalEA("[runtime_inputs] InpMaxTargetAtrMult=" + DoubleToString(InpMaxTargetAtrMult, 4));
      _JournalEA("[runtime_inputs] InpMaxTargetAdrFrac=" + DoubleToString(InpMaxTargetAdrFrac, 4));
      _JournalEA("[runtime_inputs] runtime_input_hash=" + g_engine.RuntimeInputHash());
   }
   _JournalEA("[ai_mode] tester=" + (MQLInfoInteger(MQL_TESTER) ? "true" : "false")
              + " live_ai_wait=" + (_TesterLiveAiWaitMode() ? "true" : "false")
              + " effective_pause_scan_while_pending_ai=" + (effective_pause ? "true" : "false"));
   _JournalEA("EA initialized timer=" + IntegerToString(InpTimerTickSeconds)
              + "s scan_interval=" + IntegerToString(InpScanIntervalMinutes)
              + "m scan_all=" + (InpScanAllMarketWatch ? "true" : "false")
              + " effective_htf=" + EnumToString(PO3EffectiveHTF())
              + " effective_entry_tf=" + EnumToString(PO3EffectiveEntryTF())
              + " effective_confirm_tf=" + EnumToString(PO3EffectiveConfirmTF())
              + " preset_tf_override=" + (InpPresetOverridesTimeframes ? "true" : "false")
              + " pause_for_ai=" + (effective_pause ? "true" : "false")
              + " raw_pause_for_ai=" + (InpPauseScanWhilePendingAI ? "true" : "false")
              + " pending_ai_cap=" + IntegerToString(InpMaxPendingAiRequests));
   _JournalEA("[scan_schedule] aligned=" + (InpScanAlignToIntervalBoundary ? "true" : "false")
              + " clock=utc interval_min=" + IntegerToString(MathMax(1, InpScanIntervalMinutes))
              + " boundary_delay_sec=" + IntegerToString(InpScanBoundaryDelaySec)
              + " bybit_import_hold_max_sec=" + IntegerToString(InpScanWaitForBybitImportsMaxSec)
              + " first_scan=immediate"
              + " first_aligned_slot=" + TimeToString(_NextScanTime(TimeLocal()), TIME_DATE|TIME_SECONDS));
   Print("[PO3_AIGate] [execution_venue] venue=",
         (InpExecutionVenue == PO3_EXECUTION_BYBIT ? "BYBIT" : "MT5"),
         " bybit_category=", (InpExecutionVenue == PO3_EXECUTION_BYBIT ? "spot" : "disabled"),
         " mt5_broker_orders_enabled=", (InpExecutionVenue == PO3_EXECUTION_MT5 ? "true" : "false"));

   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason) {
   EventKillTimer();
   g_engine.Deinit();
}

void OnTradeTransaction(const MqlTradeTransaction &trans,
                        const MqlTradeRequest &request,
                        const MqlTradeResult &result) {
   g_engine.HandleTradeTransaction(trans);
}

void _StartScan() {
   g_scan_started_ms = GetTickCount64();
   g_scan_slot_lag_sec = (long)(TimeLocal() - g_next_scan_time);
   string tester_symbols = (MQLInfoInteger(MQL_TESTER) ? InpTesterSymbols : "");
   if(InpExecutionVenue == PO3_EXECUTION_BYBIT){
      string snapshot[];
      string manifest_reason = "";
      if(!g_bybit_bridge.LoadScanSnapshot(snapshot, manifest_reason)){
         ArrayResize(snapshot, 0);
         _JournalEA("[scanner_universe] authority=bybit_manifest result=blocked reason=" + manifest_reason);
      }
      g_scanner.RefreshAuthoritative(snapshot, PO3EffectiveEntryTF());
   } else {
      g_scanner.Refresh(InpScanAllMarketWatch, _Symbol, tester_symbols, PO3EffectiveEntryTF());
   }
   g_engine.BeginScan();
   g_scan_active = true;
   _JournalEA("[scanner_universe]"
              + " requested_scan_all=" + (InpScanAllMarketWatch ? "true" : "false")
              + " market_watch_symbols_detected=" + IntegerToString(g_scanner.MarketWatchDetected())
              + " eligible_symbols=" + IntegerToString(g_scanner.Total())
              + " tester_symbols_available=" + IntegerToString(g_scanner.TesterSymbolsAvailable())
              + " final_scan_symbols=" + IntegerToString(g_scanner.Total())
              + " explicit_tester_symbols=" + (StringLen(tester_symbols) > 0 ? tester_symbols : "<none>")
              + " excluded_count=" + IntegerToString(g_scanner.ExcludedCount())
              + " excluded_reasons=" + (StringLen(g_scanner.ExcludedReasons()) > 0
                                         ? g_scanner.ExcludedReasons() : "none"));
   _JournalEA("scan started symbols=" + IntegerToString(g_scanner.Total())
              + " mode=" + (InpExecutionVenue == PO3_EXECUTION_BYBIT
                             ? "bybit_authoritative_manifest"
                             : (InpScanAllMarketWatch ? "market_watch" : _Symbol))
              + " slot_lag_sec=" + IntegerToString(g_scan_slot_lag_sec));
}

void _EndScan() {
   g_scan_active = false;
   if(InpExecutionVenue == PO3_EXECUTION_BYBIT) g_bybit_bridge.EndScanSnapshot();
   g_next_scan_time = _NextScanTime(TimeLocal());
   g_engine.FinalizeScan();
   if(_TesterLiveAiWaitMode() && g_engine.HasPendingAI()){
      bool resolved = _WaitForPendingAIInTester();
      if(resolved){
         g_engine.MaintainWatchlist();
         g_engine.MaintainOrders();
         g_engine.MaintainPositions();
      }
   }
   bool persist_now = !MQLInfoInteger(MQL_TESTER) || InpTesterPersistIntervalMin <= 0 ||
                      g_last_persist_time <= 0 ||
                      (TimeLocal() - g_last_persist_time) >= InpTesterPersistIntervalMin * 60;
   if(persist_now){
      g_engine.Persist();
      g_last_persist_time = TimeLocal();
   }
   long duration_ms = (g_scan_started_ms > 0 ? (long)(GetTickCount64() - g_scan_started_ms) : (long)0);
   long interval_ms = (long)MathMax(1, InpScanIntervalMinutes) * 60 * 1000;
   _JournalEA("scan finished next_scan=" + TimeToString(g_next_scan_time, TIME_MINUTES|TIME_SECONDS)
              + " next_scan_date=" + TimeToString(g_next_scan_time, TIME_DATE)
              + " duration_ms=" + IntegerToString(duration_ms)
              + " symbols=" + IntegerToString(g_scanner.Total())
              + " aligned=" + (InpScanAlignToIntervalBoundary ? "true" : "false"));
   if(duration_ms > interval_ms)
      _JournalEA("[scan_overrun] duration_ms=" + IntegerToString(duration_ms)
                 + " interval_ms=" + IntegerToString(interval_ms)
                 + " action=next_free_slot next_scan=" + TimeToString(g_next_scan_time, TIME_DATE|TIME_SECONDS));
}

void OnTimer() {
   if(InpExecutionVenue == PO3_EXECUTION_BYBIT){
      string bridge_reason = "";
      bool bridge_ready = g_bybit_bridge.Maintain(bridge_reason);
      // Maintain runs every timer tick.  A standing condition is journaled when
      // it changes and once a minute while it lasts, not once a second.
      datetime log_now = TimeLocal();
      if(!bridge_ready && StringLen(bridge_reason) > 0){
         if(bridge_reason != g_last_bridge_reason || g_last_bridge_reason_log <= 0 ||
            log_now - g_last_bridge_reason_log >= 60){
            _JournalEA("[bybit_market_bridge] ready=false reason=" + bridge_reason);
            g_last_bridge_reason = bridge_reason;
            g_last_bridge_reason_log = log_now;
         }
      } else if(bridge_ready && StringLen(g_last_bridge_reason) > 0){
         _JournalEA("[bybit_market_bridge] ready=true previous_reason=" + g_last_bridge_reason);
         g_last_bridge_reason = "";
         g_last_bridge_reason_log = 0;
      }
   }
   if(_TesterLiveAiWaitMode() && !g_tester_live_wait_duration_warning_logged &&
      g_tester_start_sim_time > 0 && InpTesterLiveWaitDebugMaxDurationHours > 0 &&
      TimeCurrent() - g_tester_start_sim_time >
         InpTesterLiveWaitDebugMaxDurationHours * 3600){
      _JournalEA("[tester_ai_mode] mode=live_wait_debug"
                 + " backtest_safe=false"
                 + " warning=test_duration_exceeds_live_wait_debug_limit"
                 + " configured_short_duration_hours=" + IntegerToString(InpTesterLiveWaitDebugMaxDurationHours)
                 + " recommended_mode=record_then_cache");
      g_tester_live_wait_duration_warning_logged = true;
   }

   // Global stop / exposure maintenance
   if(InpExecutionVenue == PO3_EXECUTION_MT5){
      CTrade tmp;
      if(EnforceGlobalStops(tmp)) return;
      g_engine.MaintainRolloverProtection();
   }

   // AI responses / watchlist / positions / penalties
   g_engine.ProcessPendingAI();
   g_engine.MaintainWatchlist();
   g_engine.MaintainOrders();
   g_engine.MaintainPositions();

   bool ai_resolved_during_wait = _WaitForPendingAIInTester();
   if(ai_resolved_during_wait){
      g_engine.MaintainWatchlist();
      g_engine.MaintainOrders();
      g_engine.MaintainPositions();
   }

   // Scan scheduler
   datetime now = TimeLocal();
   string rollover_reason = "";
   if(InpExecutionVenue == PO3_EXECUTION_MT5 && g_engine.EntryFreezeActive(rollover_reason)){
      if(g_scan_active){
         g_engine.AbortScan(rollover_reason);
         g_scan_active = false;
      }
      g_next_scan_time = _NextScanTime(now);
      if(g_last_busy_pause_log <= 0 || (now - g_last_busy_pause_log) >= 60){
         _JournalEA("scan paused by server-time rollover guard reason=" + rollover_reason);
         g_last_busy_pause_log = now;
      }
      return;
   }
   g_last_busy_pause_log = 0;

   if(_ShouldPauseScanForAI()){
      if(g_last_ai_pause_log <= 0 || (now - g_last_ai_pause_log) >= 60){
         _JournalEA("scan paused by AI backpressure pending_candidates=" + IntegerToString(g_engine.PendingAICount())
                    + " requests=" + IntegerToString(g_engine.PendingAIRequestCount())
                    + " cap=" + IntegerToString(InpMaxPendingAiRequests));
         g_last_ai_pause_log = now;
      }
      return;
   }
   g_last_ai_pause_log = 0;
   // Scan continues even with active symbol state (trades or pending orders exist)
   // System continuously evaluates all symbols for new opportunities

   if(!g_scan_active && now >= g_next_scan_time){
      // A due scan waits, briefly, for coins that are only queued behind the
      // per-tick history import budget -- at startup, or after a Python restart
      // re-published every file.  Coins not ready for any other reason do not
      // hold it, and it never waits past the limit.
      int imports_pending = (InpExecutionVenue == PO3_EXECUTION_BYBIT
                             ? g_bybit_bridge.ImportsPending() : 0);
      if(imports_pending > 0 && InpScanWaitForBybitImportsMaxSec > 0 &&
         now - g_next_scan_time < InpScanWaitForBybitImportsMaxSec){
         if(g_last_import_hold_slot != g_next_scan_time){
            _JournalEA("[scan_schedule] scan_held reason=bybit_history_imports_pending"
                       + " pending=" + IntegerToString(imports_pending)
                       + " slot=" + TimeToString(g_next_scan_time, TIME_DATE|TIME_SECONDS)
                       + " max_hold_sec=" + IntegerToString(InpScanWaitForBybitImportsMaxSec));
            g_last_import_hold_slot = g_next_scan_time;
         }
         return;
      }
      _StartScan();
   }

   if(!g_scan_active) return;

   int processed = 0;
   while(processed < InpMaxSymbolsPerTick){
      string sym;
      if(!g_scanner.Next(sym)) break;

      if(InpExecutionVenue == PO3_EXECUTION_BYBIT){
         string ready_reason = "";
         if(!g_bybit_bridge.EntryReady(sym, ready_reason)){
            _JournalEA("[bybit_market_bridge] symbol=" + sym + " executable=false reason=" + ready_reason);
            processed++;
            continue;
         }
      }

      // Evaluate symbol and let the engine rank candidates across the full scan.
      g_engine.EvaluateSymbol(sym);
      if(_TesterLiveAiWaitMode() && g_engine.HasPendingAI()){
         bool resolved = _WaitForPendingAIInTester();
         if(resolved){
            g_engine.MaintainWatchlist();
            g_engine.MaintainOrders();
            g_engine.MaintainPositions();
         } else {
            return;
         }
      }

      processed++;
   }

   if(g_scanner.Done()) _EndScan();
}

// Keep tick work intentionally narrow: only executable-side path evidence for
// managed positions on this chart symbol. Scanning, AI, history and management
// execution remain timer-driven.
void OnTick() {
   g_engine.ObserveChartTick(_Symbol);
}
