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
   string   m_manifest;
   string   m_scan_manifest;
   bool     m_scan_snapshot_active;
   long     m_generation;
   long     m_generated_at_ms;
   string   m_service_instance_id;
   string   m_cache_symbols[];
   long     m_cache_history_generation[];
   long     m_cache_last_event_ms[];
   bool     m_cache_ready[];
   string   m_cache_reason[];

   int _CacheIndex(const string symbol, const bool create=false) {
      for(int i=0; i<ArraySize(m_cache_symbols); i++)
         if(m_cache_symbols[i] == symbol) return i;
      if(!create) return -1;
      int n = ArraySize(m_cache_symbols);
      ArrayResize(m_cache_symbols, n+1);
      ArrayResize(m_cache_history_generation, n+1);
      ArrayResize(m_cache_last_event_ms, n+1);
      ArrayResize(m_cache_ready, n+1);
      ArrayResize(m_cache_reason, n+1);
      m_cache_symbols[n] = symbol;
      m_cache_history_generation[n] = -1;
      m_cache_last_event_ms[n] = 0;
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

   bool _ReadManifest(string &reason) {
      reason = "";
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
      if(JsonGetString(json, "schema_version", "") != "bybit_spot_active_universe_v1" ||
         JsonGetString(json, "venue", "") != "BYBIT" ||
         JsonGetString(json, "category", "") != "spot"){
         reason = "bybit_manifest_contract_mismatch";
         return false;
      }
      long generated = (long)JsonGetNumber(json, "generated_at_ms", 0.0);
      long now_ms = (long)TimeGMT() * 1000;
      if(generated <= 0 || now_ms < generated || now_ms - generated > (long)MathMax(1, InpBybitManifestMaxAgeSec) * 1000){
         reason = "bybit_manifest_stale_or_clock_invalid";
         return false;
      }
      m_manifest = json;
      string instance_id = JsonGetString(json, "service_instance_id", "");
      if(StringLen(instance_id) == 0){ reason = "bybit_service_instance_missing"; return false; }
      if(StringLen(m_service_instance_id) > 0 && instance_id != m_service_instance_id){
         for(int i=0; i<ArraySize(m_cache_symbols); i++){
            m_cache_history_generation[i] = -1;
            m_cache_last_event_ms[i] = 0;
            m_cache_ready[i] = false;
            m_cache_reason[i] = "python_service_restarted";
         }
      }
      m_service_instance_id = instance_id;
      m_generation = (long)JsonGetNumber(json, "generation", 0.0);
      m_generated_at_ms = generated;
      return true;
   }

   bool _EnsureCustomSymbol(const string item, string &reason) {
      string symbol = JsonGetString(item, "mt5_symbol", "");
      string bybit = JsonGetString(item, "bybit_symbol", "");
      string base = JsonGetString(item, "base_coin", "");
      string quote = JsonGetString(item, "quote_coin", "");
      double tick = JsonGetNumber(item, "tick_size", 0.0);
      double step = JsonGetNumber(item, "qty_step", 0.0);
      double min_qty = JsonGetNumber(item, "min_qty", 0.0);
      double max_qty = JsonGetNumber(item, "max_limit_qty", 0.0);
      double min_notional = JsonGetNumber(item, "min_notional", 0.0);
      if(StringLen(symbol) == 0 || StringLen(bybit) == 0 || StringLen(base) == 0 ||
         StringLen(quote) == 0 || tick <= 0.0 || step <= 0.0 || min_qty <= 0.0 ||
         max_qty <= 0.0 || min_notional <= 0.0){
         reason = "bybit_symbol_metadata_incomplete";
         return false;
      }
      bool custom = false;
      if(SymbolExist(symbol, custom) && !custom){
         reason = "bybit_mapping_collides_with_broker_symbol";
         return false;
      }
      if(!SymbolExist(symbol, custom) && !CustomSymbolCreate(symbol, "Bybit Spot", "")){
         reason = "custom_symbol_create_failed:" + IntegerToString(GetLastError());
         return false;
      }
      ResetLastError();
      bool ok = true;
      ok = CustomSymbolSetString(symbol, SYMBOL_DESCRIPTION, "Bybit Spot " + bybit) && ok;
      ok = CustomSymbolSetString(symbol, SYMBOL_CURRENCY_BASE, base) && ok;
      ok = CustomSymbolSetString(symbol, SYMBOL_CURRENCY_PROFIT, quote) && ok;
      ok = CustomSymbolSetString(symbol, SYMBOL_CURRENCY_MARGIN, quote) && ok;
      ok = CustomSymbolSetInteger(symbol, SYMBOL_DIGITS, _DigitsFromTick(tick)) && ok;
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
      if(!SymbolSelect(symbol, true)){
         reason = "custom_symbol_select_failed";
         return false;
      }
      return true;
   }

   bool _ImportHistory(const string item, string &reason) {
      string symbol = JsonGetString(item, "mt5_symbol", "");
      string bybit = JsonGetString(item, "bybit_symbol", "");
      long generation = (long)JsonGetNumber(item, "history_generation", 0.0);
      int cache = _CacheIndex(symbol, true);
      if(generation <= 0){ reason = "history_generation_missing"; return false; }
      if(m_cache_history_generation[cache] == generation && Bars(symbol, PERIOD_M1) > 0) return true;
      string path = InpBusRoot + "\\bybit\\market\\" + bybit + ".history.csv";
      int h = FileOpen(path, FILE_READ|FILE_CSV|FILE_ANSI|FILE_COMMON|FILE_SHARE_READ, ',');
      if(h == INVALID_HANDLE){ reason = "history_file_missing"; return false; }
      MqlRates rates[];
      int count = 0;
      while(!FileIsEnding(h)){
         long epoch = (long)FileReadNumber(h);
         double open = FileReadNumber(h);
         double high = FileReadNumber(h);
         double low = FileReadNumber(h);
         double close = FileReadNumber(h);
         long tick_volume = (long)FileReadNumber(h);
         double real_volume = FileReadNumber(h);
         FileReadNumber(h); // quote turnover remains in the Python manifest/feed metadata.
         if(epoch <= 0 || open <= 0.0 || high < MathMax(open, close) || low > MathMin(open, close) ||
            tick_volume < 0 || real_volume < 0.0){
            FileClose(h);
            reason = "history_row_invalid";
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
         count++;
      }
      FileClose(h);
      if(count < 180000){ reason = "insufficient_history_for_strategy_timeframes"; return false; }
      int replaced = CustomRatesReplace(symbol, rates[0].time, rates[count-1].time, rates);
      if(replaced != count){ reason = "custom_history_replace_incomplete"; return false; }
      m_cache_history_generation[cache] = generation;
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
      long now_ms = (long)TimeGMT() * 1000;
      long freshest_safe = MathMin(event_ms, ticker_ms);
      if(freshest_safe <= 0 || now_ms < freshest_safe ||
         now_ms - freshest_safe > (long)MathMax(1, InpBybitManifestMaxAgeSec) * 1000){
         reason = "live_market_data_stale_or_clock_invalid";
         return false;
      }
      int cache = _CacheIndex(symbol, true);
      if(m_cache_last_event_ms[cache] > event_ms){
         reason = "live_market_update_out_of_order";
         return false;
      }
      double bid = JsonGetNumber(json, "bid", 0.0);
      double ask = JsonGetNumber(json, "ask", 0.0);
      double last = JsonGetNumber(json, "last", 0.0);
      string bar = JsonGetObject(json, "bar", "");
      long start_ms = (long)JsonGetNumber(bar, "start_ms", 0.0);
      if(bid <= 0.0 || ask < bid || last <= 0.0 || start_ms <= 0 || (start_ms % 60000) != 0){
         reason = "live_market_prices_or_boundary_invalid";
         return false;
      }
      if(event_ms > m_cache_last_event_ms[cache]){
         MqlRates rate[1];
         ZeroMemory(rate[0]);
         rate[0].time = (datetime)(start_ms / 1000);
         rate[0].open = JsonGetNumber(bar, "open", 0.0);
         rate[0].high = JsonGetNumber(bar, "high", 0.0);
         rate[0].low = JsonGetNumber(bar, "low", 0.0);
         rate[0].close = JsonGetNumber(bar, "close", 0.0);
         double volume = JsonGetNumber(bar, "volume", 0.0);
         double step = JsonGetNumber(item, "qty_step", 0.0);
         if(rate[0].open <= 0.0 || rate[0].high < MathMax(rate[0].open, rate[0].close) ||
            rate[0].low > MathMin(rate[0].open, rate[0].close) || volume < 0.0 || step <= 0.0){
            reason = "live_market_bar_invalid";
            return false;
         }
         rate[0].tick_volume = (long)MathMax(0.0, MathFloor(volume / step));
         rate[0].real_volume = (long)MathMax(0.0, MathFloor(volume));
         if(CustomRatesUpdate(symbol, rate) != 1){ reason = "custom_live_bar_update_failed"; return false; }
         MqlTick ticks[1];
         ZeroMemory(ticks[0]);
         ticks[0].time_msc = event_ms;
         ticks[0].time = (datetime)(event_ms / 1000);
         ticks[0].bid = bid;
         ticks[0].ask = ask;
         ticks[0].last = last;
         ticks[0].flags = TICK_FLAG_BID|TICK_FLAG_ASK|TICK_FLAG_LAST;
         if(CustomTicksAdd(symbol, ticks) != 1){ reason = "custom_tick_update_failed"; return false; }
         m_cache_last_event_ms[cache] = event_ms;
      }
      return true;
   }

   bool _FindItemIn(const string manifest, const string mt5_symbol, string &item) {
      item = "";
      string array = JsonGetArray(manifest, "symbols", "[]");
      int count = JsonArrayObjectCount(array);
      for(int i=0; i<count; i++){
         string candidate = "";
         if(!JsonArrayGetObject(array, i, candidate)) return false;
         if(JsonGetString(candidate, "mt5_symbol", "") == mt5_symbol){ item = candidate; return true; }
      }
      return false;
   }

   bool _FindManifestItem(const string mt5_symbol, string &item) {
      return _FindItemIn(m_manifest, mt5_symbol, item);
   }

public:
   CBybitBridge(): m_bus(InpBusRoot) {
      m_generation = 0;
      m_generated_at_ms = 0;
      m_service_instance_id = "";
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
      long now_ms = (long)TimeGMT() * 1000;
      bool fresh = (generated > 0 && now_ms >= generated &&
                    now_ms - generated <= (long)MathMax(1, InpBybitManifestMaxAgeSec) * 1000);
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
      return true;
   }

   bool Maintain(string &reason) {
      if(InpExecutionVenue != PO3_EXECUTION_BYBIT){ reason = ""; return true; }
      if(!_ReadManifest(reason)) return false;
      string symbols = JsonGetArray(m_manifest, "symbols", "[]");
      int count = JsonArrayObjectCount(symbols);
      bool all_ok = true;
      for(int i=0; i<count; i++){
         string item = "", item_reason = "";
         if(!JsonArrayGetObject(symbols, i, item)){ all_ok = false; continue; }
         string mt5_symbol = JsonGetString(item, "mt5_symbol", "");
         if(!_EnsureCustomSymbol(item, item_reason) ||
            !_ImportHistory(item, item_reason) ||
            !_ApplyLive(item, item_reason)){
            _SetState(mt5_symbol, false, item_reason);
            all_ok = false;
            continue;
         }
         _SetState(mt5_symbol, true, "ok");
      }
      if(!all_ok && StringLen(reason) == 0) reason = "one_or_more_bybit_symbols_not_ready";
      return all_ok;
   }

   bool LoadScanSnapshot(string &out_symbols[], string &reason) {
      ArrayResize(out_symbols, 0);
      m_scan_snapshot_active = false;
      m_scan_manifest = "";
      if(!_ReadManifest(reason)) return false;
      m_scan_manifest = m_manifest;
      m_scan_snapshot_active = true;
      string symbols = JsonGetArray(m_scan_manifest, "symbols", "[]");
      int count = JsonArrayObjectCount(symbols);
      for(int i=0; i<count; i++){
         string item = "";
         if(!JsonArrayGetObject(symbols, i, item)){ reason = "manifest_symbol_parse_failed"; return false; }
         if(!JsonGetBool(item, "active_universe", false) ||
            !JsonGetBool(item, "allow_new_entries", false)) continue;
         string symbol = JsonGetString(item, "mt5_symbol", "");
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
   }

   bool EntryReady(const string mt5_symbol, string &reason) {
      if(!_ReadManifest(reason)) return false;
      string item = "";
      string authority_manifest = (m_scan_snapshot_active ? m_scan_manifest : m_manifest);
      if(!_FindItemIn(authority_manifest, mt5_symbol, item)){ reason = "symbol_not_in_authoritative_manifest"; return false; }
      if(!JsonGetBool(item, "active_universe", false)){ reason = "managed_only_new_entry_blocked"; return false; }
      if(!JsonGetBool(item, "allow_new_entries", false)){ reason = "manifest_blocks_new_entries"; return false; }
      if(!JsonGetBool(item, "history_ready", false) || !JsonGetBool(item, "feed_healthy", false)){
         reason = "manifest_market_data_not_ready";
         return false;
      }
      int cache = _CacheIndex(mt5_symbol, false);
      if(cache < 0 || !m_cache_ready[cache]){
         string sync_reason = "";
         if(!_EnsureCustomSymbol(item, sync_reason) || !_ImportHistory(item, sync_reason) || !_ApplyLive(item, sync_reason)){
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

   bool Mapping(const string mt5_symbol, string &bybit_symbol, string &reason) {
      if(!_ReadManifest(reason)) return false;
      string item = "";
      if(!_FindManifestItem(mt5_symbol, item)){ reason = "symbol_mapping_missing"; return false; }
      bybit_symbol = JsonGetString(item, "bybit_symbol", "");
      if(StringLen(bybit_symbol) == 0){ reason = "bybit_symbol_mapping_invalid"; return false; }
      return true;
   }

   bool CostRates(const string mt5_symbol, double &fee_rate, double &slippage_rate) {
      fee_rate = 0.0;
      slippage_rate = 0.0;
      string reason = "", item = "";
      if(!_ReadManifest(reason) || !_FindManifestItem(mt5_symbol, item)) return false;
      fee_rate = JsonGetNumber(item, "estimated_taker_fee_rate", -1.0);
      slippage_rate = JsonGetNumber(item, "estimated_slippage_rate", -1.0);
      return (fee_rate >= 0.0 && slippage_rate >= 0.0 && fee_rate <= 0.05 && slippage_rate <= 0.05);
   }

   bool QueueOpenLimit(const string mt5_symbol,
                       const string system_request_id,
                       const string candidate_hash,
                       const string execution_fingerprint,
                       const double entry,
                       const double stop_loss,
                       const double take_profit,
                       const double risk_money,
                       const double risk_percent,
                       const double max_risk_percent,
                       const double strategy_multiplier,
                       const double ai_multiplier,
                       string &request_id,
                       string &reason) {
      string bybit_symbol = "";
      if(!EntryReady(mt5_symbol, reason) || !Mapping(mt5_symbol, bybit_symbol, reason)) return false;
      if(entry <= 0.0 || stop_loss <= 0.0 || take_profit <= 0.0 || !(stop_loss < entry && entry < take_profit)){
         reason = "spot_long_protection_geometry_invalid";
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
      json += JsonKVStr("order_type", "LIMIT") + ",";
      json += JsonKVStr("bybit_symbol", bybit_symbol) + ",";
      json += JsonKVStr("mt5_symbol", mt5_symbol) + ",";
      json += JsonKVNum("entry", entry, 12) + ",";
      json += JsonKVNum("stop_loss", stop_loss, 12) + ",";
      json += JsonKVNum("take_profit", take_profit, 12) + ",";
      json += "\"expires_at_ms\":" + IntegerToString(expires_ms) + ",";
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

#endif
