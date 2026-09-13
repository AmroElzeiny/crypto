"""The coin scan runs on a fixed quarter-hour clock, and its build cost fits it.

Python refreshes the Bybit ranking ``lead`` seconds before every interval
boundary of the UTC clock; the EA scans ``delay`` seconds after the same
boundary.  Both sides compute on the wall clock, so the two cadences cannot
drift apart, and a coin that enters the ranking has ``lead + delay`` seconds to
be fetched and imported into MT5 before the scan that reads it.

No terminal runs here: the MQL half is pinned by source contracts, and the EA's
slot formula is ported once below, pinned to the source, and exercised over a
whole day in several terminal time zones.
"""

from __future__ import annotations

import datetime as dt
import inspect
import json
import logging
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bybit_spot import service as service_module
from bybit_spot.config import BybitConfig, startup_banner, universe_refresh_lead_effective
from bybit_spot.market_data import MarketDataBridge
from bybit_spot.service import (
    UNIVERSE_REFRESH_RETRY_SEC,
    UNIVERSE_STALE_GRACE_SEC,
    BybitSpotService,
    next_universe_refresh_epoch,
)
from tests.mql_sources import mql_expert_root, mql_include_root
from tests.test_bybit_spot_end_to_end import EndToEndRest, config as e2e_config
from tests.test_bybit_spot_universe_market import HistorySource, instrument, raw_bar


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _utc(*parts: int) -> float:
    return dt.datetime(*parts, tzinfo=dt.timezone.utc).timestamp()


def _bybit_env(**extra: str) -> dict[str, str]:
    base = {"EXECUTION_VENUE": "BYBIT", "BYBIT_API_KEY": "k", "BYBIT_API_SECRET": "s"}
    base.update(extra)
    return base


def _ea() -> str:
    return (mql_expert_root() / "PO3_AIGate_ScannerEA.mq5").read_text(encoding="utf-8-sig")


def _include(name: str) -> str:
    return (mql_include_root() / name).read_text(encoding="utf-8-sig")


def _bridge() -> str:
    return _include("BybitBridge.mqh")


# One left-to-right pass, so a "//" inside a string and a quote inside a
# comment are each read as what they are.
_NOT_CODE = re.compile(
    r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])+'", re.DOTALL
)


def _blank(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", match.group(0))


def _function(source: str, signature: str) -> str:
    """``signature`` through the end of its brace-balanced body.

    Braces inside string and character literals (the bridge builds JSON by
    hand) and inside comments are ignored when matching; the text returned is
    the original source.
    """

    start = source.index(signature)
    code = _NOT_CODE.sub(_blank, source)
    depth = 0
    for index in range(code.index("{", start), len(code)):
        if code[index] == "{":
            depth += 1
        elif code[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unbalanced body: {signature}")


def _config_int(name: str) -> int:
    match = re.search(
        rf"^\s*input\s+int\s+{name}\s*=\s*(-?\d+)\s*;", _include("Config.mqh"), re.MULTILINE
    )
    assert match, name
    return int(match.group(1))


def _config_bool(name: str) -> bool:
    match = re.search(
        rf"^\s*input\s+bool\s+{name}\s*=\s*(true|false)\s*;", _include("Config.mqh"), re.MULTILINE
    )
    assert match, name
    return match.group(1) == "true"


def ea_next_scan_time(
    now_local: int,
    *,
    interval_min: int = 15,
    delay_sec: int = 20,
    local_minus_gmt: int = 0,
    aligned: bool = True,
) -> int:
    """Port of ``_NextScanTime`` in PO3_AIGate_ScannerEA.mq5 (pinned below)."""

    interval = max(1, interval_min) * 60
    if not aligned:
        return now_local + interval
    delay = min(max(0, delay_sec), interval - 1)
    gmt_now = now_local - local_minus_gmt
    next_gmt = ((gmt_now - delay) // interval + 1) * interval + delay
    return next_gmt + local_minus_gmt


# ---------------------------------------------------------------------------
# Python: the universe refresh clock
# ---------------------------------------------------------------------------


def test_universe_refreshes_sit_five_minutes_before_every_quarter_hour() -> None:
    assert next_universe_refresh_epoch(_utc(2026, 9, 12, 10, 0, 0), 900, 300) == _utc(2026, 9, 12, 10, 10, 0)
    assert next_universe_refresh_epoch(_utc(2026, 9, 12, 10, 9, 59), 900, 300) == _utc(2026, 9, 12, 10, 10, 0)
    # Strictly after: the refresh that just ran is not due again.
    assert next_universe_refresh_epoch(_utc(2026, 9, 12, 10, 10, 0), 900, 300) == _utc(2026, 9, 12, 10, 25, 0)
    assert next_universe_refresh_epoch(_utc(2026, 9, 12, 10, 55, 0) + 0.5, 900, 300) == _utc(2026, 9, 12, 11, 10, 0)
    assert next_universe_refresh_epoch(_utc(2026, 9, 12, 23, 58, 0), 900, 300) == _utc(2026, 9, 13, 0, 10, 0)


def test_every_refresh_is_strictly_ahead_on_the_boundary_grid_and_within_one_interval() -> None:
    start = _utc(2026, 9, 12, 0, 0, 0)
    for step in range(0, 86_400, 7):
        now = start + step + 0.25
        due = next_universe_refresh_epoch(now, 900, 300)
        assert now < due <= now + 900
        assert (due + 300) % 900 == 0


def test_the_lead_is_clamped_to_half_an_interval() -> None:
    assert universe_refresh_lead_effective(900, 300) == 300
    assert universe_refresh_lead_effective(900, 0) == 0
    assert universe_refresh_lead_effective(900, 5_000) == 450
    assert universe_refresh_lead_effective(900, -5) == 0
    assert next_universe_refresh_epoch(_utc(2026, 9, 12, 10, 0, 0), 900, 5_000) == _utc(2026, 9, 12, 10, 7, 30)
    assert next_universe_refresh_epoch(_utc(2026, 9, 12, 10, 0, 0), 900, 0) == _utc(2026, 9, 12, 10, 15, 0)


def test_scan_cadence_defaults_to_fifteen_minutes_with_a_five_minute_lead() -> None:
    cfg = BybitConfig.from_env(_bybit_env(), load_file=False)
    assert cfg.universe_refresh_sec == 900
    assert cfg.universe_refresh_lead_sec == 300
    zero = BybitConfig.from_env(_bybit_env(BYBIT_UNIVERSE_REFRESH_LEAD_SEC="0"), load_file=False)
    assert zero.universe_refresh_lead_sec == 0
    with pytest.raises(ValueError, match="BYBIT_UNIVERSE_REFRESH_LEAD_SEC=below_minimum"):
        BybitConfig.from_env(_bybit_env(BYBIT_UNIVERSE_REFRESH_LEAD_SEC="-1"), load_file=False)
    with pytest.raises(ValueError, match="BYBIT_UNIVERSE_REFRESH_LEAD_SEC=invalid_integer"):
        BybitConfig.from_env(_bybit_env(BYBIT_UNIVERSE_REFRESH_LEAD_SEC="soon"), load_file=False)
    with pytest.raises(ValueError, match="BYBIT_UNIVERSE_REFRESH_SEC=below_minimum"):
        BybitConfig.from_env(_bybit_env(BYBIT_UNIVERSE_REFRESH_SEC="29"), load_file=False)


def test_the_startup_banner_states_the_schedule_actually_applied() -> None:
    banner = startup_banner(BybitConfig.from_env(_bybit_env(), load_file=False))
    assert (
        "bybit_universe_schedule interval_sec=900 lead_sec=300 alignment=utc_wall_clock"
        " refresh_at=interval_boundary_minus_lead"
    ) in banner
    clamped = startup_banner(
        BybitConfig.from_env(_bybit_env(BYBIT_UNIVERSE_REFRESH_LEAD_SEC="5000"), load_file=False)
    )
    assert "bybit_universe_schedule interval_sec=900 lead_sec=450 " in clamped


def test_the_example_documents_the_schedule_at_its_defaults() -> None:
    example = (Path(__file__).resolve().parents[1] / "bybit_spot_env.example").read_text(encoding="utf-8")
    assignments: dict[str, str] = {}
    for line in example.splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            assignments[key] = value
    assert assignments["BYBIT_UNIVERSE_REFRESH_SEC"] == "900"
    assert assignments["BYBIT_UNIVERSE_REFRESH_LEAD_SEC"] == "300"
    assert assignments["BYBIT_RECONCILE_MIN_LOOKBACK_SEC"] == "86400"


def _schedule_owner(cfg: BybitConfig, fault: str = "") -> SimpleNamespace:
    return SimpleNamespace(config=cfg, universe_fault=fault)


def test_the_service_schedules_refreshes_on_the_wall_clock(monkeypatch, caplog) -> None:
    cfg = BybitConfig.from_env(_bybit_env(), load_file=False)
    monkeypatch.setattr(service_module.time, "time", lambda: _utc(2026, 9, 12, 10, 3, 7))
    monkeypatch.setattr(service_module.time, "monotonic", lambda: 1_000.0)
    with caplog.at_level(logging.INFO, logger="po3.bybit"):
        deadline = BybitSpotService._schedule_universe_refresh(_schedule_owner(cfg))  # type: ignore[arg-type]
    assert deadline == pytest.approx(1_000.0 + 413.0)
    assert "universe_refresh_scheduled next_utc=2026-09-12T10:10:00Z" in caplog.text


def test_a_failed_refresh_is_retried_within_a_minute_and_never_after_its_next_slot(
    monkeypatch, caplog
) -> None:
    cfg = BybitConfig.from_env(_bybit_env(), load_file=False)
    monkeypatch.setattr(service_module.time, "monotonic", lambda: 500.0)
    monkeypatch.setattr(service_module.time, "time", lambda: _utc(2026, 9, 12, 10, 3, 7))
    with caplog.at_level(logging.WARNING, logger="po3.bybit"):
        retry = BybitSpotService._schedule_universe_retry(  # type: ignore[arg-type]
            _schedule_owner(cfg, "universe_refresh_failed:TimeoutError")
        )
    assert retry == pytest.approx(500.0 + UNIVERSE_REFRESH_RETRY_SEC)
    assert "universe_refresh_retry_scheduled in_sec=60.0 fault=universe_refresh_failed:TimeoutError" in caplog.text
    monkeypatch.setattr(service_module.time, "time", lambda: _utc(2026, 9, 12, 10, 9, 30))
    assert BybitSpotService._schedule_universe_retry(_schedule_owner(cfg)) == pytest.approx(530.0)  # type: ignore[arg-type]


def test_the_run_loop_reschedules_from_the_wall_clock_after_every_refresh() -> None:
    source = inspect.getsource(BybitSpotService.run)
    loop = source[source.index("while not self.stop_event.is_set():") :]
    assert "next_refresh = self._schedule_universe_refresh()" in source
    refresh = loop.index("self.refresh_universe(block_on_history=False)")
    failure = loop.index("next_refresh = self._schedule_universe_retry()")
    success = loop.index("next_refresh = self._schedule_universe_refresh()")
    assert refresh < loop.rindex("except Exception", 0, failure) < failure < success
    # No "one interval after the last refresh" cadence remains: it drifted by
    # the length of every refresh and ignored the EA's boundaries.
    assert "universe_refresh_sec" not in source


def test_refresh_jitter_inside_the_grace_never_flips_the_universe_stale(tmp_path: Path) -> None:
    assert 0 < UNIVERSE_STALE_GRACE_SEC < 300
    service = BybitSpotService(e2e_config(tmp_path), rest=EndToEndRest())  # type: ignore[arg-type]
    try:
        service.refresh_universe()
        path = service.bus.bybit / "active_universe.json"
        interval = service.config.universe_refresh_sec
        now_ms = int(time.time() * 1000)
        service.last_universe_refresh_ms = now_ms - (interval + UNIVERSE_STALE_GRACE_SEC - 30) * 1000
        service.publish_manifest()
        assert json.loads(path.read_text(encoding="utf-8"))["universe_fresh"] is True
        service.last_universe_refresh_ms = now_ms - (interval + UNIVERSE_STALE_GRACE_SEC + 30) * 1000
        service.publish_manifest()
        assert json.loads(path.read_text(encoding="utf-8"))["universe_fresh"] is False
    finally:
        service.close()


def test_history_generation_is_published_only_after_its_file_is_written(tmp_path: Path) -> None:
    """The EA imports whatever file sits under the generation it reads.

    The manifest publishes generations from another thread, so a generation
    bumped before its file is written can be imported with the previous
    file's bars -- and the EA never looks at that generation again.
    """

    bridge = MarketDataBridge(tmp_path, stale_after_sec=10, clock_ms=lambda: 1_100_000)
    inst = instrument("AAAUSDT")
    generation_at_write: list[int] = []
    write_history = bridge._write_history

    def spy(state) -> None:  # type: ignore[no-untyped-def]
        generation_at_write.append(state.history_generation)
        write_history(state)

    bridge._write_history = spy  # type: ignore[method-assign]
    state = bridge.bootstrap(
        HistorySource([raw_bar(840_000, "10"), raw_bar(900_000, "11")]), inst, bars_required=2
    )
    assert generation_at_write == [0] and state.history_generation == 1
    bridge.set_connected(False)
    state = bridge.resync(
        HistorySource([raw_bar(900_000, "11"), raw_bar(960_000, "12"), raw_bar(1_020_000, "13")]),
        inst,
    )
    assert generation_at_write == [0, 1] and state.history_generation == 2
    live = json.loads((tmp_path / "AAAUSDT.live.json").read_text(encoding="utf-8"))
    assert live["history_generation"] == 2


# ---------------------------------------------------------------------------
# EA: the scan clock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("offset_min", [0, 180, -300, 345, 570, -210])
def test_ea_scan_slots_are_quarter_hours_of_utc_in_any_terminal_zone(offset_min: int) -> None:
    offset = offset_min * 60
    start = int(_utc(2026, 9, 12, 0, 0, 0))
    for step in range(0, 86_400, 11):
        now_gmt = start + step
        slot_gmt = ea_next_scan_time(now_gmt + offset, local_minus_gmt=offset) - offset
        # Strictly ahead and within one interval: a scan that overran its
        # interval takes the next free slot instead of starting back-to-back.
        assert now_gmt < slot_gmt <= now_gmt + 900
        stamp = dt.datetime.fromtimestamp(slot_gmt, dt.timezone.utc)
        assert (stamp.minute % 15, stamp.second) == (0, 20)
    assert ea_next_scan_time(1_000, aligned=False) == 1_900


def test_the_ported_slot_formula_is_the_one_the_ea_runs() -> None:
    body = _function(_ea(), "datetime _NextScanTime(const datetime now)")
    for line in (
        "long interval = (long)MathMax(1, InpScanIntervalMinutes) * 60;",
        "if(!InpScanAlignToIntervalBoundary) return (datetime)((long)now + interval);",
        "if(delay < 0) delay = 0;",
        "if(delay > interval - 1) delay = interval - 1;",
        "long gmt_now = (long)now - local_minus_gmt;",
        "long next_gmt = ((gmt_now - delay) / interval + 1) * interval + delay;",
        "return (datetime)(next_gmt + local_minus_gmt);",
    ):
        assert line in body, line
    assert "TimeGMT()" in body and "TimeLocal()" in body


def test_python_refresh_and_ea_scan_share_one_clock_and_the_refresh_comes_first() -> None:
    cfg = BybitConfig.from_env(_bybit_env(), load_file=False)
    interval = _config_int("InpScanIntervalMinutes") * 60
    delay = _config_int("InpScanBoundaryDelaySec")
    lead = universe_refresh_lead_effective(cfg.universe_refresh_sec, cfg.universe_refresh_lead_sec)
    assert _config_bool("InpScanAlignToIntervalBoundary") is True
    assert interval == cfg.universe_refresh_sec == 900
    assert 0 < delay < interval and 0 < lead and lead + delay < interval
    day = int(_utc(2026, 9, 12, 0, 0, 0))
    for k in range(96):
        boundary = day + k * interval
        refresh = next_universe_refresh_epoch(boundary - interval, interval, cfg.universe_refresh_lead_sec)
        scan = ea_next_scan_time(boundary - 1, interval_min=interval // 60, delay_sec=delay)
        assert (refresh, scan) == (boundary - lead, boundary + delay)


def test_every_ea_scheduling_site_uses_the_aligned_slot() -> None:
    ea = _ea()
    end_scan = _function(ea, "void _EndScan()")
    assert "g_next_scan_time = _NextScanTime(TimeLocal());" in end_scan
    assert "[scan_overrun]" in end_scan and "duration_ms=" in end_scan
    assert "g_next_scan_time = _NextScanTime(now);" in _function(ea, "void OnTimer()")
    # No site schedules "one interval after now" any more: that cadence drifted
    # later by the length of every scan.
    assert not re.search(r"g_next_scan_time\s*=\s*(?:TimeLocal\(\)|now)\s*\+", ea)
    on_init = _function(ea, "int OnInit()")
    assert "g_next_scan_time = TimeLocal(); // start immediately" in on_init
    assert "[scan_schedule]" in on_init


def test_a_due_scan_waits_only_for_budget_queued_imports_and_only_up_to_its_limit() -> None:
    on_timer = _function(_ea(), "void OnTimer()")
    assert on_timer.index("g_bybit_bridge.ImportsPending()") < on_timer.index("_StartScan();")
    assert "now - g_next_scan_time < InpScanWaitForBybitImportsMaxSec" in on_timer
    pending = _function(_bridge(), "int ImportsPending()")
    assert 'm_cache_reason[cache] == "history_import_deferred"' in pending
    assert _config_int("InpScanWaitForBybitImportsMaxSec") == 120


def test_a_standing_bridge_condition_is_journaled_on_change_not_every_second() -> None:
    on_timer = _function(_ea(), "void OnTimer()")
    assert "bridge_reason != g_last_bridge_reason" in on_timer
    assert "log_now - g_last_bridge_reason_log >= 60" in on_timer


# ---------------------------------------------------------------------------
# EA: the cost of building ~30 coins
# ---------------------------------------------------------------------------


def test_bridge_state_is_shared_by_the_ea_and_the_trade_engine_instances() -> None:
    bridge = _bridge()
    for declaration in (
        r"static\s+string\s+m_manifest\s*;",
        r"static\s+string\s+m_manifest_items\[\]\s*;",
        r"static\s+long\s+m_cache_history_generation\[\]\s*;",
        r"static\s+bool\s+m_cache_ready\[\]\s*;",
        r"static\s+int\s+m_import_budget_left\s*;",
    ):
        assert re.search(declaration, bridge), declaration
    assert re.search(r"^string\s+CBybitBridge::m_manifest\s*=", bridge, re.MULTILINE)
    assert re.search(r"^long\s+CBybitBridge::m_cache_history_generation\[\]\s*;", bridge, re.MULTILINE)
    # A scan's frozen authority stays the scanning instance's own.
    assert re.search(r"^\s*string\s+m_scan_manifest\s*;", bridge, re.MULTILINE)
    assert not re.search(r"static\s+\w+\s+m_scan_", bridge)
    assert re.search(r"CBybitBridge\s+g_bybit_bridge\s*;", _ea())
    assert re.search(r"CBybitBridge\s+m_bybit\s*;", _include("TradeEngine.mqh"))


def test_manifest_rows_and_correlation_pairs_are_indexed_once_per_read() -> None:
    bridge = _bridge()
    # Walking a JSON array by position re-scans it from its start for every
    # row: quadratic per lookup and cubic per pass over 30 coins / 435 pairs.
    assert "JsonArrayGetObject(" not in bridge
    assert "JsonArrayObjectCount(" not in bridge
    # R1: the symbols array is read top-level-only.  A non-strict
    # JsonGetArray would first-match at any depth and could index the
    # correlation block's string array instead of the manifest's row array.
    index_items = _function(bridge, "void _IndexManifestItems()")
    assert 'string rows = "[]";' in index_items
    assert 'if(!JsonGetArrayStrict(m_manifest, "symbols", rows)) rows = "[]";' in index_items
    assert "JsonArrayObjects(rows, m_manifest_items)" in index_items
    pair_index = _function(bridge, "void _EnsurePairIndex()")
    assert 'JsonGetObjectStrict(m_manifest, "correlation", corr_matrix)' in pair_index
    assert 'JsonGetArrayStrict(corr_matrix, "pairs", rows)' in pair_index
    assert "_IndexManifestItems();" in _function(bridge, "bool _ReadManifest(string &reason)")
    assert "_EnsurePairIndex();" in _function(bridge, "bool CorrelationBetween(")
    assert "int JsonArrayObjects(const string array_json, string &out[])" in _include("JsonLite.mqh")


def test_manifest_reuse_is_bounded_by_its_age_and_never_follows_a_failed_read() -> None:
    body = _function(_bridge(), "bool _ReadManifest(string &reason)")
    reuse = body.index("m_perf_manifest_reuses++")
    assert reuse < body.index("m_manifest_loaded = false;") < body.index("m_bus.ReadText(")
    condition = body[:reuse]
    assert "m_manifest_loaded && InpBybitManifestReuseMs > 0" in condition
    assert "_FreshTimestamp(m_generated_at_ms, InpBybitManifestMaxAgeSec)" in condition
    assert body.index("m_manifest_loaded = true;") > body.index("m_generated_at_ms = generated;")
    assert _config_int("InpBybitManifestReuseMs") == 1000


def test_history_imports_are_budgeted_and_a_rejected_generation_is_not_reparsed() -> None:
    bridge = _bridge()
    body = _function(bridge, "bool _ImportHistory(const string item, string &reason, const bool budgeted=true)")
    file_open = body.index("FileOpen(")
    assert body.index("m_cache_failed_generation[cache] == generation") < file_open
    assert body.index("if(budgeted){") < body.index('reason = "history_import_deferred";') < file_open
    # A verdict on the file's content holds for its generation; faults of the
    # moment (a missing file, an allocation, a replace) are retried next tick.
    assert body.count("_RememberFailedGeneration(") == 2
    for reason in ("history_row_invalid", "insufficient_history_for_strategy_timeframes"):
        after = body[body.index(f'reason = "{reason}";') :]
        assert after.index("_RememberFailedGeneration(") < after.index("return false;"), reason
    for transient in ("history_file_missing", "history_allocation_failed", "custom_history_replace_incomplete"):
        line = next(text for text in body.splitlines() if f'"{transient}"' in text)
        assert "_RememberFailedGeneration" not in line, transient
    assert "[bybit_history_import]" in body
    assert "ArrayResize(rates, 0, reserve_rows);" in body
    maintain = _function(bridge, "bool Maintain(string &reason)")
    assert maintain.index("m_import_budget_left = MathMax(1, InpBybitHistoryImportsPerTick);") < maintain.index(
        "_ReadManifest("
    )
    assert "[bybit_bridge_perf]" in _function(bridge, "void _NoteMaintain(const ulong started_ms)")
    assert _config_int("InpBybitHistoryImportsPerTick") == 2


def test_an_approved_placement_is_never_deferred_by_the_import_budget() -> None:
    bridge = _bridge()
    entry_ready = _function(
        bridge, "bool EntryReady(const string mt5_symbol, string &reason, const bool placement=false)"
    )
    assert "_ImportHistory(item, sync_reason, !placement)" in entry_ready
    assert "EntryReady(mt5_symbol, reason, true)" in _function(bridge, "bool QueueOpen(")
    assert "m_bybit.EntryReady(p.symbol, ready_reason, true)" in _include("TradeEngine.mqh")
    # The scan's own readiness checks stay inside the budget.
    assert "g_bybit_bridge.EntryReady(sym, ready_reason)" in _ea()
    assert "if(!EntryReady(symbol, ready_reason)) continue;" in _function(bridge, "bool LoadScanSnapshot(")


def test_custom_symbol_specification_is_rewritten_only_when_it_changed() -> None:
    body = _function(_bridge(), "bool _EnsureCustomSymbol(const string item, string &reason)")
    guard = body.index("if(!spec_current){")
    assert guard < body.index("CustomSymbolSet")
    assert "existed && m_cache_meta_signature[cache] == signature" in body[:guard]
    for readback in (
        "SYMBOL_TRADE_TICK_SIZE) == tick",
        "SYMBOL_VOLUME_STEP) == step",
        "SYMBOL_VOLUME_MIN) == min_qty",
        "SYMBOL_VOLUME_MAX) == max_qty",
    ):
        assert readback in body[:guard], readback
