//+------------------------------------------------------------------+
//| BybitBridge.mqh - authoritative Bybit Spot custom-symbol bridge   |
//+------------------------------------------------------------------+
#ifndef __PO3_AIGATE_BYBITBRIDGE_MQH__
#define __PO3_AIGATE_BYBITBRIDGE_MQH__

#include "Config.mqh"
#include "FileBus.mqh"
#include "JsonLite.mqh"

class CBybitBridge {
private:
   CFileBus m_bus;
   // Per instance: a scan's frozen authority belongs to the scan that took it.
   string   m_scan_manifest;
   bool     m_scan_snapshot_active;
   string   m_scan_items[];
   string   m_scan_item_symbols[];
   // Everything below is shared by every CBybitBridge in the program.  The EA
   // and the trade engine each own one; with per-instance state the engine's
   // copy had never seen a symbol become ready, so placing an approved setup
   // first re-imported that symbol's whole M1 history (~180k bars).  The custom
   // symbols this state describes are terminal-global anyway.
   static string m_manifest;
   static long   m_generation;
   static long   m_generated_at_ms;
   static string m_service_instance_id;
   static bool   m_manifest_loaded;
   static ulong  m_manifest_read_tick;
   static long   m_manifest_version;
   static string m_manifest_items[];
   static string m_manifest_item_symbols[];
   static long   m_pair_index_version;
   static string m_pair_rows[];
   static string m_pair_a[];
   static string m_pair_b[];
   static string m_cache_symbols[];
   static long   m_cache_history_generation[];
   static long   m_cache_failed_generation[];
   static string m_cache_failed_reason[];
   static string m_cache_meta_signature[];
   static long   m_cache_last_event_ms[];
   static long   m_cache_last_ticker_ms[];
   static long   m_cache_last_quote_ms[];
   static bool   m_cache_ready[];
   static string m_cache_reason[];
   // Full history imports still allowed in the current timer tick.  Maintain
   // resets it; Maintain and scan-time EntryReady spend it alike.
   static int    m_import_budget_left;
   // [bybit_bridge_perf] window counters, reset after every report.
   static datetime m_perf_window_start;
   static long   m_perf_maintain_calls;
   static long   m_perf_maintain_ms;
   static long   m_perf_maintain_max_ms;
   static long   m_perf_manifest_reads;
   static long   m_perf_manifest_reuses;
   static long   m_perf_imports;
   static long   m_perf_import_ms;
   static long   m_perf_import_max_ms;
   static long   m_perf_imports_deferred;
   static long   m_perf_failed_generation_hits;
   static long   m_perf_metadata_writes;

   void _Journal(const string msg) const {
      if(!InpVerboseJournal) return;
      if(InpJournalTesterOnly && !MQLInfoInteger(MQL_TESTER)) return;
      Print("[PO3_AIGate] ", msg);
   }

   int _CacheIndex(const string symbol, const bool create=false) {
      for(int i=0; i<ArraySize(m_cache_symbols); i++)
         if(m_cache_symbols[i] == symbol) return i;
      if(!create) return -1;
      int n = ArraySize(m_cache_symbols);
      ArrayResize(m_cache_symbols, n+1);
      ArrayResize(m_cache_history_generation, n+1);
      ArrayResize(m_cache_failed_generation, n+1);
      ArrayResize(m_cache_failed_reason, n+1);
      ArrayResize(m_cache_meta_signature, n+1);
      ArrayResize(m_cache_last_event_ms, n+1);
      ArrayResize(m_cache_last_ticker_ms, n+1);
      ArrayResize(m_cache_last_quote_ms, n+1);
      ArrayResize(m_cache_ready, n+1);
      ArrayResize(m_cache_reason, n+1);
      m_cache_symbols[n] = symbol;
      m_cache_history_generation[n] = -1;
      m_cache_failed_generation[n] = -1;
      m_cache_failed_reason[n] = "";
      m_cache_meta_signature[n] = "";
      m_cache_last_event_ms[n] = 0;
      m_cache_last_ticker_ms[n] = 0;
      m_cache_last_quote_ms[n] = 0;
      m_cache_ready[n] = false;
      m_cache_reason[n] = "not_synchronized";
      return n;
   }

   void _SetState(const string symbol, const bool ready, const string reason) {
      int i = _CacheIndex(symbol, true);
      m_cache_ready[i] = ready;
      m_cache_reason[i] = reason;
   }

   int _DigitsFromTick(const double tick_size) const {
      if(tick_size <= 0.0) return 8;
      for(int d=0; d<=12; d++){
         double scaled = tick_size * MathPow(10.0, d);
         if(MathAbs(scaled - MathRound(scaled)) <= 1e-9) return d;
      }
      return 12;
   }

   bool _FreshTimestamp(const long value_ms, const int max_age_sec) const {
      long now_ms = (long)TimeGMT() * 1000;
      long skew_ms = (long)MathMax(0, InpBybitClockSkewToleranceSec) * 1000;
      if(value_ms <= 0 || value_ms - now_ms > skew_ms) return false;
      return now_ms - value_ms <= (long)MathMax(1, max_age_sec) * 1000;
   }

   bool _ReadManifest(string &reason) {
      reason = "";
      // A scan asks for the manifest once per symbol and several times per
      // plan.  Python republishes it once a second, so for
      // InpBybitManifestReuseMs after a successful read the document in hand is
      // the one on disk, or one publication older.  Its contract was proven
      // when it was read; only its age is re-checked on reuse, so a stopped
      // service still goes stale exactly when it did before.
      ulong now_tick = GetTickCount64();
      if(m_manifest_loaded && InpBybitManifestReuseMs > 0 &&
         now_tick - m_manifest_read_tick < (ulong)InpBybitManifestReuseMs &&
         _FreshTimestamp(m_generated_at_ms, InpBybitManifestMaxAgeSec)){
         m_perf_manifest_reuses++;
         return true;
      }
      m_manifest_loaded = false;
      string json = "";
      if(!m_bus.ReadText(InpBusRoot + "\\bybit\\active_universe.json", json)){
         reason = "bybit_manifest_missing";
         return false;
      }
      string validation = "";
      if(!JsonValidateDocumentStrict(json, validation)){
         reason = "bybit_manifest_invalid:" + validation;
         return false;
      }
      string schema = "", venue = "", category = "";
      if(!JsonGetStringStrict(json, "schema_version", schema) ||
         !JsonGetStringStrict(json, "venue", venue) ||
         !JsonGetStringStrict(json, "category", category) ||
         schema != BYBIT_UNIVERSE_MANIFEST_VERSION || venue != "BYBIT" || category != "spot"){
         reason = "bybit_manifest_contract_mismatch";
         return false;
      }
      double generated_value = 0.0;
      long generated = 0;
      if(JsonGetNumberStrict(json, "generated_at_ms", generated_value)) generated = (long)generated_value;
      if(!_FreshTimestamp(generated, InpBybitManifestMaxAgeSec)){
         reason = "bybit_manifest_stale_or_clock_invalid";
         return false;
      }
      if(JsonTopLevelKeyCount(json, "symbols") != 1){
         reason = "bybit_manifest_symbols_missing";
         return false;
      }
      m_manifest = json;
      _IndexManifestItems();
      string instance_id = "";
      if(!JsonGetStringStrict(json, "service_instance_id", instance_id) || StringLen(instance_id) == 0){
         reason = "bybit_service_instance_missing";
         return false;
      }
      if(StringLen(m_service_instance_id) > 0 && instance_id != m_service_instance_id){
         for(int i=0; i<ArraySize(m_cache_symbols); i++){
            m_cache_history_generation[i] = -1;
            m_cache_failed_generation[i] = -1;
            m_cache_failed_reason[i] = "";
            m_cache_last_event_ms[i] = 0;
            m_cache_last_ticker_ms[i] = 0;
            m_cache_last_quote_ms[i] = 0;
            m_cache_ready[i] = false;
            m_cache_reason[i] = "python_service_restarted";
         }
      }
      m_service_instance_id = instance_id;
      double generation_value = 0.0;
      m_generation = JsonGetNumberStrict(json, "generation", generation_value) ? (long)generation_value : 0;
      m_generated_at_ms = generated;
      m_manifest_read_tick = now_tick;
      m_manifest_loaded = true;
      m_perf_manifest_reads++;
      return true;
   }

   bool _EnsureCustomSymbol(const string item, string &reason) {
      string symbol = JsonGetString(item, "mt5_symbol", "");
      string bybit = JsonGetString(item, "bybit_symbol", "");
      string base = JsonGetString(item, "base_coin", "");
      string quote = JsonGetString(item, "quote_coin", "");
      // R8: the manifest encodes these Decimals as JSON strings ("0.01").
      // Encoded readers decode quoted or literal numbers; a value that is
      // neither still fails closed to the incomplete-metadata verdict.
      double tick = 0.0, step = 0.0, min_qty = 0.0, max_qty = 0.0, min_notional = 0.0;
      bool meta_ok = JsonGetNumberEncodedStrict(item, "tick_size", tick);
      meta_ok = JsonGetNumberEncodedStrict(item, "qty_step", step) && meta_ok;
      meta_ok = JsonGetNumberEncodedStrict(item, "min_qty", min_qty) && meta_ok;
      meta_ok = JsonGetNumberEncodedStrict(item, "max_limit_qty", max_qty) && meta_ok;
      meta_ok = JsonGetNumberEncodedStrict(item, "min_notional", min_notional) && meta_ok;
      if(!meta_ok || StringLen(symbol) == 0 || StringLen(bybit) == 0 || StringLen(base) == 0 ||
         StringLen(quote) == 0 || tick <= 0.0 || step <= 0.0 || min_qty <= 0.0 ||
         max_qty <= 0.0 || min_notional <= 0.0){
         reason = "bybit_symbol_metadata_incomplete";
         return false;
      }
      if(symbol != "BYBIT_" + bybit){
         reason = "bybit_canonical_symbol_mapping_invalid";
         return false;
      }
      int digits = _DigitsFromTick(tick);
      string signature = bybit + "|" + base + "|" + quote + "|" + IntegerToString(digits) + "|" +
                         DoubleToString(tick, 12) + "|" + DoubleToString(step, 12) + "|" +
                         DoubleToString(min_qty, 12) + "|" + DoubleToString(max_qty, 12);
      bool custom = false;
      if(SymbolExist(symbol, custom) && !custom){
         reason = "bybit_mapping_collides_with_broker_symbol";
         return false;
      }
      bool existed = SymbolExist(symbol, custom);
      if(!existed && !CustomSymbolCreate(symbol, "Bybit Spot", "")){
         reason = "custom_symbol_create_failed:" + IntegerToString(GetLastError());
         return false;
      }
      int cache = _CacheIndex(symbol, true);
      // The specification is written only when it differs from the one this
      // bridge last wrote -- rewriting twelve properties of every symbol on
      // every one-second tick was pure terminal work.  A symbol that had to be
      // created, or whose sizing properties no longer read back as written,
      // gets the full write, so skipping it is still a check.
      bool spec_current = existed && m_cache_meta_signature[cache] == signature &&
                          SymbolInfoDouble(symbol, SYMBOL_TRADE_TICK_SIZE) == tick &&
                          SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP) == step &&
                          SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN) == min_qty &&
                          SymbolInfoDouble(symbol, SYMBOL_VOLUME_MAX) == max_qty;
      if(!spec_current){
         m_cache_meta_signature[cache] = "";
         ResetLastError();
         bool ok = true;
         ok = CustomSymbolSetString(symbol, SYMBOL_DESCRIPTION, "Bybit Spot " + bybit) && ok;
         ok = CustomSymbolSetString(symbol, SYMBOL_CURRENCY_BASE, base) && ok;
         ok = CustomSymbolSetString(symbol, SYMBOL_CURRENCY_PROFIT, quote) && ok;
         ok = CustomSymbolSetString(symbol, SYMBOL_CURRENCY_MARGIN, quote) && ok;
         ok = CustomSymbolSetInteger(symbol, SYMBOL_DIGITS, digits) && ok;
         ok = CustomSymbolSetInteger(symbol, SYMBOL_TRADE_MODE, SYMBOL_TRADE_MODE_FULL) && ok;
         ok = CustomSymbolSetDouble(symbol, SYMBOL_POINT, tick) && ok;
         ok = CustomSymbolSetDouble(symbol, SYMBOL_TRADE_TICK_SIZE, tick) && ok;
         ok = CustomSymbolSetDouble(symbol, SYMBOL_TRADE_CONTRACT_SIZE, 1.0) && ok;
         ok = CustomSymbolSetDouble(symbol, SYMBOL_VOLUME_STEP, step) && ok;
         ok = CustomSymbolSetDouble(symbol, SYMBOL_VOLUME_MIN, min_qty) && ok;
         ok = CustomSymbolSetDouble(symbol, SYMBOL_VOLUME_MAX, max_qty) && ok;
         if(!ok){
            reason = "custom_symbol_metadata_update_failed:" + IntegerToString(GetLastError());
            return false;
         }
         m_cache_meta_signature[cache] = signature;
         m_perf_metadata_writes++;
      }
      if(!(bool)SymbolInfoInteger(symbol, SYMBOL_SELECT) && !SymbolSelect(symbol, true)){
         reason = "custom_symbol_select_failed";
         return false;
      }
      return true;
   }

   // Bars() on a derived timeframe asks the terminal to build it from the new
   // M1 series.  Asking right after the import -- minutes before the scan the
   // Python lead leaves room for -- lets the scan's readiness check find the
   // series built instead of starting the build itself.
   string _WarmDerivedSeries(const string symbol) {
      return "m15=" + IntegerToString(Bars(symbol, PERIOD_M15)) +
             ",h1=" + IntegerToString(Bars(symbol, PERIOD_H1)) +
             ",h4=" + IntegerToString(Bars(symbol, PERIOD_H4)) +
             ",d1=" + IntegerToString(Bars(symbol, PERIOD_D1)) +
             ",w1=" + IntegerToString(Bars(symbol, PERIOD_W1));
   }

   // Python bumps the generation every time it rewrites a history file, so a
   // verdict on a file's content holds for as long as its generation does.
   void _RememberFailedGeneration(const int cache, const string symbol, const long generation,
                                  const string reason, const int rows) {
      m_cache_failed_generation[cache] = generation;
      m_cache_failed_reason[cache] = reason;
      _Journal("[bybit_history_import] symbol=" + symbol
               + " generation=" + IntegerToString(generation)
               + " result=rejected reason=" + reason
               + " rows=" + IntegerToString(rows)
               + " retry=on_next_generation");
   }

   bool _ImportHistory(const string item, string &reason, const bool budgeted=true) {
      string symbol = JsonGetString(item, "mt5_symbol", "");
      string bybit = JsonGetString(item, "bybit_symbol", "");
      long generation = (long)JsonGetNumber(item, "history_generation", 0.0);
      int cache = _CacheIndex(symbol, true);
      if(generation <= 0){ reason = "history_generation_missing"; return false; }
      if(m_cache_history_generation[cache] == generation && Bars(symbol, PERIOD_M1) > 0) return true;
      // Same generation, same file: answer from the verdict instead of
      // re-parsing ~13 MB every tick to reach it again.
      if(m_cache_failed_generation[cache] == generation){
         m_perf_failed_generation_hits++;
         reason = m_cache_failed_reason[cache];
         return false;
      }
      // One full import is seconds of terminal work.  A universe change or a
      // Python reconnect re-publishes many coins at once; the budget spreads
      // them over timer ticks so neither a scan nor the maintenance behind it
      // stalls.  A placement passes budgeted=false and is never deferred.
      if(budgeted){
         if(m_import_budget_left <= 0){
            m_perf_imports_deferred++;
            reason = "history_import_deferred";
            return false;
         }
         m_import_budget_left--;
      }
      ulong started_ms = GetTickCount64();
      string path = InpBusRoot + "\\bybit\\market\\" + bybit + ".history.csv";
      int h = FileOpen(path, FILE_READ|FILE_CSV|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ, ',');
      if(h == INVALID_HANDLE){ reason = "history_file_missing"; return false; }
      MqlRates rates[];
      // Reserve once from the file size (a row is ~60-75 bytes) instead of
      // growing 4096 rows at a time through dozens of copies of a 10 MB array.
      ulong file_bytes = FileSize(h);
      int reserve_rows = (int)MathMin(4000000.0, (double)file_bytes / 40.0) + 4096;
      ArrayResize(rates, 0, reserve_rows);
      int count = 0;
      long previous_epoch = 0;
      while(!FileIsEnding(h)){
         long epoch = (long)FileReadNumber(h);
         double open = FileReadNumber(h);
         double high = FileReadNumber(h);
         double low = FileReadNumber(h);
         double close = FileReadNumber(h);
         long tick_volume = (long)FileReadNumber(h);
         double real_volume = FileReadNumber(h);
         FileReadNumber(h); // quote turnover remains in the Python manifest/feed metadata.
         if(epoch <= 0 || (epoch % 60) != 0 ||
            (previous_epoch > 0 && epoch != previous_epoch + 60) ||
            open <= 0.0 || high <= 0.0 || low <= 0.0 || close <= 0.0 ||
            high < MathMax(open, close) || low > MathMin(open, close) ||
            tick_volume < 0 || real_volume < 0.0){
            FileClose(h);
            reason = "history_row_invalid";
            _RememberFailedGeneration(cache, symbol, generation, reason, count);
            return false;
         }
         int n = ArrayResize(rates, count+1, 4096);
         if(n != count+1){ FileClose(h); reason = "history_allocation_failed"; return false; }
         ZeroMemory(rates[count]);
         rates[count].time = (datetime)epoch;
         rates[count].open = open;
         rates[count].high = high;
         rates[count].low = low;
         rates[count].close = close;
         rates[count].tick_volume = tick_volume;
         rates[count].real_volume = (long)MathFloor(real_volume);
         rates[count].spread = 0;
         previous_epoch = epoch;
         count++;
      }
      FileClose(h);
      if(count < 180000){
         reason = "insufficient_history_for_strategy_timeframes";
         _RememberFailedGeneration(cache, symbol, generation, reason, count);
         return false;
      }
      // Replace the complete custom-symbol series, not just the new file's
      // window; otherwise bars from an older service generation can survive
      // before/after the authoritative Bybit history.
      int replaced = CustomRatesReplace(symbol, 0, D'3000.12.31 23:59:59', rates);
      if(replaced != count){ reason = "custom_history_replace_incomplete"; return false; }
      m_cache_history_generation[cache] = generation;
      m_cache_failed_generation[cache] = -1;
      m_cache_failed_reason[cache] = "";
      string derived = _WarmDerivedSeries(symbol);
      long elapsed_ms = (long)(GetTickCount64() - started_ms);
      m_perf_imports++;
      m_perf_import_ms += elapsed_ms;
      if(elapsed_ms > m_perf_import_max_ms) m_perf_import_max_ms = elapsed_ms;
      _Journal("[bybit_history_import] symbol=" + symbol
               + " generation=" + IntegerToString(generation)
               + " result=imported rows=" + IntegerToString(count)
               + " bytes=" + IntegerToString((long)file_bytes)
               + " elapsed_ms=" + IntegerToString(elapsed_ms)
               + " budgeted=" + (budgeted ? "true" : "false")
               + " budget_left=" + IntegerToString(m_import_budget_left)
               + " derived_bars=" + derived);
      return true;
   }

   bool _ApplyLive(const string item, string &reason) {
      string symbol = JsonGetString(item, "mt5_symbol", "");
      string bybit = JsonGetString(item, "bybit_symbol", "");
      string json = "";
      if(!m_bus.ReadText(InpBusRoot + "\\bybit\\market\\" + bybit + ".live.json", json)){
         reason = "live_market_file_missing";
         return false;
      }
      string validation = "";
      if(!JsonValidateDocumentStrict(json, validation) ||
         JsonGetString(json, "schema_version", "") != "bybit_spot_market_bridge_v1" ||
         JsonGetString(json, "bybit_symbol", "") != bybit ||
         JsonGetString(json, "mt5_symbol", "") != symbol){
         reason = "live_market_contract_invalid";
         return false;
      }
      if(!JsonGetBool(json, "public_connected", false) ||
         !JsonGetBool(json, "feed_healthy", false) ||
         !JsonGetBool(json, "history_ready", false) ||
         StringLen(JsonGetString(json, "fault", "")) > 0){
         reason = "live_market_feed_not_healthy:" + JsonGetString(json, "fault", "unknown");
         return false;
      }
      long event_ms = (long)JsonGetNumber(json, "last_event_ms", 0.0);
      long ticker_ms = (long)JsonGetNumber(json, "last_ticker_ms", 0.0);
      // The executable quote has its own clock: on Spot best bid/ask arrives on
      // orderbook.1, not on the tickers topic, so a live ticker beside a dead
      // book must not be read as a fresh quote.
      long quote_ms = (long)JsonGetNumber(json, "last_quote_ms", 0.0);
      // The kline stream is pushed at Bybit's documented 1-60 s cadence, so a
      // kline clock measured against the ticker/quote bound would mark a
      // healthy feed stale between pushes.  Price freshness is NOT relaxed:
      // ticker and quote keep the manifest bound.
      if(!_FreshTimestamp(event_ms, InpBybitKlineMaxAgeSec)){
         reason = "live_market_kline_stale_or_clock_invalid";
         return false;
      }
      if(!_FreshTimestamp(ticker_ms, InpBybitManifestMaxAgeSec) ||
         !_FreshTimestamp(quote_ms, InpBybitManifestMaxAgeSec)){
         reason = "live_market_data_stale_or_clock_invalid";
         return false;
      }
      int cache = _CacheIndex(symbol, true);
      if(m_cache_last_event_ms[cache] > event_ms || m_cache_last_ticker_ms[cache] > ticker_ms ||
         m_cache_last_quote_ms[cache] > quote_ms){
         reason = "live_market_update_out_of_order";
         return false;
      }
      // R8: live.json carries bid/ask/last/bar values as JSON-encoded Decimals.
      double bid = 0.0, ask = 0.0, last = 0.0;
      bool quote_ok = JsonGetNumberEncodedStrict(json, "bid", bid);
      quote_ok = JsonGetNumberEncodedStrict(json, "ask", ask) && quote_ok;
      quote_ok = JsonGetNumberEncodedStrict(json, "last", last) && quote_ok;
      string bar = JsonGetObject(json, "bar", "");
      long start_ms = (long)JsonGetNumber(bar, "start_ms", 0.0);
      long now_ms = (long)TimeGMT() * 1000;
      long skew_ms = (long)MathMax(0, InpBybitClockSkewToleranceSec) * 1000;
      if(!quote_ok || bid <= 0.0 || ask < bid || last <= 0.0 || start_ms <= 0 || (start_ms % 60000) != 0 ||
         start_ms - now_ms > skew_ms || now_ms - start_ms > 120000){
         reason = "live_market_prices_or_boundary_invalid";
         return false;
      }
      if(event_ms > m_cache_last_event_ms[cache]){
         MqlRates rate[1];
         ZeroMemory(rate[0]);
         rate[0].time = (datetime)(start_ms / 1000);
         bool bar_ok = JsonGetNumberEncodedStrict(bar, "open", rate[0].open);
         bar_ok = JsonGetNumberEncodedStrict(bar, "high", rate[0].high) && bar_ok;
         bar_ok = JsonGetNumberEncodedStrict(bar, "low", rate[0].low) && bar_ok;
         bar_ok = JsonGetNumberEncodedStrict(bar, "close", rate[0].close) && bar_ok;
         double volume = 0.0;
         double step = 0.0;
         bar_ok = JsonGetNumberEncodedStrict(bar, "volume", volume) && bar_ok;
         bar_ok = JsonGetNumberEncodedStrict(item, "qty_step", step) && bar_ok;
         if(!bar_ok ||
            rate[0].open <= 0.0 || rate[0].high <= 0.0 || rate[0].low <= 0.0 || rate[0].close <= 0.0 ||
            rate[0].high < MathMax(rate[0].open, rate[0].close) ||
            rate[0].low > MathMin(rate[0].open, rate[0].close) || volume < 0.0 || step <= 0.0){
            reason = "live_market_bar_invalid";
            return false;
         }
         rate[0].tick_volume = (long)MathMax(0.0, MathFloor(volume / step));
         rate[0].real_volume = (long)MathMax(0.0, MathFloor(volume));
         if(CustomRatesUpdate(symbol, rate) != 1){ reason = "custom_live_bar_update_failed"; return false; }
         m_cache_last_event_ms[cache] = event_ms;
      }
      // The quote moves independently from the one-minute kline stream.  Always
      // publish the newest executable quote even when the bar did not change,
      // and stamp the tick with the quote's own clock rather than the ticker's.
      if(quote_ms > m_cache_last_quote_ms[cache]){
         MqlTick ticks[1];
         ZeroMemory(ticks[0]);
         ticks[0].time_msc = quote_ms;
         ticks[0].time = (datetime)(quote_ms / 1000);
         ticks[0].bid = bid;
         ticks[0].ask = ask;
         ticks[0].last = last;
         ticks[0].flags = TICK_FLAG_BID|TICK_FLAG_ASK|TICK_FLAG_LAST;
         if(CustomTicksAdd(symbol, ticks) != 1){ reason = "custom_tick_update_failed"; return false; }
         m_cache_last_quote_ms[cache] = quote_ms;
      }
      if(ticker_ms > m_cache_last_ticker_ms[cache]) m_cache_last_ticker_ms[cache] = ticker_ms;
      return true;
   }

   bool _FindItemIn(const string &items[], const string &symbols[], const string mt5_symbol, string &item) {
      item = "";
      int count = MathMin(ArraySize(items), ArraySize(symbols));
      for(int i=0; i<count; i++){
         if(symbols[i] == mt5_symbol){ item = items[i]; return true; }
      }
      return false;
   }

   bool _FindManifestItem(const string mt5_symbol, string &item) {
      return _FindItemIn(m_manifest_items, m_manifest_item_symbols, mt5_symbol, item);
   }

   // One pass over the manifest's symbol rows, taken when the manifest is read.
   // Walking the array by position instead (count, then get(i)) re-scans it
   // from its start for every row: quadratic per lookup, cubic per pass.
   void _IndexManifestItems() {
      m_manifest_version++;
      string rows = "[]";
      if(!JsonGetArrayStrict(m_manifest, "symbols", rows)) rows = "[]";
      int count = JsonArrayObjects(rows, m_manifest_items);
      ArrayResize(m_manifest_item_symbols, count);
      for(int i=0; i<count; i++)
         m_manifest_item_symbols[i] = JsonGetString(m_manifest_items[i], "mt5_symbol", "");
   }

   void _CopyStrings(const string &source[], string &target[]) {
      int count = ArraySize(source);
      ArrayResize(target, count);
      for(int i=0; i<count; i++) target[i] = source[i];
   }

   // The manifest's correlation pairs, split once per manifest read.  With 30
   // coins there are 435 rows, and the positional walk re-scanned them from
   // the start for every row of every lookup.
   void _EnsurePairIndex() {
      if(m_pair_index_version == m_manifest_version) return;
      m_pair_index_version = m_manifest_version;
      ArrayResize(m_pair_rows, 0);
      string corr_matrix = "";
      if(!JsonGetObjectStrict(m_manifest, "correlation", corr_matrix)) corr_matrix = "";
      int count = 0;
      if(StringLen(corr_matrix) > 0){
         string rows = "[]";
         if(!JsonGetArrayStrict(corr_matrix, "pairs", rows)) rows = "[]";
         count = JsonArrayObjects(rows, m_pair_rows);
      }
      ArrayResize(m_pair_a, count);
      ArrayResize(m_pair_b, count);
      for(int i=0; i<count; i++){
         m_pair_a[i] = JsonGetString(m_pair_rows[i], "a", "");
         m_pair_b[i] = JsonGetString(m_pair_rows[i], "b", "");
      }
   }

   void _NoteMaintain(const ulong started_ms) {
      long elapsed_ms = (long)(GetTickCount64() - started_ms);
      m_perf_maintain_calls++;
      m_perf_maintain_ms += elapsed_ms;
      if(elapsed_ms > m_perf_maintain_max_ms) m_perf_maintain_max_ms = elapsed_ms;
      if(InpBybitPerfLogIntervalSec <= 0) return;
      datetime now = TimeLocal();
      if(m_perf_window_start <= 0){ m_perf_window_start = now; return; }
      if(now - m_perf_window_start < InpBybitPerfLogIntervalSec) return;
      int total = ArraySize(m_manifest_item_symbols);
      int ready = 0, awaiting_import = 0;
      for(int i=0; i<total; i++){
         int cache = _CacheIndex(m_manifest_item_symbols[i], false);
         if(cache < 0) continue;
         if(m_cache_ready[cache]) ready++;
         else if(m_cache_reason[cache] == "history_import_deferred") awaiting_import++;
      }
      long maintain_avg = (m_perf_maintain_calls > 0 ? m_perf_maintain_ms / m_perf_maintain_calls : (long)0);
      long import_avg = (m_perf_imports > 0 ? m_perf_import_ms / m_perf_imports : (long)0);
      _Journal("[bybit_bridge_perf] window_sec=" + IntegerToString((long)(now - m_perf_window_start))
               + " symbols=" + IntegerToString(total)
               + " ready=" + IntegerToString(ready)
               + " awaiting_import=" + IntegerToString(awaiting_import)
               + " maintain_calls=" + IntegerToString(m_perf_maintain_calls)
               + " maintain_avg_ms=" + IntegerToString(maintain_avg)
               + " maintain_max_ms=" + IntegerToString(m_perf_maintain_max_ms)
               + " manifest_reads=" + IntegerToString(m_perf_manifest_reads)
               + " manifest_reuses=" + IntegerToString(m_perf_manifest_reuses)
               + " history_imports=" + IntegerToString(m_perf_imports)
               + " import_avg_ms=" + IntegerToString(import_avg)
               + " import_max_ms=" + IntegerToString(m_perf_import_max_ms)
               + " imports_deferred=" + IntegerToString(m_perf_imports_deferred)
               + " failed_generation_hits=" + IntegerToString(m_perf_failed_generation_hits)
               + " metadata_writes=" + IntegerToString(m_perf_metadata_writes)
               + " import_budget_per_tick=" + IntegerToString(MathMax(1, InpBybitHistoryImportsPerTick)));
      m_perf_window_start = now;
      m_perf_maintain_calls = 0;
      m_perf_maintain_ms = 0;
      m_perf_maintain_max_ms = 0;
      m_perf_manifest_reads = 0;
      m_perf_manifest_reuses = 0;
      m_perf_imports = 0;
      m_perf_import_ms = 0;
      m_perf_import_max_ms = 0;
      m_perf_imports_deferred = 0;
      m_perf_failed_generation_hits = 0;
      m_perf_metadata_writes = 0;
   }

public:
   CBybitBridge(): m_bus(InpBusRoot) {
      m_scan_manifest = "";
      m_scan_snapshot_active = false;
   }

   bool Init() {
      m_bus = CFileBus(InpBusRoot);
      m_bus.Ensure();
      FolderCreate(InpBusRoot + "\\bybit", FILE_COMMON);
      FolderCreate(InpBusRoot + "\\bybit\\market", FILE_COMMON);
      FolderCreate(InpBusRoot + "\\bybit\\execution_requests", FILE_COMMON);
      return true;
   }

   bool ValidateVenueSelection(string &reason) {
      reason = "";
      string json = "";
      bool present = m_bus.ReadText(InpBusRoot + "\\config\\execution_venue.json", json);
      if(!present){
         if(InpExecutionVenue == PO3_EXECUTION_BYBIT){
            reason = "python_execution_venue_contract_missing";
            return false;
         }
         return true; // Existing MT5 deployments do not require the Python service.
      }
      string validation = "";
      if(!JsonValidateDocumentStrict(json, validation)){
         reason = "execution_venue_contract_invalid:" + validation;
         return false;
      }
      long generated = (long)JsonGetNumber(json, "generated_at_ms", 0.0);
      bool fresh = _FreshTimestamp(generated, InpBybitManifestMaxAgeSec);
      if(!fresh){
         if(InpExecutionVenue == PO3_EXECUTION_BYBIT){
            reason = "python_execution_venue_contract_stale";
            return false;
         }
         return true;
      }
      string selected = JsonGetString(json, "execution_venue", "");
      string expected = (InpExecutionVenue == PO3_EXECUTION_BYBIT ? "BYBIT" : "MT5");
      if(selected != expected){
         reason = "execution_venue_authority_mismatch:mql=" + expected + ",python=" + selected;
         return false;
      }
      if(selected == "BYBIT" && JsonGetString(json, "category", "") != "spot"){
         reason = "bybit_category_must_be_spot";
         return false;
      }
      if(selected == "BYBIT" &&
         (JsonGetBool(json, "margin", true) ||
          JsonGetBool(json, "borrowing", true) ||
          JsonGetBool(json, "leverage", true))){
         reason = "bybit_derivative_or_credit_authority_forbidden";
         return false;
      }
      return true;
   }

   bool Maintain(string &reason) {
      if(InpExecutionVenue != PO3_EXECUTION_BYBIT){ reason = ""; return true; }
      ulong started_ms = GetTickCount64();
      // The import budget belongs to this timer tick and is shared with the
      // scan-time EntryReady calls that follow it in the same tick.
      m_import_budget_left = MathMax(1, InpBybitHistoryImportsPerTick);
      if(!_ReadManifest(reason)){ _NoteMaintain(started_ms); return false; }
      int count = ArraySize(m_manifest_items);
      bool all_ok = true;
      int not_ready = 0;
      string not_ready_detail = "";
      // Symbols the scan can trade are built first; managed-only rows after.
      for(int pass=0; pass<2; pass++){
         for(int i=0; i<count; i++){
            string item = m_manifest_items[i], item_reason = "";
            if(JsonGetBool(item, "active_universe", false) != (pass == 0)) continue;
            string mt5_symbol = m_manifest_item_symbols[i];
            if(!_EnsureCustomSymbol(item, item_reason) ||
               !_ImportHistory(item, item_reason) ||
               !_ApplyLive(item, item_reason)){
               _SetState(mt5_symbol, false, item_reason);
               all_ok = false;
               if(not_ready < 3)
                  not_ready_detail += (not_ready > 0 ? "," : "") + mt5_symbol + "=" + item_reason;
               not_ready++;
               continue;
            }
            _SetState(mt5_symbol, true, "ok");
         }
      }
      if(!all_ok && StringLen(reason) == 0)
         reason = "one_or_more_bybit_symbols_not_ready:count=" + IntegerToString(not_ready)
                  + ":" + not_ready_detail;
      _NoteMaintain(started_ms);
      return all_ok;
   }

   bool LoadScanSnapshot(string &out_symbols[], string &reason) {
      ArrayResize(out_symbols, 0);
      m_scan_snapshot_active = false;
      m_scan_manifest = "";
      ArrayResize(m_scan_items, 0);
      ArrayResize(m_scan_item_symbols, 0);
      if(!_ReadManifest(reason)) return false;
      m_scan_manifest = m_manifest;
      _CopyStrings(m_manifest_items, m_scan_items);
      _CopyStrings(m_manifest_item_symbols, m_scan_item_symbols);
      m_scan_snapshot_active = true;
      int count = ArraySize(m_scan_items);
      for(int i=0; i<count; i++){
         string item = m_scan_items[i];
         if(!JsonGetBool(item, "active_universe", false) ||
            !JsonGetBool(item, "allow_new_entries", false)) continue;
         string symbol = m_scan_item_symbols[i];
         string ready_reason = "";
         if(!EntryReady(symbol, ready_reason)) continue;
         int n = ArraySize(out_symbols);
         ArrayResize(out_symbols, n+1);
         out_symbols[n] = symbol;
      }
      return true;
   }

   void EndScanSnapshot() {
      m_scan_snapshot_active = false;
      m_scan_manifest = "";
      ArrayResize(m_scan_items, 0);
      ArrayResize(m_scan_item_symbols, 0);
   }

   //--- Tradeable manifest symbols whose last verdict is only "waiting for a
   //--- turn in the per-tick import budget".  The scan scheduler holds a due
   //--- scan briefly while this is non-zero.
   int ImportsPending() {
      int pending = 0;
      int count = MathMin(ArraySize(m_manifest_items), ArraySize(m_manifest_item_symbols));
      for(int i=0; i<count; i++){
         if(!JsonGetBool(m_manifest_items[i], "active_universe", false)) continue;
         int cache = _CacheIndex(m_manifest_item_symbols[i], false);
         if(cache >= 0 && !m_cache_ready[cache] && m_cache_reason[cache] == "history_import_deferred")
            pending++;
      }
      return pending;
   }

   //--- ``placement=true`` is the order path of an approved plan: it may import
   //--- history outside the per-tick budget instead of being deferred.
   bool EntryReady(const string mt5_symbol, string &reason, const bool placement=false) {
      if(!_ReadManifest(reason)) return false;
      string item = "";
      bool listed = (m_scan_snapshot_active
                     ? _FindItemIn(m_scan_items, m_scan_item_symbols, mt5_symbol, item)
                     : _FindManifestItem(mt5_symbol, item));
      if(!listed){ reason = "symbol_not_in_authoritative_manifest"; return false; }
      if(!JsonGetBool(item, "active_universe", false)){ reason = "managed_only_new_entry_blocked"; return false; }
      if(!JsonGetBool(item, "allow_new_entries", false)){ reason = "manifest_blocks_new_entries"; return false; }
      if(!JsonGetBool(item, "history_ready", false) || !JsonGetBool(item, "feed_healthy", false)){
         reason = "manifest_market_data_not_ready";
         return false;
      }
      int cache = _CacheIndex(mt5_symbol, false);
      if(cache < 0 || !m_cache_ready[cache]){
         string sync_reason = "";
         if(!_EnsureCustomSymbol(item, sync_reason) || !_ImportHistory(item, sync_reason, !placement) ||
            !_ApplyLive(item, sync_reason)){
            _SetState(mt5_symbol, false, sync_reason);
            reason = sync_reason;
            return false;
         }
         _SetState(mt5_symbol, true, "ok");
      }
      // All higher strategy timeframes are derived by MT5 from authoritative
      // M1 custom rates.  Check the actual series rather than trusting a file
      // length claim in the manifest.
      if(Bars(mt5_symbol, PERIOD_M1) < 5000 ||
         Bars(mt5_symbol, PERIOD_M15) < 800 ||
         Bars(mt5_symbol, PERIOD_H1) < 800 ||
         Bars(mt5_symbol, PERIOD_H4) < 180 ||
         Bars(mt5_symbol, PERIOD_D1) < 60 ||
         Bars(mt5_symbol, PERIOD_W1) < 2){
         _SetState(mt5_symbol, false, "derived_strategy_history_insufficient");
         reason = "derived_strategy_history_insufficient";
         return false;
      }
      reason = "";
      return true;
   }

   //--- ``refresh=false`` resolves against the manifest snapshot already in
   //--- hand instead of re-reading the file; see ManagedSymbols for why the
   //--- correlation filter needs every lookup to come from one generation.
   bool Mapping(const string mt5_symbol, string &bybit_symbol, string &reason, const bool refresh=true) {
      bybit_symbol = "";
      if(refresh && !_ReadManifest(reason)) return false;
      if(StringLen(m_manifest) == 0){ reason = "bybit_manifest_not_loaded"; return false; }
      string item = "";
      if(!_FindManifestItem(mt5_symbol, item)){ reason = "symbol_mapping_missing"; return false; }
      bybit_symbol = JsonGetString(item, "bybit_symbol", "");
      if(StringLen(bybit_symbol) == 0){ reason = "bybit_symbol_mapping_invalid"; return false; }
      return true;
   }

   //--- Part 2 §3: every input of the one round-trip cost model, as the account
   //--- actually pays it.  ``fee_source`` is the provenance Python persisted
   //--- with the rate (account_fee_rate | configured_fallback) and is carried
   //--- into the journal and the AI payload verbatim: a cost computed from the
   //--- configured guess must never be presented as the account's own.
   //--- Fails closed.  Every output stays zero on any failure, so a caller that
   //--- ignores the return value still cannot price a trade at nothing.
   bool CostModel(const string mt5_symbol,
                  double &taker_fee_rate,
                  double &slippage_rate,
                  double &exit_slippage_multiplier,
                  double &max_total_cost_r,
                  string &fee_source,
                  string &reason) {
      taker_fee_rate = 0.0;
      slippage_rate = 0.0;
      exit_slippage_multiplier = 0.0;
      max_total_cost_r = 0.0;
      fee_source = "";
      reason = "";
      string item = "";
      if(!_ReadManifest(reason)) return false;
      if(!_FindManifestItem(mt5_symbol, item)){ reason = "bybit_cost_symbol_not_in_manifest"; return false; }
      double taker = 0.0, slip = 0.0, mult = 0.0, ceiling = 0.0;
      string source = "";
      // R8: every cost input Python publishes is a JSON-encoded Decimal.
      if(!JsonGetNumberEncodedStrict(item, "taker_fee_rate", taker)
         || !JsonGetStringStrict(item, "fee_rate_source", source)
         || !JsonGetNumberEncodedStrict(m_manifest, "exit_slippage_multiplier", mult)
         || !JsonGetNumberEncodedStrict(m_manifest, "max_total_cost_r", ceiling)){
         reason = "bybit_cost_model_fields_missing";
         return false;
      }
      // An absent estimate keeps the historical -1.0 sentinel, which the
      // range check below refuses: an unpriced slippage must not become zero.
      if(!JsonGetNumberEncodedStrict(item, "estimated_slippage_rate", slip)) slip = -1.0;
      if(source != "account_fee_rate" && source != "configured_fallback"){
         reason = "bybit_fee_rate_source_unknown:" + source;
         return false;
      }
      // Bounds are sanity, not policy: a negative or absurd rate is a corrupt
      // manifest, and pricing a trade from it would be worse than refusing.
      if(taker < 0.0 || taker > 0.05 || slip < 0.0 || slip > 0.05
         || mult < 1.0 || mult > 10.0 || ceiling <= 0.0 || ceiling > 5.0){
         reason = "bybit_cost_model_values_out_of_range";
         return false;
      }
      taker_fee_rate = taker;
      slippage_rate = slip;
      exit_slippage_multiplier = mult;
      max_total_cost_r = ceiling;
      fee_source = source;
      return true;
   }

   //--- §1: the venue's own volume evidence, computed by Python from the same
   //--- klines the history file carries.  The EA reads it; it never recomputes
   //--- it, because two definitions of "abnormal volume" is exactly the drift
   //--- the single cost model exists to prevent.
   bool VolumeContext(const string mt5_symbol,
                      string &state,
                      double &relative_volume,
                      double &acceleration,
                      double &abnormal_score,
                      double &turnover_24h) {
      state = "UNAVAILABLE";
      relative_volume = 0.0;
      acceleration = 0.0;
      abnormal_score = 0.0;
      turnover_24h = 0.0;
      string reason = "", item = "";
      if(!_ReadManifest(reason) || !_FindManifestItem(mt5_symbol, item)) return false;
      if(JsonGetString(item, "volume_feature_schema_version", "") != BYBIT_VOLUME_FEATURE_VERSION)
         return false;
      string published = JsonGetString(item, "volume_feature_state", "UNAVAILABLE");
      // Only OK publishes numbers.  Any other state leaves them at zero, so a
      // caller cannot read an insufficient sample as a measured zero.
      if(published != "OK"){ state = published; return false; }
      // R8: the published features are JSON-encoded Decimals.  Only publish
      // when every numeric read succeeds; a partial set stays zeroed with
      // state UNAVAILABLE so a caller cannot read a missing number as a
      // measured zero.
      bool vol_ok = JsonGetNumberEncodedStrict(item, "relative_volume", relative_volume);
      vol_ok = JsonGetNumberEncodedStrict(item, "volume_acceleration", acceleration) && vol_ok;
      vol_ok = JsonGetNumberEncodedStrict(item, "abnormal_volume_score", abnormal_score) && vol_ok;
      vol_ok = JsonGetNumberEncodedStrict(item, "turnover_24h", turnover_24h) && vol_ok;
      if(!vol_ok){
         relative_volume = 0.0;
         acceleration = 0.0;
         abnormal_score = 0.0;
         turnover_24h = 0.0;
         return false;
      }
      state = published;
      return true;
   }

   //--- §2: the correlation policy Python owns.  The EA applies these numbers
   //--- and derives none of them.
   bool CorrelationPolicy(bool &enabled, double &threshold, int &min_samples, string &reason) {
      enabled = false;
      threshold = 0.0;
      min_samples = 0;
      reason = "";
      if(!_ReadManifest(reason)) return false;
      string policy = "";
      if(!JsonGetObjectStrict(m_manifest, "correlation_policy", policy)){
         reason = "bybit_correlation_policy_missing";
         return false;
      }
      // The operator's own switch is answered before anything is validated.
      // A filter that is off is not a fault, and reporting it as one would push
      // the caller onto its fail-closed path for a deliberate configuration.
      bool policy_enabled = false;
      if(!JsonGetBoolStrict(policy, "enabled", policy_enabled)) policy_enabled = false;
      if(!policy_enabled){
         enabled = false;
         reason = "correlation_disabled_by_policy";
         return true;
      }
      // Past this point the operator has asked for correlation-limited exposure,
      // so an unmeasurable matrix is a hard failure rather than a waiver.
      string corr_matrix = "";
      if(!JsonGetObjectStrict(m_manifest, "correlation", corr_matrix)){
         reason = "bybit_correlation_matrix_contract_mismatch";
         return false;
      }
      string corr_schema = "";
      if(!JsonGetStringStrict(corr_matrix, "schema_version", corr_schema)
         || corr_schema != BYBIT_CORRELATION_MATRIX_VERSION){
         reason = "bybit_correlation_matrix_contract_mismatch";
         return false;
      }
      string fault = "";
      JsonGetStringStrict(corr_matrix, "fault", fault, true);
      if(StringLen(fault) > 0){ reason = "bybit_correlation_fault:" + fault; return false; }
      string threshold_text = "";
      double min_samples_value = 0.0;
      if(!JsonGetStringStrict(policy, "threshold", threshold_text)
         || !JsonGetNumberStrict(policy, "min_samples", min_samples_value)){
         reason = "bybit_correlation_policy_values_invalid";
         return false;
      }
      threshold = StringToDouble(threshold_text);
      min_samples = (int)min_samples_value;
      if(threshold <= 0.0 || threshold > 1.0 || min_samples < 1){
         reason = "bybit_correlation_policy_values_invalid";
         return false;
      }
      enabled = true;
      return true;
   }

   //--- §2 + §7: the held set the correlation filter measures a new candidate
   //--- against -- every manifest symbol this strategy already owns exposure or
   //--- a working entry order on.  Returned as the Bybit identifiers the matrix
   //--- is keyed by, with the MT5 names beside them for the journal.
   //--- Returns -1 when the manifest cannot be read, so "no held exposure" and
   //--- "cannot tell" are distinguishable by the caller.
   //--- ``refresh=false`` evaluates the manifest snapshot already in hand.  The
   //--- correlation filter uses it so the held set, the mappings and the matrix
   //--- all come from one generation: re-reading per symbol could swap the
   //--- matrix underneath a half-finished evaluation.
   int ManagedSymbols(string &bybit_symbols[], string &mt5_symbols[], const bool refresh=true) {
      ArrayResize(bybit_symbols, 0);
      ArrayResize(mt5_symbols, 0);
      string reason = "";
      if(refresh && !_ReadManifest(reason)) return -1;
      if(StringLen(m_manifest) == 0) return -1;
      int count = ArraySize(m_manifest_items);
      for(int i=0; i<count; i++){
         string item = m_manifest_items[i];
         if(!JsonGetBool(item, "has_managed_exposure", false)
            && !JsonGetBool(item, "has_active_entry_order", false)) continue;
         string bybit_symbol = JsonGetString(item, "bybit_symbol", "");
         if(StringLen(bybit_symbol) == 0) return -1;
         int n = ArraySize(bybit_symbols);
         ArrayResize(bybit_symbols, n + 1);
         ArrayResize(mt5_symbols, n + 1);
         bybit_symbols[n] = bybit_symbol;
         mt5_symbols[n] = JsonGetString(item, "mt5_symbol", "");
      }
      return ArraySize(bybit_symbols);
   }

   //--- One measured pair, or false.  An absent pair is *unknown*, and unknown
   //--- never blocks: the manifest emits measurable pairs only (a quadratic
   //--- "INSUFFICIENT_SAMPLES" row per pair would carry no information), so
   //--- absence here cannot be read as a low correlation either.
   bool CorrelationBetween(const string bybit_a, const string bybit_b,
                           double &correlation, int &samples) {
      correlation = 0.0;
      samples = 0;
      if(bybit_a == bybit_b) return false;
      _EnsurePairIndex();
      int count = ArraySize(m_pair_rows);
      for(int i=0; i<count; i++){
         string a = m_pair_a[i];
         string b = m_pair_b[i];
         if(!((a == bybit_a && b == bybit_b) || (a == bybit_b && b == bybit_a))) continue;
         string row = m_pair_rows[i];
         if(JsonGetString(row, "state", "") != "OK") return false;
         correlation = StringToDouble(JsonGetString(row, "correlation", "0"));
         samples = (int)JsonGetNumber(row, "samples", 0.0);
         return true;
      }
      return false;
   }

   //--- §7: what this strategy already owns on the symbol, as the Spot ledger
   //--- reports it.  Managed exposure is the reason a symbol may stay in the
   //--- manifest while being closed to new entries.
   bool ManagedExposure(const string mt5_symbol,
                        bool &has_managed_exposure,
                        bool &has_active_entry_order,
                        double &managed_qty) {
      has_managed_exposure = false;
      has_active_entry_order = false;
      managed_qty = 0.0;
      string reason = "", item = "";
      if(!_ReadManifest(reason) || !_FindManifestItem(mt5_symbol, item)) return false;
      has_managed_exposure = JsonGetBool(item, "has_managed_exposure", false);
      has_active_entry_order = JsonGetBool(item, "has_active_entry_order", false);
      managed_qty = StringToDouble(JsonGetString(item, "strategy_managed_qty", "0"));
      return true;
   }

   // Queues one approved spot BUY.  ``order_type`` is the strategy's genuine
   // entry intent: MARKET carries the worst price the MT5 market_ok rule
   // tolerates (``max_entry_price``), which Python bounds exchange-side.  The
   // LIMIT payload is unchanged, so a limit entry keeps native attached TP/SL.
   bool QueueOpen(const string mt5_symbol,
                  const string order_type,
                  const string system_request_id,
                  const string candidate_hash,
                  const string execution_fingerprint,
                  const double entry,
                  const double stop_loss,
                  const double take_profit,
                  const double max_entry_price,
                  const double risk_money,
                  const double risk_percent,
                  const double max_risk_percent,
                  const double strategy_multiplier,
                  const double ai_multiplier,
                  const string trade_key,
                  const string management_json,
                  string &request_id,
                  string &reason) {
      string bybit_symbol = "";
      if(order_type != "MARKET" && order_type != "LIMIT"){
         reason = "bybit_order_type_invalid";
         return false;
      }
      bool is_market = (order_type == "MARKET");
      if(!EntryReady(mt5_symbol, reason, true) || !Mapping(mt5_symbol, bybit_symbol, reason)) return false;
      if(entry <= 0.0 || stop_loss <= 0.0 || take_profit <= 0.0 || !(stop_loss < entry && entry < take_profit)){
         reason = "spot_long_protection_geometry_invalid";
         return false;
      }
      if(is_market && !(max_entry_price >= entry && max_entry_price < take_profit)){
         reason = "bybit_market_entry_tolerance_invalid";
         return false;
      }
      request_id = system_request_id + "_" + StringSubstr(candidate_hash, 0, 16);
      StringReplace(request_id, "/", "_");
      StringReplace(request_id, "\\", "_");
      StringReplace(request_id, ":", "_");
      long expires_ms = ((long)TimeGMT() + (long)MathMax(10, InpBybitExecutionRequestTtlSec)) * 1000;
      string json = "{";
      json += JsonKVStr("schema_version", "bybit_spot_execution_request_v1") + ",";
      json += JsonKVStr("venue", "BYBIT") + ",";
      json += JsonKVStr("category", "spot") + ",";
      json += JsonKVStr("request_id", request_id) + ",";
      json += JsonKVStr("system_request_id", system_request_id) + ",";
      json += JsonKVStr("candidate_hash", candidate_hash) + ",";
      json += JsonKVStr("execution_fingerprint", execution_fingerprint) + ",";
      json += JsonKVStr("action", "OPEN") + ",";
      json += JsonKVStr("side", "BUY") + ",";
      json += JsonKVStr("order_type", order_type) + ",";
      json += JsonKVStr("bybit_symbol", bybit_symbol) + ",";
      json += JsonKVStr("mt5_symbol", mt5_symbol) + ",";
      json += JsonKVNum("entry", entry, 12) + ",";
      json += JsonKVNum("stop_loss", stop_loss, 12) + ",";
      json += JsonKVNum("take_profit", take_profit, 12) + ",";
      // MARKET only: the LIMIT payload must stay byte-identical to the one
      // Python already accepts for natively attached TP/SL entries.
      if(is_market) json += JsonKVNum("max_entry_price", max_entry_price, 12) + ",";
      json += "\"expires_at_ms\":" + IntegerToString(expires_ms) + ",";
      // The EA's trade identity, carried into the closed-trade record, and the
      // weak-trade management profile Python applies while the trade is held.
      if(StringLen(trade_key) <= 0 || StringLen(trade_key) > 256){
         reason = "bybit_trade_key_invalid";
         return false;
      }
      if(StringSubstr(management_json, 0, 1) != "{"){
         reason = "bybit_management_block_missing";
         return false;
      }
      json += JsonKVStr("trade_key", trade_key) + ",";
      json += "\"management\":" + management_json + ",";
      json += "\"risk\":{";
      json += JsonKVNum("money", MathMax(0.0, risk_money), 8) + ",";
      json += JsonKVNum("percent", MathMax(0.0, risk_percent), 8) + ",";
      json += JsonKVNum("max_percent", MathMax(0.0, max_risk_percent), 8) + ",";
      json += "\"multipliers\":{" + JsonKVNum("strategy", strategy_multiplier, 8) + "," +
              JsonKVNum("ai", ai_multiplier, 8) + "}}}";
      string path = InpBusRoot + "\\bybit\\execution_requests\\" + request_id + ".json";
      if(!m_bus.WriteText(path, json)){ reason = "bybit_execution_request_write_failed"; return false; }
      reason = "";
      return true;
   }
};

string   CBybitBridge::m_manifest = "";
long     CBybitBridge::m_generation = 0;
long     CBybitBridge::m_generated_at_ms = 0;
string   CBybitBridge::m_service_instance_id = "";
bool     CBybitBridge::m_manifest_loaded = false;
ulong    CBybitBridge::m_manifest_read_tick = 0;
long     CBybitBridge::m_manifest_version = 0;
string   CBybitBridge::m_manifest_items[];
string   CBybitBridge::m_manifest_item_symbols[];
long     CBybitBridge::m_pair_index_version = -1;
string   CBybitBridge::m_pair_rows[];
string   CBybitBridge::m_pair_a[];
string   CBybitBridge::m_pair_b[];
string   CBybitBridge::m_cache_symbols[];
long     CBybitBridge::m_cache_history_generation[];
long     CBybitBridge::m_cache_failed_generation[];
string   CBybitBridge::m_cache_failed_reason[];
string   CBybitBridge::m_cache_meta_signature[];
long     CBybitBridge::m_cache_last_event_ms[];
long     CBybitBridge::m_cache_last_ticker_ms[];
long     CBybitBridge::m_cache_last_quote_ms[];
bool     CBybitBridge::m_cache_ready[];
string   CBybitBridge::m_cache_reason[];
int      CBybitBridge::m_import_budget_left = 0;
datetime CBybitBridge::m_perf_window_start = 0;
long     CBybitBridge::m_perf_maintain_calls = 0;
long     CBybitBridge::m_perf_maintain_ms = 0;
long     CBybitBridge::m_perf_maintain_max_ms = 0;
long     CBybitBridge::m_perf_manifest_reads = 0;
long     CBybitBridge::m_perf_manifest_reuses = 0;
long     CBybitBridge::m_perf_imports = 0;
long     CBybitBridge::m_perf_import_ms = 0;
long     CBybitBridge::m_perf_import_max_ms = 0;
long     CBybitBridge::m_perf_imports_deferred = 0;
long     CBybitBridge::m_perf_failed_generation_hits = 0;
long     CBybitBridge::m_perf_metadata_writes = 0;

#endif
