"""Weak-trade penalty and closed-trade recording, proven on live Bybit Demo.

What this run asks Bybit Demo itself, and records verbatim:

    kline host        which REST host the closed-bar confirmation reads, the raw
                      rows, and ``_closed_bar_close`` on them against the live bid
    trade A           a real attached-protection entry whose management block
                      puts the structural swing low above the market, so the
                      thesis is invalid on arrival and confirmed by a real closed
                      M1 kline (PARTIAL_EXIT):
                        switch to native stop + strategy target, cancel the
                        attached row, sell the cut, re-arm a native stop for the
                        remainder, settle the action -- then teardown and the
                        closed-trade record (ledger row + bus file)
    trade B           the same trigger under FULL_EXIT: a real penalty full close
                      and its closed-trade record

The trigger levels are synthetic probe inputs chosen to make the penalty fire
now; every order, fill, cancel, stop and kline is Bybit Demo's own.

Safety, enforced structurally:

* every REST client is a ``DemoGuardedRest``: the base URL is re-asserted to be
  ``api-demo`` / ``api-testnet`` immediately before every place / amend / cancel;
* the bus root and the state database are asserted to live inside this run's
  directory -- nothing is written under MetaQuotes;
* each trade is about 18 USDT sized by the production formula;
* strategy-prefixed identities left by earlier probes are acknowledged only in
  this probe's own state database, only when none of them is a live open order;
* a safety net cancels any row this run owns and sells back only the base this
  run added to the wallet, and only if it clears the exchange minimum.

No credential value is read, printed or stored.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path
from typing import Any

_PROBE_DIR = Path(__file__).resolve().parent
_RUN_DIR = _PROBE_DIR.parent
_REPO_ROOT = Path(__file__).resolve().parents[4]
if str(_REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "python"))

from bybit_spot import penalty  # noqa: E402
from bybit_spot.config import BybitConfig, BybitEnvironment, ExecutionVenue, startup_banner  # noqa: E402
from bybit_spot.models import dec  # noqa: E402
from bybit_spot.rest import BybitAPIError, BybitDeadlineExceeded, BybitRestClient  # noqa: E402
from bybit_spot.service import BybitSpotService  # noqa: E402

RUN_ID = "20260912T-mission-b"
EVIDENCE_DIR = _RUN_DIR / "evidence"
EVIDENCE_FILE = EVIDENCE_DIR / "PENALTY_demo_e2e_evidence.json"
TRANSCRIPT_FILE = EVIDENCE_DIR / "PENALTY_demo_e2e_transcript.txt"
SERVICE_LOG_FILE = EVIDENCE_DIR / "PENALTY_demo_e2e_service_log.txt"
PROBE_COMMON = _RUN_DIR / "probe_bus"

ALLOWED_REST_URLS = ("https://api-demo.bybit.com", "https://api-testnet.bybit.com")
PREFERRED_SYMBOL = "BTCUSDT"
ATTACHED = "BidirectionalTpslOrder"
TARGET_NOTIONAL = Decimal("18")
MAX_ENTRY_FRACTION = Decimal("0.002")
STOP_FRACTION = Decimal("0.02")
TARGET_FRACTION = Decimal("0.05")
# The synthetic structural level: far enough above the bid that the breach is
# "severe" (more than a quarter of the 2 % risk) and a closed M1 bar confirms it.
SWING_ABOVE_BID_FRACTION = Decimal("0.012")
PARTIAL_CUT_FRACTION = "0.40"

UNIVERSE_ATTEMPTS = 3
CONNECT_DEADLINE_SEC = 60.0
QUOTE_DEADLINE_SEC = 120.0
FILL_DEADLINE_SEC = 60.0
PENALTY_DEADLINE_SEC = 150.0
REPROTECT_DEADLINE_SEC = 90.0
EXIT_DEADLINE_SEC = 120.0
OUTCOME_DEADLINE_SEC = 100.0
POLL_SEC = 0.5

ROW_KEYS = (
    "orderId", "orderLinkId", "side", "orderType", "orderStatus", "orderFilter",
    "stopOrderType", "qty", "leavesQty", "cumExecQty", "cumExecValue", "cumExecFee",
    "price", "avgPrice", "triggerPrice", "takeProfit", "stopLoss", "timeInForce", "createdTime",
)
LOG_TAGS = (
    "penalty", "trade_outcome", "strategy_exit", "protection", "reconcil", "orphan",
    "degraded", "attached", "take_profit", "realized_trade_cost",
)


class MainnetMutationRefused(AssertionError):
    """Raised instead of mutating anything outside demo/testnet."""


class DemoGuardedRest(BybitRestClient):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.mutations: list[dict[str, Any]] = []

    def _guard(self, operation: str, payload: Mapping[str, Any]) -> None:
        if self.base_url not in ALLOWED_REST_URLS:
            raise MainnetMutationRefused(f"mutation_refused_non_demo_rest_url:{operation}:{self.base_url}")
        self.mutations.append(
            {"at": _now(), "operation": operation, "base_url": self.base_url, "payload": dict(payload)}
        )

    def place_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._guard("place", payload)
        return super().place_spot_order(payload)

    def amend_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._guard("amend", payload)
        return super().amend_spot_order(payload)

    def cancel_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._guard("cancel", payload)
        return super().cancel_spot_order(payload)


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname} {record.getMessage()}")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Recorder:
    def __init__(self) -> None:
        self.transcript: list[str] = []
        self.evidence: dict[str, Any] = {
            "probe": "penalty_demo_e2e",
            "run_id": RUN_ID,
            "purpose": "prove weak-trade penalty cuts, a penalty full close and closed-trade recording on Bybit Demo",
            "trigger_inputs_are_synthetic": True,
            "started_at": _now(),
            "stages": {},
        }

    def log(self, message: str) -> None:
        line = f"[{_now()}] {message}"
        self.transcript.append(line)
        print(line, flush=True)

    def stage(self, name: str, payload: Mapping[str, Any]) -> None:
        self.evidence["stages"][name] = payload
        self.log(f"{name} = {json.dumps(payload, default=str)[:3000]}")

    def save(self) -> None:
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        self.evidence["finished_at"] = _now()
        EVIDENCE_FILE.write_text(json.dumps(self.evidence, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        TRANSCRIPT_FILE.write_text("\n".join(self.transcript) + "\n", encoding="utf-8")


def _floor_tick(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_DOWN) * tick


def _ceil_tick(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_UP) * tick


def _inside_run_dir(path: Path) -> bool:
    resolved = Path(path).resolve()
    return _RUN_DIR.resolve() in resolved.parents and "metaquotes" not in str(resolved).lower()


def _load_demo_config(recorder: Recorder) -> BybitConfig:
    BybitConfig.from_env()  # side effect: load_dotenv(override=True); never opened or printed here
    env = dict(os.environ)
    state_db = PROBE_COMMON / "PO3_AI_BUS" / "bybit" / "state" / "penalty_probe.sqlite3"
    overrides = {
        "COMMON_FILES_DIR": str(PROBE_COMMON),
        "BYBIT_STATE_DB": str(state_db),
        "BYBIT_TOP_GAINERS": "0",
        "BYBIT_TOP_LOSERS": "0",
        "BYBIT_TOP_VOLUME": "2",
        "BYBIT_REST_TIMEOUT_SEC": "30",
        "BYBIT_ORDER_SPLIT_ENABLED": "false",
        "BYBIT_PENALTY_ENABLED": "true",
    }
    env.update(overrides)
    config = BybitConfig.from_env(env, load_file=False)
    if config.venue is not ExecutionVenue.BYBIT:
        raise AssertionError(f"execution_venue_must_be_bybit:{config.venue.value}")
    if config.environment not in (BybitEnvironment.DEMO, BybitEnvironment.TESTNET):
        raise AssertionError(f"environment_must_be_demo_or_testnet:{config.environment.value}")
    if config.rest_url not in ALLOWED_REST_URLS:
        raise AssertionError(f"rest_url_must_be_demo_or_testnet:{config.rest_url}")
    for label, path in (("bus_root", config.bus_root), ("state_db", config.state_db)):
        if not _inside_run_dir(path):
            raise AssertionError(f"probe_{label}_outside_run_dir:{path}")
    if not config.penalty_enabled or config.order_split_enabled:
        raise AssertionError("probe_overrides_not_applied")
    recorder.stage(
        "01_environment",
        {
            "venue": config.venue.value,
            "environment": config.environment.value,
            "rest_url": config.rest_url,
            "private_ws_url": config.private_ws_url,
            "public_ws_url": config.public_ws_url,
            "market_protection_mode": config.market_protection_mode,
            "penalty_enabled": config.penalty_enabled,
            "order_split_enabled": config.order_split_enabled,
            "bus_root": str(config.bus_root),
            "state_db": str(config.state_db),
            "bus_and_state_inside_run_dir": True,
            "overrides_for_this_probe": overrides,
            "startup_banner": startup_banner(config),
        },
    )
    return config


def _guarded(config: BybitConfig) -> DemoGuardedRest:
    return DemoGuardedRest(
        base_url=config.rest_url,
        api_key=config.api_key,
        api_secret=config.api_secret,
        timeout_sec=config.rest_timeout_sec,
        retries=config.rest_retries,
        recv_window_ms=config.recv_window_ms,
    )


def _wait(predicate, deadline_sec: float, label: str, recorder: Recorder) -> bool:
    end = time.monotonic() + deadline_sec
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(POLL_SEC)
    recorder.log(f"wait_timeout label={label} deadline_sec={deadline_sec}")
    return False


def _tick(service: BybitSpotService) -> None:
    """The duties ``BybitSpotService.run`` performs once per loop iteration."""

    if (
        service.public_resync_requested
        and service.market.public_connected
        and time.monotonic() >= service.next_public_resync_monotonic
    ):
        service._resync_public_market()
    if service.reconcile_requested and service.adapter.private_connected:
        service.reconcile()
    if service.adapter.private_connected:
        maintenance = service.adapter.maintain()
        if maintenance.get("reconcile_requested"):
            service.reconcile_requested = True


def _row(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {key: raw.get(key) for key in ROW_KEYS if key in raw}


def _open_rows(rest: BybitRestClient, symbol: str | None) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for order_filter in (None, "tpslOrder", ATTACHED):
        try:
            rows = rest.open_orders(symbol=symbol, order_filter=order_filter)
        except BybitAPIError:
            continue
        for raw in rows:
            key = str(raw.get("orderId") or raw.get("orderLinkId") or "")
            if key and key not in seen:
                seen[key] = dict(raw)
    return list(seen.values())


def _trade_links(service: BybitSpotService, execution_id: str) -> set[str]:
    return {str(row["order_link_id"]) for row in service.store.order_rows(execution_id) if row["order_link_id"]}


def _trade_order_ids(service: BybitSpotService, execution_id: str) -> set[str]:
    return {str(row["order_id"]) for row in service.store.order_rows(execution_id) if row["order_id"]}


def _owned(raw: Mapping[str, Any], links: set[str], order_ids: set[str], pairs: list[tuple[Decimal, Decimal]]) -> bool:
    if str(raw.get("orderLinkId", "")) in links or str(raw.get("orderId", "")) in order_ids:
        return True
    if str(raw.get("stopOrderType", "")) != ATTACHED:
        return False
    return any(dec(raw.get("takeProfit")) == tp and dec(raw.get("stopLoss")) == sl for tp, sl in pairs)


def _trade_snapshot(service: BybitSpotService, execution_id: str) -> dict[str, Any]:
    trade = service.store.trade(execution_id)
    if trade is None:
        return {}
    snapshot = {key: trade[key] for key in trade.keys()}
    snapshot.pop("request_json", None)
    snapshot.pop("penalty_json", None)
    return snapshot


def _track(service: BybitSpotService, execution_id: str) -> dict[str, Any]:
    trade = service.store.trade(execution_id) or {}
    return penalty.load_track(str(trade.get("penalty_json") or "{}"))


def _wallet_coin(rest: BybitRestClient, coin: str) -> Decimal:
    for row in rest.wallet_balance().get("coin", []):
        if str(row.get("coin", "")).upper() == coin.upper():
            return dec(row.get("walletBalance"))
    return Decimal("0")


def _order_rows_view(service: BybitSpotService, execution_id: str) -> list[dict[str, Any]]:
    keys = ("role", "order_link_id", "order_id", "status", "qty", "cum_exec_qty")
    return [{key: row[key] for key in keys if key in row.keys()} for row in service.store.order_rows(execution_id)]


def _acknowledge_inert_orphans(
    service: BybitSpotService, rest: DemoGuardedRest, reconciliation: Mapping[str, Any], recorder: Recorder
) -> dict[str, Any]:
    """Earlier probes' identities, disowned in this probe's own database only."""

    orphaned = [str(item) for item in reconciliation.get("orphaned", [])]
    if not _inside_run_dir(service.config.state_db):
        raise AssertionError("acknowledgement_target_outside_run_dir")
    open_all = _open_rows(rest, None)
    open_links = {str(raw.get("orderLinkId", "")) for raw in open_all}
    open_ids = {str(raw.get("orderId", "")) for raw in open_all}
    live = [
        identity for identity in orphaned
        if not identity.startswith("execution:") and (identity in open_links or identity in open_ids)
    ]
    record = {
        "orphaned_reported": orphaned,
        "open_rows_account_wide": len(open_all),
        "orphans_that_are_live_open_orders": live,
        "acknowledged_in": str(service.config.state_db),
    }
    if live:
        recorder.stage("04b_orphan_examination", record)
        raise AssertionError("orphan_identity_is_live_open_order:" + ",".join(live))
    for identity in orphaned:
        service.store.acknowledge_orphan(
            identity,
            kind="execution" if identity.startswith("execution:") else "order",
            operator="claude_penalty_demo_probe",
            reason=(
                "earlier mission probe identity on the Bybit Demo account; examined at probe start: not present "
                "in any account-wide open-order listing (default, tpslOrder, BidirectionalTpslOrder); recorded "
                "only in this probe's run-directory state database"
            ),
            evidence={"observed_at_utc": _now(), "open_order": False, "source": "penalty_demo_probe"},
        )
    record["acknowledged"] = orphaned
    recorder.stage("04b_orphan_examination", record)
    return record


def _request(
    service: BybitSpotService,
    instrument: Any,
    *,
    entry: Decimal,
    max_entry: Decimal,
    stop: Decimal,
    target: Decimal,
    risk_money: Decimal,
    tag: str,
    management: Mapping[str, Any],
) -> dict[str, Any]:
    stamp = int(time.time() * 1000)
    return {
        "schema_version": service.adapter.SCHEMA_VERSION,
        "venue": "BYBIT",
        "category": "spot",
        "request_id": f"pen-{tag}-{stamp}",
        "system_request_id": f"pen-system-{tag}-{stamp}",
        "candidate_hash": f"pen-candidate-{instrument.symbol}-{tag}",
        "execution_fingerprint": f"pen-fingerprint-{instrument.symbol}-{tag}-{stamp}",
        "trade_key": f"BYBIT_{instrument.symbol}|full_po3|probe_{tag}",
        "action": "OPEN",
        "side": "BUY",
        "order_type": "MARKET",
        "bybit_symbol": instrument.symbol,
        "mt5_symbol": instrument.mt5_symbol,
        "entry": str(entry),
        "max_entry_price": str(max_entry),
        "stop_loss": str(stop),
        "take_profit": str(target),
        "expires_at_ms": stamp + 120_000,
        "risk": {
            "money": str(risk_money),
            "percent": "0",
            "max_percent": "2.5",
            "multipliers": {"strategy": "1", "ai": "1"},
        },
        "management": dict(management),
    }


def _management(*, thesis_policy: str, swing_low: Decimal) -> dict[str, Any]:
    """A complete ``bybit_spot_management_v1`` block, as ``_BybitManagementJson`` writes it."""

    return {
        "schema_version": penalty.MANAGEMENT_SCHEMA_VERSION,
        "family_group": "full_po3",
        "mae_trigger_r": -1.05,
        "giveback_trigger_r": 1.8,
        "giveback_floor_r": 0.6,
        "stuck_minutes": 120,
        "stuck_min_mfe_r": 0.35,
        "dr_invalid_cut_pct": float(PARTIAL_CUT_FRACTION),
        "fvg_invalid_cut_pct": 0.15,
        "close_strikes": 6,
        "cut_strikes": 3,
        "min_minutes_before_cuts": 0,
        "cooldown_minutes": 20,
        "retry_cooldown_sec": 30,
        "max_retries": 20,
        "invalid_eps_bps": 15,
        "thesis_policy": thesis_policy,
        "confirmation_mode": "CLOSED_M1_BAR",
        "entry_tf_minutes": 15,
        "persistence_seconds": 15,
        "spread_buffer_mult": 1.0,
        "dr_low": 0.0,
        "manip_low": 0.0,
        "swing_low": str(swing_low),
        "fvg_lower": 0.0,
        "fvg_structure_invalidated": False,
    }


def _outcome_view(service: BybitSpotService, execution_id: str) -> dict[str, Any]:
    trade = service.store.trade(execution_id) or {}
    stored = str(trade.get("outcome_json") or "")
    record = json.loads(stored) if stored not in ("", "{}") else {}
    path = service.adapter._outcome_path(trade) if trade else None
    on_disk = json.loads(path.read_text(encoding="utf-8")) if path is not None and path.exists() else None
    return {
        "ledger_record": record,
        "bus_file": str(path) if path is not None else "",
        "bus_file_exists": on_disk is not None,
        "bus_file_equals_ledger": on_disk == record if on_disk is not None else False,
        "penalty_state_column": trade.get("penalty_state"),
    }


def _enter(
    service: BybitSpotService,
    rest: DemoGuardedRest,
    instrument: Any,
    *,
    tag: str,
    thesis_policy: str,
    recorder: Recorder,
    stage_prefix: str,
    pairs: list[tuple[Decimal, Decimal]],
) -> str:
    symbol, tick = instrument.symbol, instrument.tick_size
    bid, ask = service.market.live_quote(symbol)  # type: ignore[misc]
    demo_ask = dec(rest.ticker(symbol).get("ask1Price"))
    entry = _ceil_tick(ask, tick)
    max_entry = _ceil_tick(max(ask, demo_ask) * (Decimal("1") + MAX_ENTRY_FRACTION), tick)
    stop = _floor_tick(entry * (Decimal("1") - STOP_FRACTION), tick)
    target = _ceil_tick(entry * (Decimal("1") + TARGET_FRACTION), tick)
    swing_low = _ceil_tick(bid * (Decimal("1") + SWING_ABOVE_BID_FRACTION), tick)
    risk_money = (TARGET_NOTIONAL * (entry - stop) / entry).quantize(Decimal("0.00000001"))
    request = _request(
        service, instrument, entry=entry, max_entry=max_entry, stop=stop, target=target,
        risk_money=risk_money, tag=tag, management=_management(thesis_policy=thesis_policy, swing_low=swing_low),
    )
    pairs.append((target, stop))
    before = len(rest.mutations)
    response = service.adapter.submit_approved_plan(request)
    execution_id = str(response["execution_id"])
    recorder.stage(
        f"{stage_prefix}_submitted",
        {
            "request": request,
            "ws_bid": str(bid), "ws_ask": str(ask), "demo_rest_ask": str(demo_ask),
            "synthetic_trigger": {"swing_low": str(swing_low), "above_bid_fraction": str(SWING_ABOVE_BID_FRACTION)},
            "response": response,
            "sent": rest.mutations[before:],
        },
    )
    return execution_id


def _wait_filled(service: BybitSpotService, execution_id: str, recorder: Recorder, label: str) -> bool:
    def filled() -> bool:
        _tick(service)
        trade = service.store.trade(execution_id)
        rows = [row for row in service.store.order_rows(execution_id) if row["role"] == "entry"]
        return (
            trade is not None
            and dec(trade["managed_open_qty"]) > 0
            and bool(rows)
            and all(str(row["status"]) not in ("New", "PartiallyFilled", "REST_ACK", "Created") for row in rows)
        )

    return _wait(filled, FILL_DEADLINE_SEC, label, recorder)


def _teardown(
    service: BybitSpotService, execution_id: str, pairs: list[tuple[Decimal, Decimal]], recorder: Recorder
) -> dict[str, Any]:
    record: dict[str, Any] = {}
    trade = service.store.trade(execution_id)
    if trade is None:
        return {"skipped": "trade_identity_unknown"}
    symbol = str(trade["symbol"])
    instrument = service.adapter.instruments.get(symbol)
    tolerance = instrument.qty_step if instrument is not None else Decimal("0")
    record["managed_open_qty_before_exit"] = str(trade["managed_open_qty"])
    if dec(trade["managed_open_qty"]) > tolerance and not str(trade["exit_state"] or ""):
        try:
            observed_bid = dec(service.rest.ticker(symbol).get("bid1Price"))
        except (BybitAPIError, BybitDeadlineExceeded, OSError, ValueError):
            observed_bid = Decimal("0")
        record["exit_started"] = service.adapter._begin_strategy_exit(trade, "probe_teardown", observed_bid)
        recorder.log(f"teardown execution_id={execution_id} exit_started={record['exit_started']}")

    def flat() -> bool:
        _tick(service)
        row = service.store.trade(execution_id)
        if row is None:
            return False
        links, ids = _trade_links(service, execution_id), _trade_order_ids(service, execution_id)
        return (
            dec(row["managed_open_qty"]) <= tolerance
            and not str(row["exit_state"] or "")
            and not [raw for raw in _open_rows(service.rest, symbol) if _owned(raw, links, ids, pairs)]
        )

    record["inventory_closed"] = _wait(flat, EXIT_DEADLINE_SEC, "teardown_flat", recorder)
    record["final_trade"] = _trade_snapshot(service, execution_id)
    return record


def _await_outcome(service: BybitSpotService, execution_id: str, recorder: Recorder, label: str) -> dict[str, Any]:
    def recorded() -> bool:
        _tick(service)
        row = service.store.trade(execution_id)
        return row is not None and str(row["outcome_json"] or "") not in ("", "{}")

    ok = _wait(recorded, OUTCOME_DEADLINE_SEC, label, recorder)
    view = _outcome_view(service, execution_id)
    view["recorded"] = ok
    return view


def _safety_net(
    config: BybitConfig,
    symbol: str,
    links: set[str],
    order_ids: set[str],
    pairs: list[tuple[Decimal, Decimal]],
    start_base: Decimal | None,
    base_coin: str,
) -> dict[str, Any]:
    rest = _guarded(config)
    record: dict[str, Any] = {"cancelled": [], "sold_back": None}
    for raw in _open_rows(rest, symbol):
        if not _owned(raw, links, order_ids, pairs):
            continue
        stop_type = str(raw.get("stopOrderType", ""))
        order_filter = ATTACHED if stop_type == ATTACHED else (
            "tpslOrder" if stop_type == "tpslOrder" or raw.get("orderFilter") == "tpslOrder" else "Order"
        )
        try:
            rest.cancel_spot_order({"category": "spot", "symbol": symbol, "orderId": raw["orderId"], "orderFilter": order_filter})
            record["cancelled"].append(raw["orderId"])
        except BybitAPIError as exc:
            record["cancelled"].append({"order_id": raw["orderId"], "failed": exc.code})
    if start_base is not None:
        end_base = _wallet_coin(rest, base_coin)
        delta = end_base - start_base
        meta = rest.instrument(symbol)
        lot = meta.get("lotSizeFilter", {})
        step = dec(lot.get("basePrecision")) or Decimal("0.000001")
        qty = (delta / step).to_integral_value(rounding=ROUND_DOWN) * step if delta > 0 else Decimal("0")
        bid = dec(rest.ticker(symbol).get("bid1Price"))
        record["wallet_base_before"] = str(start_base)
        record["wallet_base_after"] = str(end_base)
        record["wallet_base_delta"] = str(delta)
        sellable = qty >= dec(lot.get("minOrderQty")) and qty * bid >= dec(lot.get("minOrderAmt"))
        if sellable:
            link = f"p3penS{uuid.uuid4().hex[:10]}"
            try:
                rest.place_spot_order({"category": "spot", "symbol": symbol, "side": "Sell", "orderType": "Market",
                                       "qty": str(qty), "orderLinkId": link, "isLeverage": 0})
                record["sold_back"] = {"qty": str(qty), "link": link}
            except BybitAPIError as exc:
                record["sold_back"] = {"qty": str(qty), "failed": exc.code}
        else:
            record["sold_back"] = f"residual_below_exchange_minimum:qty={qty}"
    record["owned_rows_open_after_net"] = [
        _row(raw) for raw in _open_rows(rest, symbol) if _owned(raw, links, order_ids, pairs)
    ]
    record["mutations"] = rest.mutations
    return record


def _run(recorder: Recorder, collector: _Collector) -> None:
    config = _load_demo_config(recorder)
    rest = _guarded(config)
    service = BybitSpotService(config, rest=rest)
    ledgers: list[DemoGuardedRest] = [rest]
    alive = True
    execution_ids: list[str] = []
    symbol, base_coin = PREFERRED_SYMBOL, "BTC"
    pairs: list[tuple[Decimal, Decimal]] = []
    start_base: Decimal | None = None
    verdicts: dict[str, bool] = {}
    try:
        universe = service.refresh_universe()
        refreshes = 1
        while refreshes < UNIVERSE_ATTEMPTS and not any(row.active_universe and row.history_ready for row in universe):
            universe = service.refresh_universe()
            refreshes += 1
        with_history = [row for row in universe if row.active_universe and row.history_ready]
        if not with_history:
            raise AssertionError("no_universe_row_has_history")
        chosen = next((row for row in with_history if row.instrument.symbol == PREFERRED_SYMBOL), with_history[0])
        instrument = chosen.instrument
        symbol, base_coin = instrument.symbol, instrument.base_coin
        recorder.stage(
            "02_universe",
            {"symbol": symbol, "tick_size": str(instrument.tick_size), "qty_step": str(instrument.qty_step),
             "min_qty": str(instrument.min_qty), "min_notional": str(instrument.min_notional), "refreshes": refreshes},
        )

        service.start_websockets()
        if not _wait(lambda: service.adapter.private_connected, CONNECT_DEADLINE_SEC, "private_ws", recorder):
            raise AssertionError("private_websocket_never_connected")
        reconciliation = service.reconcile()
        first = dict(reconciliation)
        acknowledgement: dict[str, Any] = {}
        if not service.adapter.reconciliation_complete and set(str(first.get("reason", "")).split(",")) <= {"orphan_orders"}:
            acknowledgement = _acknowledge_inert_orphans(service, rest, first, recorder)
            reconciliation = service.reconcile()
        recorder.stage(
            "04_private_stream_and_reconciliation",
            {"first_pass": first, "after_acknowledgement": reconciliation if acknowledgement else None,
             "reconciliation_complete": service.adapter.reconciliation_complete},
        )
        if not service.adapter.reconciliation_complete:
            raise AssertionError(f"reconciliation_incomplete:{service.adapter.reconciliation_reason}")

        def entry_allowed() -> bool:
            _tick(service)
            service.publish_manifest()
            return chosen.allow_new_entries and service.market.live_quote(symbol) is not None

        if not _wait(entry_allowed, QUOTE_DEADLINE_SEC, "allow_new_entries", recorder):
            raise AssertionError("symbol_never_ready_for_new_entries:" + str(service.market.readiness(symbol)))

        # ------------------------------------------------ closed-bar read (public)
        bid, ask = service.market.live_quote(symbol)  # type: ignore[misc]
        raw_klines = service.rest.klines(symbol, interval="1", limit=3, timeout_sec=10)
        closed_close = service.adapter._closed_bar_close(symbol, 1)
        now_ms = int(time.time() * 1000)
        recorder.stage(
            "05_closed_bar_kline_read",
            {
                "kline_rest_host": service.rest.base_url,
                "raw_rows_newest_first": raw_klines,
                "local_now_ms": now_ms,
                "closed_bar_close_used_by_penalty": str(closed_close) if closed_close is not None else None,
                "ws_bid": str(bid), "ws_ask": str(ask),
                "close_vs_bid_fraction": str(((closed_close - bid) / bid).quantize(Decimal("0.000001"))) if closed_close else None,
            },
        )
        verdicts["closed_bar_read_from_rest"] = closed_close is not None and closed_close > 0
        if closed_close is None:
            raise AssertionError("closed_bar_unreadable_on_configured_host")

        start_base = _wallet_coin(rest, base_coin)

        # ============================================= trade A: real partial cut
        eid_a = _enter(service, rest, instrument, tag="A", thesis_policy="PARTIAL_EXIT",
                       recorder=recorder, stage_prefix="06_trade_A", pairs=pairs)
        execution_ids.append(eid_a)
        mutations_before_cut = len(rest.mutations)
        filled_a = _wait_filled(service, eid_a, recorder, "trade_A_filled")
        entry_view = {"filled": filled_a, "trade": _trade_snapshot(service, eid_a), "orders": _order_rows_view(service, eid_a)}
        recorder.stage("07_trade_A_entry", entry_view)
        if not filled_a:
            raise AssertionError("trade_A_entry_never_filled")

        def cut_settled() -> bool:
            _tick(service)
            track = _track(service, eid_a)
            lifecycle = str((track.get("action") or {}).get("lifecycle", ""))
            trade = service.store.trade(eid_a) or {}
            return (
                (int(track.get("strikes") or 0) >= 1 and not str(trade.get("exit_state") or ""))
                or lifecycle in (penalty.LIFECYCLE_FAILED_TERMINAL, penalty.LIFECYCLE_SUPERSEDED)
            )

        settled = _wait(cut_settled, PENALTY_DEADLINE_SEC, "trade_A_penalty_cut", recorder)
        track_a = _track(service, eid_a)
        trade_a = service.store.trade(eid_a) or {}

        def reprotected() -> bool:
            _tick(service)
            row = service.store.trade(eid_a) or {}
            return str(row.get("protection_state")) == "VERIFIED_NATIVE_SL_ONLY" and not str(row.get("exit_state") or "")

        reprotect_ok = _wait(reprotected, REPROTECT_DEADLINE_SEC, "trade_A_reprotected", recorder)
        links_a, ids_a = _trade_links(service, eid_a), _trade_order_ids(service, eid_a)
        open_after_cut = [_row(raw) for raw in _open_rows(service.rest, symbol) if _owned(raw, links_a, ids_a, pairs)]
        after_trade = service.store.trade(eid_a) or {}
        cut_mutations = rest.mutations[mutations_before_cut:]
        managed_after = dec(after_trade.get("managed_open_qty"))
        stop_rows = [row for row in open_after_cut if str(row.get("stopOrderType", "")) != ATTACHED and row.get("side") == "Sell"]
        stop_qty = sum((dec(row.get("qty")) for row in stop_rows), Decimal("0"))
        action_a = track_a.get("action") or {}
        recorder.stage(
            "08_trade_A_penalty_cut",
            {
                "settled": settled,
                "penalty_state": track_a.get("current_state"),
                "strikes": track_a.get("strikes"),
                "action": action_a,
                "events": list(track_a.get("events") or []),
                "protection_mode_after": after_trade.get("protection_mode"),
                "take_profit_mode_after": after_trade.get("take_profit_mode"),
                "protection_state_after": after_trade.get("protection_state"),
                "reprotected_native_stop_verified": reprotect_ok,
                "managed_open_qty_before_cut": entry_view["trade"].get("managed_open_qty"),
                "managed_open_qty_after_cut": str(managed_after),
                "open_rows_owned_after_cut": open_after_cut,
                "native_stop_qty_after_cut": str(stop_qty),
                "mutations_from_fill_to_reprotection": cut_mutations,
                "trade_exit_state_at_settle": trade_a.get("exit_state"),
            },
        )
        cancels = [m for m in cut_mutations if m["operation"] == "cancel"]
        sells = [m for m in cut_mutations if m["operation"] == "place" and m["payload"].get("side") == "Sell"
                 and m["payload"].get("orderType") == "Market"]
        verdicts["A_partial_cut_succeeded"] = bool(
            settled
            and int(track_a.get("strikes") or 0) == 1
            and action_a.get("lifecycle") == penalty.LIFECYCLE_SUCCEEDED
            and action_a.get("submitted_action") == penalty.ACTION_PARTIAL_CLOSE
            and track_a.get("current_state") == penalty.STATE_THESIS_INVALID
        )
        verdicts["A_attached_row_cancelled_before_sell"] = bool(
            cancels and sells and cut_mutations.index(cancels[0]) < cut_mutations.index(sells[0])
            and any(c["payload"].get("orderFilter") == ATTACHED for c in cancels)
        )
        verdicts["A_switched_to_native_stop_and_strategy_target"] = (
            after_trade.get("protection_mode") == service.adapter.PROTECTION_MODE_DEGRADED
            and after_trade.get("take_profit_mode") == service.adapter.TAKE_PROFIT_STRATEGY
        )
        verdicts["A_remainder_reprotected_by_native_stop"] = bool(
            reprotect_ok and stop_qty > 0 and managed_after - stop_qty < instrument.qty_step * 2 and managed_after > 0
        )

        teardown_a = _teardown(service, eid_a, pairs, recorder)
        outcome_a = _await_outcome(service, eid_a, recorder, "trade_A_outcome")
        record_a = outcome_a["ledger_record"]
        recorder.stage("09_trade_A_teardown_and_outcome", {"teardown": teardown_a, "outcome": outcome_a})
        verdicts["A_outcome_recorded_ledger_and_file"] = bool(
            outcome_a["recorded"] and outcome_a["bus_file_exists"] and outcome_a["bus_file_equals_ledger"]
            and record_a.get("management", {}).get("strikes") == 1
            and "PENALTY_CUT" in record_a.get("exit", {}).get("strategy_exit_kinds", [])
        )

        # ============================================ trade B: penalty full close
        def ready_again() -> bool:
            _tick(service)
            service.publish_manifest()
            return chosen.allow_new_entries and service.market.live_quote(symbol) is not None

        if not _wait(ready_again, QUOTE_DEADLINE_SEC, "allow_new_entries_B", recorder):
            raise AssertionError("symbol_not_ready_for_trade_B:" + str(service.market.readiness(symbol)))
        eid_b = _enter(service, rest, instrument, tag="B", thesis_policy="FULL_EXIT",
                       recorder=recorder, stage_prefix="10_trade_B", pairs=pairs)
        execution_ids.append(eid_b)
        mutations_before_b = len(rest.mutations)
        filled_b = _wait_filled(service, eid_b, recorder, "trade_B_filled")
        recorder.stage("11_trade_B_entry", {"filled": filled_b, "trade": _trade_snapshot(service, eid_b)})
        if not filled_b:
            raise AssertionError("trade_B_entry_never_filled")
        outcome_b = _await_outcome(service, eid_b, recorder, "trade_B_penalty_full_close_outcome")
        if not outcome_b["recorded"]:
            _wait(lambda: (_tick(service) or True) and str((service.store.trade(eid_b) or {}).get("outcome_json") or "") not in ("", "{}"),
                  OUTCOME_DEADLINE_SEC, "trade_B_outcome_second_window", recorder)
            outcome_b = _outcome_view(service, eid_b)
            outcome_b["recorded"] = bool(outcome_b["ledger_record"])
        track_b = _track(service, eid_b)
        action_b = track_b.get("action") or {}
        record_b = outcome_b["ledger_record"]
        recorder.stage(
            "12_trade_B_penalty_full_close",
            {
                "penalty_state": track_b.get("current_state"),
                "strikes": track_b.get("strikes"),
                "action": action_b,
                "mutations": rest.mutations[mutations_before_b:],
                "final_trade": _trade_snapshot(service, eid_b),
                "outcome": outcome_b,
            },
        )
        verdicts["B_penalty_full_close_succeeded"] = bool(
            action_b.get("lifecycle") == penalty.LIFECYCLE_SUCCEEDED
            and action_b.get("submitted_action") == penalty.ACTION_FULL_CLOSE
            and track_b.get("current_state") == penalty.STATE_EXITED
            and int(track_b.get("strikes") or 0) == 1
        )
        verdicts["B_outcome_recorded_ledger_and_file"] = bool(
            outcome_b["recorded"] and outcome_b["bus_file_exists"] and outcome_b["bus_file_equals_ledger"]
            and record_b.get("exit", {}).get("strategy_exit_kinds") == ["PENALTY_EXIT"]
            and record_b.get("pnl_complete") is True
        )
    finally:
        links: set[str] = set()
        order_ids: set[str] = set()
        if alive:
            for execution_id in execution_ids:
                try:
                    links |= _trade_links(service, execution_id)
                    order_ids |= _trade_order_ids(service, execution_id)
                    trade = service.store.trade(execution_id)
                    if trade is not None and service.store.trade_is_open(execution_id):
                        recorder.stage(f"13_final_teardown_{execution_id}", _teardown(service, execution_id, pairs, recorder))
                        links |= _trade_links(service, execution_id)
                        order_ids |= _trade_order_ids(service, execution_id)
                except Exception as exc:  # the safety net below still runs
                    recorder.stage(f"13_final_teardown_{execution_id}", {"failed": f"{type(exc).__name__}: {exc}"})
            service.close()
        if execution_ids:
            recorder.stage(
                "14_safety_net_after_close",
                _safety_net(config, symbol, links, order_ids, pairs, start_base, base_coin),
            )
        recorder.evidence["verdicts"] = verdicts
        recorder.evidence["mutation_ledger"] = [row for ledger in ledgers for row in ledger.mutations]
        recorder.evidence["mutation_hosts"] = sorted({row["base_url"] for ledger in ledgers for row in ledger.mutations})
        recorder.evidence["service_log_tagged"] = [
            line for line in collector.lines if any(tag in line for tag in LOG_TAGS)
        ][:600]


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    collector = _Collector()
    file_handler = logging.FileHandler(SERVICE_LOG_FILE, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    for name in ("po3.bybit", "bybit_spot"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.addHandler(collector)
        logger.addHandler(file_handler)
    recorder = Recorder()
    try:
        _run(recorder, collector)
        verdicts = recorder.evidence.get("verdicts", {})
        recorder.evidence["verdict"] = "proven_on_demo" if verdicts and all(verdicts.values()) else "incomplete"
        return 0 if recorder.evidence["verdict"] == "proven_on_demo" else 2
    except Exception as exc:
        recorder.evidence["verdict"] = "failed"
        recorder.evidence["fatal_error"] = f"{type(exc).__name__}: {exc}"
        recorder.log(f"FATAL {type(exc).__name__}: {exc}")
        return 1
    finally:
        recorder.save()


if __name__ == "__main__":
    sys.exit(main())
