#ifndef __PO3_EXECUTED_VOLUME_MQH__
#define __PO3_EXECUTED_VOLUME_MQH__

#include "Config.mqh"
#include "Types.mqh"
#include "JsonLite.mqh"

#define PO3_VOLUME_STAGE_COUNT 6

struct PO3VolumeWindow {
   datetime first;
   datetime last;
   int seconds;
};

struct PO3VolumeResult {
   string quality;
   int samples;
   int missing_windows;
   double event_volume;
   double baseline;
   double rvol;
   double percentile;
   double acceleration;
   double anomaly;
   bool event_available;
   bool baseline_available;
   bool baseline_spike_present;
   bool acceleration_available;
   bool anomaly_available;
};

struct PO3VolumeRule {
   ENUM_PO3_VOLUME_MODE mode;
   bool maximum;
   double rvol;
   double percentile;
};

void PO3VolumeRuleFor(const int stage, PO3VolumeRule &rule) {
   rule.maximum = (stage == 0 || stage == 4);
   switch(stage){
      case 0: rule.mode = InpPO3AccumulationVolumeMode; rule.rvol = InpPO3AccumulationMaxRVOL; rule.percentile = InpPO3AccumulationMaxPercentile; break;
      case 1: rule.mode = InpPO3SweepVolumeMode; rule.rvol = InpPO3SweepMinRVOL; rule.percentile = InpPO3SweepMinPercentile; break;
      case 2: rule.mode = InpPO3ReactionVolumeMode; rule.rvol = InpPO3ReactionMinRVOL; rule.percentile = InpPO3ReactionMinPercentile; break;
      case 3: rule.mode = InpPO3DisplacementVolumeMode; rule.rvol = InpPO3DisplacementMinRVOL; rule.percentile = InpPO3DisplacementMinPercentile; break;
      case 4: rule.mode = InpPO3RetracementVolumeMode; rule.rvol = InpPO3RetracementMaxRVOL; rule.percentile = InpPO3RetracementMaxPercentile; break;
      case 5: rule.mode = InpPO3EntryVolumeMode; rule.rvol = InpPO3EntryMinRVOL; rule.percentile = InpPO3EntryMinPercentile; break;
   }
}

bool PO3StageVolumeEnabled() {
   return (InpPO3AccumulationVolumeMode != PO3_VOLUME_DISABLED ||
           InpPO3SweepVolumeMode != PO3_VOLUME_DISABLED ||
           InpPO3ReactionVolumeMode != PO3_VOLUME_DISABLED ||
           InpPO3DisplacementVolumeMode != PO3_VOLUME_DISABLED ||
           InpPO3RetracementVolumeMode != PO3_VOLUME_DISABLED ||
           InpPO3EntryVolumeMode != PO3_VOLUME_DISABLED);
}

bool PO3StageVolumeInputsValid() {
   if(!PO3StageVolumeEnabled()) return true;
   if(InpPO3VolumeLookback < InpPO3VolumeMinSamples || InpPO3VolumeLookback > 2000 ||
      InpPO3VolumeMinSamples < 2 || !MathIsValidNumber(InpPO3VolumeTrimFraction) ||
      InpPO3VolumeTrimFraction < 0 || InpPO3VolumeTrimFraction >= 0.5 ||
      !MathIsValidNumber(InpPO3VolumeReward) || InpPO3VolumeReward < 0 ||
      !MathIsValidNumber(InpPO3VolumePenalty) || InpPO3VolumePenalty < 0) return false;
   for(int i=0; i<PO3_VOLUME_STAGE_COUNT; i++){
      PO3VolumeRule rule;
      PO3VolumeRuleFor(i, rule);
      if(rule.mode == PO3_VOLUME_DISABLED) continue;
      if(!MathIsValidNumber(rule.rvol) || rule.rvol < -1 ||
         !MathIsValidNumber(rule.percentile) || rule.percentile < -1 || rule.percentile > 100 ||
         (rule.rvol < 0 && rule.percentile < 0)) return false;
   }
   return true;
}

string PO3VolumeStageName(const int stage) {
   switch(stage){
      case 0: return "accumulation";
      case 1: return "liquidity_sweep";
      case 2: return "reaction";
      case 3: return "displacement";
      case 4: return "retracement";
      default: return "entry_confirmation";
   }
}

// Unsigned Bybit M1 trade volume in IEEE 754 doubles, with an explicit
// missing-minute marker. This deliberately does not read MT5 volume fields.
class CPO3VolumeFile {
private:
   int m_handle;
   datetime m_first;
   int m_count;
public:
   CPO3VolumeFile() { m_handle = INVALID_HANDLE; m_first = 0; m_count = 0; }
   ~CPO3VolumeFile() { Close(); }
   void Close() {
      if(m_handle != INVALID_HANDLE) FileClose(m_handle);
      m_handle = INVALID_HANDLE;
      m_first = 0;
      m_count = 0;
   }
   datetime End() const { return (datetime)((long)m_first + (long)m_count * 60); }
   bool Open(const string path, const int product, string &reason) {
      Close();
      m_handle = FileOpen(path, FILE_READ|FILE_BIN|FILE_COMMON|FILE_SHARE_READ|FILE_SHARE_WRITE);
      if(m_handle == INVALID_HANDLE){ reason = "MISSING_VOLUME_SOURCE"; return false; }
      int magic = FileReadInteger(m_handle, INT_VALUE);
      int category = FileReadInteger(m_handle, INT_VALUE);
      m_first = (datetime)FileReadLong(m_handle);
      m_count = FileReadInteger(m_handle, INT_VALUE);
      if(magic != 0x31305650 || category != product || m_first <= 0 ||
         m_first % 60 != 0 || m_count <= 0 ||
         FileSize(m_handle) != (ulong)(20 + (long)m_count * 8)){
         Close();
         reason = (category != product ? "INCONSISTENT_VOLUME_UNITS" : "INVALID_VOLUME_SOURCE");
         return false;
      }
      return true;
   }
   void Copy(const datetime from, const datetime until, const datetime destination_start, double &destination[]) {
      if(m_handle == INVALID_HANDLE) return;
      datetime first = (from > m_first ? from : m_first);
      datetime last = (until < End() ? until : End());
      if(first >= last) return;
      int index = (int)((first - destination_start) / 60);
      int count = (int)((last - first) / 60);
      if(!FileSeek(m_handle, 20 + ((first - m_first) / 60) * 8, SEEK_SET)) return;
      int read = (int)FileReadArray(m_handle, destination, index, count);
      for(int i=MathMax(0, read); i<count; i++) destination[index+i] = -1.0;
   }
};

bool PO3SumVolume(const double &values[], const int start, const int width, double &sum) {
   sum = 0;
   for(int i=start; i<start+width; i++){
      if(values[i] < 0 || !MathIsValidNumber(values[i])) return false;
      sum += values[i];
   }
   return MathIsValidNumber(sum);
}

void PO3MeasureVolume(const double &minutes[], const int minutes_per_bar, const int bars_in_event,
                      const int lookback, const int minimum, const ENUM_PO3_VOLUME_BASELINE method,
                      const double trim_fraction, PO3VolumeResult &result) {
   ZeroMemory(result);
   int previous_bars = lookback + bars_in_event - 1;
   int required = previous_bars + bars_in_event;
   if(minutes_per_bar < 1 || bars_in_event < 1 || lookback < minimum || minimum < 2 ||
      (long)required * minutes_per_bar != ArraySize(minutes)){
      result.quality = "INVALID_VOLUME_WINDOW";
      return;
   }
   double bars[], baseline[];
   ArrayResize(bars, required);
   ArrayResize(baseline, lookback);
   for(int i=0; i<required; i++){
      double sum = 0;
      bars[i] = (PO3SumVolume(minutes, i * minutes_per_bar, minutes_per_bar, sum) ? sum : -1.0);
   }
   if(!PO3SumVolume(bars, previous_bars, bars_in_event, result.event_volume)){
      result.quality = "MISSING_EVENT_VOLUME";
      return;
   }
   result.event_available = true;
   double mean = 0, m2 = 0;
   double maximum = 0;
   for(int i=0; i<lookback; i++){
      double value = 0;
      if(!PO3SumVolume(bars, i, bars_in_event, value)){ result.missing_windows++; continue; }
      baseline[result.samples++] = value;
      maximum = MathMax(maximum, value);
      double delta = value - mean;
      mean += delta / result.samples;
      m2 += delta * (value - mean);
   }
   if(result.samples < minimum){
      result.quality = "INSUFFICIENT_VALID_HISTORY";
      return;
   }
   int below = 0, equal = 0;
   for(int i=0; i<result.samples; i++){
      if(baseline[i] < result.event_volume) below++;
      else if(baseline[i] == result.event_volume) equal++;
   }
   result.percentile = 100.0 * (below + 0.5 * equal) / result.samples;
   double preceding = 0;
   if(PO3SumVolume(bars, lookback-1, bars_in_event, preceding) && preceding > 0){
      result.acceleration = result.event_volume / preceding - 1.0;
      result.acceleration_available = MathIsValidNumber(result.acceleration);
   }
   if(m2 > 0 && MathIsValidNumber(m2)){
      double spread = MathSqrt(m2 / result.samples);
      result.anomaly = (result.event_volume - mean) / spread;
      result.anomaly_available = MathIsValidNumber(result.anomaly);
      result.baseline_spike_present = (maximum - mean > 3.0 * spread);
   }
   result.baseline = mean;
   if(method == PO3_VOLUME_EMA){
      double alpha = 2.0 / (lookback + 1);
      result.baseline = baseline[0];
      for(int i=1; i<result.samples; i++) result.baseline += alpha * (baseline[i] - result.baseline);
   } else if(method == PO3_VOLUME_MEDIAN || method == PO3_VOLUME_TRIMMED_MEAN){
      ArrayResize(baseline, result.samples);
      ArraySort(baseline);
      int mid = result.samples / 2;
      if(method == PO3_VOLUME_MEDIAN){
         result.baseline = (result.samples % 2 == 0 ? 0.5 * baseline[mid-1] + 0.5 * baseline[mid] : baseline[mid]);
      } else {
         int trim = (int)MathFloor(result.samples * trim_fraction);
         result.baseline = 0;
         for(int i=trim; i<result.samples-trim; i++)
            result.baseline += (baseline[i] - result.baseline) / (i-trim+1);
      }
   }
   if(result.baseline <= 0 || !MathIsValidNumber(result.baseline)){
      result.quality = "ZERO_OR_INVALID_BASELINE";
      return;
   }
   result.baseline_available = true;
   result.rvol = result.event_volume / result.baseline;
   result.quality = (MathIsValidNumber(result.rvol) ? "OK" : "INVALID_RVOL");
}

void PO3ReadStageVolume(CPO3VolumeFile &history, CPO3VolumeFile &tail, const PO3VolumeWindow &window,
                        const datetime decision, PO3VolumeResult &result) {
   ZeroMemory(result);
   int seconds = window.seconds;
   if(window.first <= 0 || window.last < window.first){
      result.quality = "EVENT_NOT_CONFIRMED";
      return;
   }
   if(seconds <= 0 || seconds % 60 != 0 || window.first % 60 != 0 ||
      (window.last-window.first) % seconds != 0){
      result.quality = "INVALID_VOLUME_WINDOW";
      return;
   }
   datetime end = window.last + seconds;
   if(end > decision){ result.quality = "INCOMPLETE_EVENT"; return; }
   long event_bars = (window.last-window.first) / seconds + 1;
   long preceding = InpPO3VolumeLookback + event_bars - 1;
   datetime begin = (datetime)((long)window.first - preceding * seconds);
   long count = (end - begin) / 60;
   if(begin <= 0 || count <= 0 || count > 4000000){
      result.quality = "INVALID_VOLUME_WINDOW";
      return;
   }
   double minutes[];
   if(ArrayResize(minutes, (int)count) != count){ result.quality = "VOLUME_ALLOCATION_FAILED"; return; }
   ArrayInitialize(minutes, -1.0);
   history.Copy(begin, end, begin, minutes);
   tail.Copy((begin > history.End() ? begin : history.End()), end, begin, minutes);
   PO3MeasureVolume(minutes, seconds / 60, (int)event_bars, InpPO3VolumeLookback,
                    InpPO3VolumeMinSamples, InpPO3VolumeBaseline, InpPO3VolumeTrimFraction, result);
}

string PO3VolumeNumber(const double value) {
   return (MathIsValidNumber(value) ? StringFormat("%.17g", value) : "null");
}

string PO3VolumeEvidence(const PO3VolumeWindow &window, const PO3VolumeRule &rule,
                         const PO3VolumeResult &result, const string verdict, const string reason) {
   bool measured = (result.quality == "OK");
   string s = "{" + JsonKVStr("mode", EnumToString(rule.mode)) + "," +
              JsonKVStr("data_quality", result.quality) + "," +
              JsonKVStr("result", verdict) + "," + JsonKVStr("reason", reason) + "," +
              "\"start\":" + IntegerToString((long)window.first) + "," +
              "\"last_start\":" + IntegerToString((long)window.last) + "," +
              JsonKVInt("timeframe_seconds", window.seconds) + "," +
              JsonKVInt("baseline_sample_size", result.samples) + "," +
              JsonKVInt("missing_baseline_windows", result.missing_windows) + "," +
              JsonKVBool("maximum", rule.maximum) + ",";
   s += "\"rvol_threshold\":" + (rule.rvol >= 0 ? PO3VolumeNumber(rule.rvol) : "null") + ",";
   s += "\"percentile_threshold\":" + (rule.percentile >= 0 ? PO3VolumeNumber(rule.percentile) : "null") + ",";
   s += "\"event_volume\":" + (result.event_available ? PO3VolumeNumber(result.event_volume) : "null") + ",";
   s += "\"baseline_volume\":" + (result.baseline_available ? PO3VolumeNumber(result.baseline) : "null") + ",";
   s += "\"rvol\":" + (measured ? PO3VolumeNumber(result.rvol) : "null") + ",";
   s += "\"historical_percentile\":" + (measured ? PO3VolumeNumber(result.percentile) : "null") + ",";
   s += "\"volume_acceleration\":" + (result.acceleration_available ? PO3VolumeNumber(result.acceleration) : "null") + ",";
   s += "\"anomaly_score\":" + (result.anomaly_available ? PO3VolumeNumber(result.anomaly) : "null") + ",";
   s += JsonKVBool("baseline_spike_present", result.baseline_spike_present) + "}";
   return s;
}

string PO3EvaluateVolumeStages(CPO3VolumeFile &history, CPO3VolumeFile &tail,
                               const PO3VolumeWindow &windows[], const datetime decision,
                               const string source_status, const string symbol, const int product,
                               double &score, string &rejection) {
   bool soft_pass = false, soft_fail = false;
   rejection = "";
   PO3VolumeResult measurements[PO3_VOLUME_STAGE_COUNT];
   string stages = "{";
   for(int i=0; i<PO3_VOLUME_STAGE_COUNT; i++){
      if(i > 0) stages += ",";
      PO3VolumeRule rule;
      PO3VolumeRuleFor(i, rule);
      PO3VolumeResult result;
      ZeroMemory(result);
      string verdict = "DISABLED", detail = "";
      if(rule.mode == PO3_VOLUME_DISABLED) result.quality = "DISABLED";
      else {
         if(source_status != "") result.quality = source_status;
         else PO3ReadStageVolume(history, tail, windows[i], decision, result);
         bool valid = (result.quality == "OK");
         bool rvol_ok = (rule.rvol < 0 || (rule.maximum ? result.rvol <= rule.rvol : result.rvol >= rule.rvol));
         bool percentile_ok = (rule.percentile < 0 ||
            (rule.maximum ? result.percentile <= rule.percentile : result.percentile >= rule.percentile));
         bool matches = (valid && rvol_ok && percentile_ok);
         detail = (!valid ? result.quality : (!rvol_ok ? "RVOL_THRESHOLD" :
                   (!percentile_ok ? "PERCENTILE_THRESHOLD" : "THRESHOLDS_SATISFIED")));
         verdict = (matches ? "PASS" : (valid ? "FAIL" : "UNAVAILABLE"));
         if(rule.mode == PO3_VOLUME_HARD_FILTER && !matches && rejection == "")
            rejection = "po3_stage_volume_" + PO3VolumeStageName(i) + ":" + detail;
         if(rule.mode == PO3_VOLUME_SOFT_FILTER){
            if(matches) soft_pass = true;
            else if(valid) soft_fail = true;
         }
      }
      measurements[i] = result;
      stages += "\"" + PO3VolumeStageName(i) + "\":" +
                PO3VolumeEvidence(windows[i], rule, result, verdict, detail);
   }
   // Reward or penalize once. A candle can belong to more than one stage.
   score = (soft_fail ? -InpPO3VolumePenalty : (soft_pass ? InpPO3VolumeReward : 0.0));
   string reaction_sweep = "null", retracement_displacement = "null";
   if(measurements[2].quality == "OK" && measurements[1].quality == "OK" && measurements[1].rvol > 0)
      reaction_sweep = PO3VolumeNumber(measurements[2].rvol / measurements[1].rvol);
   if(measurements[4].quality == "OK" && measurements[3].quality == "OK" && measurements[3].rvol > 0)
      retracement_displacement = PO3VolumeNumber(measurements[4].rvol / measurements[3].rvol);
   string category = (product == 1 ? "spot" : (product == 2 ? "linear" : "inverse"));
   return "{\"schema_version\":\"po3_stage_volume_v1\"," +
      JsonKVStr("symbol", symbol) + "," + JsonKVStr("product", category) + "," +
      JsonKVStr("unit", (product == 3 ? "quote_coin" : "base_coin")) + "," +
      JsonKVStr("baseline_method", EnumToString(InpPO3VolumeBaseline)) + "," +
      JsonKVInt("lookback", InpPO3VolumeLookback) + "," +
      JsonKVStr("hard_rejection", rejection) + "," +
      "\"score_delta\":" + PO3VolumeNumber(score) + "," +
      "\"reaction_to_sweep_rvol\":" + reaction_sweep + "," +
      "\"retracement_to_displacement_rvol\":" + retracement_displacement + "," +
      "\"stages\":" + stages + "}}";
}

#endif
