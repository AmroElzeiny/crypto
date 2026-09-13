"""WP-F -- the Part 2 execution chain, proven once against live Bybit Demo.

What this run asks Bybit Demo itself, and records verbatim:

    pre-stream gate      the manifest blocks entries and a submission is refused
                         before any order exists (stale / not-ready data, §11.4)
    universe + evidence  fee rates and their provenance, volume features,
                         the correlation block (§1-§3)
    LIMIT entry          one approved plan, split by a small per-child notional
                         cap into several orders (R2), each a Spot Limit BUY
                         with Market TP + Market SL attached (R1)
    fills + protection   authoritative fills from the private stream; one
                         exchange-attached TP/SL row per child, read back from
                         Bybit and summed against the held inventory
    manifest             the symbol reported as held managed exposure (§7)
    idempotency          the same plan resubmitted creates nothing
    restart              a new service on the same state database rebinds every
                         order and protection and sends nothing (§11.9)
    teardown             the adapter's own strategy exit, then the realized
                         cost, the cost error and the trade_closed research
                         record (B4, B8)

Safety, enforced structurally:

* every REST client is a ``DemoGuardedRest``: the base URL is re-asserted to be
  ``api-demo`` / ``api-testnet`` immediately before every place / amend /
  cancel, so no code path in this run can mutate mainnet;
* the bus root and the state database are asserted to live inside this run's
  directory before the service is built -- nothing is written under MetaQuotes;
* the exposure is one plan of about 18 USDT sized by the production formula;
* teardown sells only this execution's managed inventory through the adapter;
  a safety net then cancels any row this run owns and sells back only the base
  this run added to the wallet, and only if it clears the exchange minimum.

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

from bybit_spot.config import BybitConfig, BybitEnvironment, ExecutionVenue, startup_banner  # noqa: E402
from bybit_spot.execution import ExecutionRejected  # noqa: E402
from bybit_spot.models import dec  # noqa: E402
from bybit_spot.rest import BybitAPIError, BybitDeadlineExceeded, BybitRestClient  # noqa: E402
from bybit_spot.service import BybitSpotService  # noqa: E402

RUN_ID = "20260912T-mission-b"
EVIDENCE_DIR = _RUN_DIR / "evidence"
EVIDENCE_FILE = EVIDENCE_DIR / "WP_F_demo_e2e_evidence.json"
TRANSCRIPT_FILE = EVIDENCE_DIR / "WP_F_demo_e2e_transcript.txt"
SERVICE_LOG_FILE = EVIDENCE_DIR / "WP_F_demo_e2e_service_log.txt"
PROBE_COMMON = _RUN_DIR / "probe_bus"

ALLOWED_REST_URLS = ("https://api-demo.bybit.com", "https://api-testnet.bybit.com")
PREFERRED_SYMBOL = "BTCUSDT"
ATTACHED = "BidirectionalTpslOrder"
TARGET_NOTIONAL = Decimal("18")
# R2: a per-child notional cap small enough that the plan must split, large
# enough that every child clears Bybit's 5 USDT minimum order amount.
MAX_CHILD_NOTIONAL = Decimal("7")
# The LIMIT is priced a hair above the live ask so it executes on arrival; any
# remainder rests as GTC with its own attached protection.
ENTRY_CROSS_FRACTION = Decimal("0.0005")
STOP_FRACTION = Decimal("0.02")
TARGET_FRACTION = Decimal("0.05")

UNIVERSE_ATTEMPTS = 3
CONNECT_DEADLINE_SEC = 60.0
QUOTE_DEADLINE_SEC = 120.0
FILL_DEADLINE_SEC = 60.0
PROTECTION_DEADLINE_SEC = 90.0
RESTART_SETTLE_SEC = 12.0
EXIT_DEADLINE_SEC = 120.0
MEASURE_DEADLINE_SEC = 45.0
POLL_SEC = 0.5

ROW_KEYS = (
    "orderId", "orderLinkId", "side", "orderType", "orderStatus", "orderFilter",
    "stopOrderType", "qty", "leavesQty", "cumExecQty", "cumExecValue", "cumExecFee",
    "price", "avgPrice", "triggerPrice", "takeProfit", "stopLoss", "tpOrderType",
    "slOrderType", "timeInForce", "isLeverage", "createdTime",
)
LOG_TAGS = (
    "[order_split]", "attached_protection", "realized_trade_cost", "research",
    "reconcil", "strategy_exit", "fee_rate", "correlation_matrix_built",
    "universe_turnover_filter", "history_bootstrap_complete", "kline_cache",
    "protection", "foreign",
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
            "work_package": "WP-F",
            "run_id": RUN_ID,
            "purpose": "prove the Part 2 execution chain end to end on live Bybit Demo",
            "started_at": _now(),
            "stages": {},
        }

    def log(self, message: str) -> None:
        line = f"[{_now()}] {message}"
        self.transcript.append(line)
        print(line, flush=True)

    def stage(self, name: str, payload: Mapping[str, Any]) -> None:
        self.evidence["stages"][name] = payload
        self.log(f"{name} = {json.dumps(payload, default=str)[:4000]}")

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
    """The deployed configuration, narrowed and relocated for one probe.

    ``BybitConfig.from_env()`` loads ``python/.env`` into the process; this
    function never opens, prints or stores it.  The overrides relocate every
    file the service writes into this run's directory, narrow the universe to
    two symbols, and arm the split with a small per-child cap (R2).  Credentials,
    environment, protection mode and every risk input are taken as deployed.
    """

    BybitConfig.from_env()  # side effect: load_dotenv(override=True)
    env = dict(os.environ)
    state_db = PROBE_COMMON / "PO3_AI_BUS" / "bybit" / "state" / "wpf_probe.sqlite3"
    overrides = {
        "COMMON_FILES_DIR": str(PROBE_COMMON),
        "BYBIT_STATE_DB": str(state_db),
        "BYBIT_TOP_GAINERS": "0",
        "BYBIT_TOP_LOSERS": "0",
        "BYBIT_TOP_VOLUME": "2",
        "BYBIT_REST_TIMEOUT_SEC": "30",
        "BYBIT_ORDER_SPLIT_ENABLED": "true",
        "BYBIT_MAX_CHILD_ORDER_NOTIONAL": str(MAX_CHILD_NOTIONAL),
        "BYBIT_MAX_CHILD_ORDERS": "5",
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
    if not config.order_split_enabled or config.max_child_order_notional != MAX_CHILD_NOTIONAL:
        raise AssertionError("order_split_override_not_applied")
    recorder.stage(
        "01_environment",
        {
            "venue": config.venue.value,
            "environment": config.environment.value,
            "rest_url": config.rest_url,
            "private_ws_url": config.private_ws_url,
            "public_ws_url": config.public_ws_url,
            "market_protection_mode": config.market_protection_mode,
            "order_split_enabled": config.order_split_enabled,
            "max_child_order_notional": str(config.max_child_order_notional),
            "max_child_orders": config.max_child_orders,
            "max_total_cost_r": str(config.max_total_cost_r),
            "bus_root": str(config.bus_root),
            "state_db": str(config.state_db),
            "bus_and_state_inside_run_dir": True,
            "history_m1_bars": config.history_m1_bars,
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


def _open_rows(rest: BybitRestClient, symbol: str) -> list[dict[str, Any]]:
    """Every open row on ``symbol``: the default listing plus explicit filters."""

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


def _owned(raw: Mapping[str, Any], links: set[str], pair: tuple[Decimal, Decimal] | None) -> bool:
    if str(raw.get("orderLinkId", "")) in links:
        return True
    if pair is None or str(raw.get("stopOrderType", "")) != ATTACHED:
        return False
    return dec(raw.get("takeProfit")) == pair[0] and dec(raw.get("stopLoss")) == pair[1]


def _trade_links(service: BybitSpotService, execution_id: str) -> set[str]:
    return {str(row["order_link_id"]) for row in service.store.order_rows(execution_id) if row["order_link_id"]}


def _trade_snapshot(service: BybitSpotService, execution_id: str) -> dict[str, Any]:
    trade = service.store.trade(execution_id)
    if trade is None:
        return {}
    snapshot = {key: trade[key] for key in trade.keys()}
    snapshot.pop("request_json", None)
    return snapshot


def _wallet_coin(rest: BybitRestClient, coin: str) -> Decimal:
    for row in rest.wallet_balance().get("coin", []):
        if str(row.get("coin", "")).upper() == coin.upper():
            return dec(row.get("walletBalance"))
    return Decimal("0")


def _manifest_view(service: BybitSpotService, symbol: str) -> dict[str, Any]:
    payload = json.loads(service.publish_manifest().read_text(encoding="utf-8"))
    row = next(
        (item for item in payload.get("symbols", []) if symbol in (item.get("bybit_symbol"), item.get("symbol"))),
        {},
    )
    top = {
        key: payload.get(key)
        for key in (
            "schema_version", "new_entries_blocked", "block_reason", "universe_fresh",
            "public_connected", "private_connected", "account_reconciled", "reconciliation_complete",
            "volume_feature_schema_version", "cost_model_version", "fee_rate_available",
            "fee_rate_fault", "max_total_cost_r", "exit_slippage_multiplier", "min_turnover_24h",
            "excluded_low_turnover_count", "correlation_policy",
        )
    }
    return {"manifest_file": "bybit/active_universe.json", "top_level": top, "symbol_row": row,
            "correlation": payload.get("correlation")}


def _request(
    service: BybitSpotService,
    instrument: Any,
    *,
    order_type: str,
    entry: Decimal,
    stop: Decimal,
    target: Decimal,
    risk_money: Decimal,
    tag: str,
) -> dict[str, Any]:
    stamp = int(time.time() * 1000)
    return {
        "schema_version": service.adapter.SCHEMA_VERSION,
        "venue": "BYBIT",
        "category": "spot",
        "request_id": f"wpf-{tag}-{stamp}",
        "system_request_id": f"wpf-system-{tag}-{stamp}",
        "candidate_hash": f"wpf-candidate-{instrument.symbol}-{tag}",
        "execution_fingerprint": f"wpf-fingerprint-{instrument.symbol}-{tag}-{stamp}",
        "action": "OPEN",
        "side": "BUY",
        "order_type": order_type,
        "bybit_symbol": instrument.symbol,
        "mt5_symbol": instrument.mt5_symbol,
        "entry": str(entry),
        "stop_loss": str(stop),
        "take_profit": str(target),
        "expires_at_ms": stamp + 120_000,
        "risk": {
            "money": str(risk_money),
            "percent": "0",
            "max_percent": "2.5",
            "multipliers": {"strategy": "1", "ai": "1"},
        },
    }


def _protection_readback(
    service: BybitSpotService, execution_id: str, symbol: str, pair: tuple[Decimal, Decimal]
) -> dict[str, Any]:
    trade = service.store.trade(execution_id) or {}
    child_links = json.loads(str(trade.get("entry_child_links_json") or "[]"))
    open_rows = _open_rows(service.rest, symbol)
    attached = [
        _row(raw) for raw in open_rows
        if str(raw.get("stopOrderType", "")) == ATTACHED
        and dec(raw.get("takeProfit")) == pair[0]
        and dec(raw.get("stopLoss")) == pair[1]
    ]
    history = [
        _row(raw) for raw in service.rest.order_history(symbol=symbol)
        if str(raw.get("orderLinkId", "")) in set(child_links)
    ]
    managed = dec(trade.get("managed_open_qty"))
    attached_sum = sum((dec(row.get("qty")) for row in attached), Decimal("0"))
    return {
        "child_links": child_links,
        "entry_children_as_bybit_reports_them": history,
        "attached_protection_rows_read_back": attached,
        "attached_rows_count": len(attached),
        "attached_rows_qty_sum": str(attached_sum),
        "managed_open_qty": str(managed),
        "coverage_shortfall": str(managed - attached_sum),
        "protective_rows_bound_in_state": sorted(
            str(row["order_id"]) for row in service.store.order_rows(execution_id) if row["role"] == "protective"
        ),
        "protection_state": str(trade.get("protection_state", "")),
        "protected_qty": str(trade.get("protected_qty", "")),
        "reconciliation_complete": service.adapter.reconciliation_complete,
        "reconciliation_reason": service.adapter.reconciliation_reason,
    }


def _teardown(
    service: BybitSpotService, execution_id: str, pair: tuple[Decimal, Decimal] | None, recorder: Recorder
) -> dict[str, Any]:
    record: dict[str, Any] = {}
    trade = service.store.trade(execution_id)
    if trade is None:
        return {"skipped": "trade_identity_unknown"}
    symbol = str(trade["symbol"])
    instrument = service.adapter.instruments.get(symbol)
    tolerance = instrument.qty_step if instrument is not None else Decimal("0")
    links = _trade_links(service, execution_id)
    record["open_rows_before_exit"] = [_row(raw) for raw in _open_rows(service.rest, symbol) if _owned(raw, links, pair)]
    record["managed_open_qty_before_exit"] = str(trade["managed_open_qty"])
    try:
        observed_bid = dec(service.rest.ticker(symbol).get("bid1Price"))
    except (BybitAPIError, BybitDeadlineExceeded, OSError, ValueError):
        observed_bid = Decimal("0")
    record["exit_started"] = service.adapter._begin_strategy_exit(trade, "wpf_teardown", observed_bid)
    recorder.log(f"teardown exit_started={record['exit_started']} observed_bid={observed_bid}")

    def flat() -> bool:
        _tick(service)
        row = service.store.trade(execution_id)
        if row is None:
            return False
        current_links = _trade_links(service, execution_id)
        return (
            dec(row["managed_open_qty"]) <= tolerance
            and not str(row["exit_state"] or "")
            and not [raw for raw in _open_rows(service.rest, symbol) if _owned(raw, current_links, pair)]
        )

    record["inventory_closed"] = _wait(flat, EXIT_DEADLINE_SEC, "exit_flat", recorder)

    def measured() -> bool:
        _tick(service)
        row = service.store.trade(execution_id)
        return row is not None and str(row["realized_cost_json"] or "") not in ("", "{}")

    record["realized_cost_measured"] = _wait(measured, MEASURE_DEADLINE_SEC, "realized_cost", recorder)
    final = _trade_snapshot(service, execution_id)
    record["final_trade"] = final
    for key in ("expected_cost_json", "realized_cost_json", "cost_error_json", "entry_split_json"):
        try:
            record[key.replace("_json", "")] = json.loads(str(final.get(key) or "{}"))
        except json.JSONDecodeError:
            record[key.replace("_json", "")] = final.get(key)
    record["research_records"] = [
        {
            "stage": row.get("stage"),
            "schema_version": row.get("schema_version"),
            "payload": row.get("payload"),
            "field_authority": row.get("field_authority"),
        }
        for row in service.store.research_records(execution_id=execution_id)
    ]
    record["final_open_rows_owned"] = [
        _row(raw) for raw in _open_rows(service.rest, symbol) if _owned(raw, _trade_links(service, execution_id), pair)
    ]
    record["open_protection_obligations"] = [
        str(row["execution_id"]) for row in service.store.open_protection_obligations()
    ]
    record["clean"] = bool(record["inventory_closed"] and not record["final_open_rows_owned"])
    recorder.log(f"teardown_clean={record['clean']}")
    return record


def _safety_net(
    config: BybitConfig,
    symbol: str,
    links: set[str],
    pair: tuple[Decimal, Decimal] | None,
    start_base: Decimal | None,
    base_coin: str,
) -> dict[str, Any]:
    """After the service is closed: nothing this run created may stay behind."""

    rest = _guarded(config)
    record: dict[str, Any] = {"cancelled": [], "sold_back": None}
    for raw in _open_rows(rest, symbol):
        if not _owned(raw, links, pair):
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
        record["wallet_base_delta"] = str(delta)
        sellable = qty >= dec(lot.get("minOrderQty")) and qty * bid >= dec(lot.get("minOrderAmt"))
        if sellable:
            link = f"p3wpfS{uuid.uuid4().hex[:10]}"
            try:
                rest.place_spot_order({"category": "spot", "symbol": symbol, "side": "Sell", "orderType": "Market",
                                       "qty": str(qty), "orderLinkId": link, "isLeverage": 0})
                record["sold_back"] = {"qty": str(qty), "link": link}
            except BybitAPIError as exc:
                record["sold_back"] = {"qty": str(qty), "failed": exc.code}
        else:
            record["sold_back"] = f"residual_below_exchange_minimum:qty={qty}"
    record["mutations"] = rest.mutations
    return record


def _run(recorder: Recorder, collector: _Collector) -> None:
    config = _load_demo_config(recorder)
    rest = _guarded(config)
    service = BybitSpotService(config, rest=rest)
    ledgers: list[DemoGuardedRest] = [rest]
    alive = True
    execution_id = ""
    symbol = PREFERRED_SYMBOL
    base_coin = "BTC"
    pair: tuple[Decimal, Decimal] | None = None
    start_base: Decimal | None = None
    links: set[str] = set()
    try:
        # ------------------------------------------------------------ universe
        # The running service re-submits a symbol whose bootstrap failed on its
        # next periodic refresh; the probe does the same, a bounded number of
        # times, instead of treating one failed bootstrap as final.
        universe = service.refresh_universe()
        refreshes = 1
        while refreshes < UNIVERSE_ATTEMPTS and not any(
            row.active_universe and row.history_ready for row in universe
        ):
            recorder.log(f"no_history_ready_after_refresh refreshes={refreshes} action=refresh_again")
            universe = service.refresh_universe()
            refreshes += 1
        recorder.stage(
            "02_universe",
            {
                "rows": [
                    {
                        "symbol": row.instrument.symbol,
                        "rank_sources": sorted(row.rank_sources),
                        "active_universe": row.active_universe,
                        "history_ready": row.history_ready,
                        "history_origin": service.market.states[row.instrument.symbol].history_origin,
                        "history_bars": len(service.market.states[row.instrument.symbol].history),
                        "tick_size": str(row.instrument.tick_size),
                        "qty_step": str(row.instrument.qty_step),
                        "min_notional": str(row.instrument.min_notional),
                    }
                    for row in universe
                ],
                "excluded_low_turnover_count": len(service.universe_excluded_low_turnover),
                "fee_rate_available": service.fees.available,
                "fee_rate_fault": service.fees.fault,
                "correlation_fault": service.correlation_fault,
            },
        )
        with_history = [row for row in universe if row.active_universe and row.history_ready]
        if not with_history:
            raise AssertionError("no_universe_row_has_history")
        chosen = next((row for row in with_history if row.instrument.symbol == PREFERRED_SYMBOL), with_history[0])
        instrument = chosen.instrument
        symbol, base_coin = instrument.symbol, instrument.base_coin

        # ------------------------------------- pre-stream gate (§11.4, live)
        pre = _manifest_view(service, symbol)
        tick = instrument.tick_size
        far = _floor_tick(dec(rest.ticker(symbol).get("bid1Price")) * Decimal("0.9"), tick)
        early = _request(
            service, instrument, order_type="LIMIT", entry=far, stop=_floor_tick(far * Decimal("0.98"), tick),
            target=_ceil_tick(far * Decimal("1.05"), tick), risk_money=Decimal("0.2"), tag="prestream",
        )
        sent_before = len(rest.mutations)
        refusal = ""
        try:
            service.adapter.submit_approved_plan(early)
        except ExecutionRejected as exc:
            refusal = str(exc)
        recorder.stage(
            "03_pre_stream_gate",
            {
                "manifest_new_entries_blocked": pre["top_level"]["new_entries_blocked"],
                "manifest_block_reason": pre["top_level"]["block_reason"],
                "symbol_allow_new_entries": pre["symbol_row"].get("allow_new_entries"),
                "symbol_feed_healthy": pre["symbol_row"].get("feed_healthy"),
                "market_readiness": list(service.market.readiness(symbol)),
                "submission_refusal": refusal,
                "orders_sent_by_the_refused_submission": len(rest.mutations) - sent_before,
            },
        )
        if not refusal or len(rest.mutations) != sent_before:
            raise AssertionError("pre_stream_submission_was_not_refused")

        # ------------------------------------------------ streams + reconcile
        service.start_websockets()
        if not _wait(lambda: service.adapter.private_connected, CONNECT_DEADLINE_SEC, "private_ws", recorder):
            raise AssertionError("private_websocket_never_connected")
        reconciliation = service.reconcile()
        recorder.stage(
            "04_private_stream_and_reconciliation",
            {
                "private_connected": service.adapter.private_connected,
                "reconciliation": reconciliation,
                "reconciliation_complete": service.adapter.reconciliation_complete,
            },
        )
        if not service.adapter.reconciliation_complete:
            raise AssertionError(f"reconciliation_incomplete:{service.adapter.reconciliation_reason}")

        def entry_allowed() -> bool:
            _tick(service)
            service.publish_manifest()
            return chosen.allow_new_entries

        if not _wait(entry_allowed, QUOTE_DEADLINE_SEC, "allow_new_entries", recorder):
            raise AssertionError("symbol_never_ready_for_new_entries:" + str(service.market.readiness(symbol)))

        def quote_ready() -> bool:
            _tick(service)
            return service.market.live_quote(symbol) is not None

        if not _wait(quote_ready, QUOTE_DEADLINE_SEC, "live_quote", recorder):
            raise AssertionError("live_quote_never_ready")
        bid, ask = service.market.live_quote(symbol)  # type: ignore[misc]
        recorder.stage(
            "05_market_and_manifest_before_entry",
            {"symbol": symbol, "bid": str(bid), "ask": str(ask), "manifest": _manifest_view(service, symbol)},
        )

        # -------------------------------------------------- plan + LIMIT entry
        start_base = _wallet_coin(rest, base_coin)
        entry = _ceil_tick(ask * (Decimal("1") + ENTRY_CROSS_FRACTION), tick)
        stop = _floor_tick(entry * (Decimal("1") - STOP_FRACTION), tick)
        target = _ceil_tick(entry * (Decimal("1") + TARGET_FRACTION), tick)
        risk_money = (TARGET_NOTIONAL * (entry - stop) / entry).quantize(Decimal("0.00000001"))
        request = _request(
            service, instrument, order_type="LIMIT", entry=entry, stop=stop, target=target,
            risk_money=risk_money, tag="entry",
        )
        pair = (target, stop)
        recorder.stage("06_approved_plan", {"request": request, "live_ask_at_build": str(ask),
                                            "wallet_base_before": str(start_base)})
        response = service.adapter.submit_approved_plan(request)
        execution_id = str(response["execution_id"])
        links = _trade_links(service, execution_id)
        trade = service.store.trade(execution_id) or {}
        places = [row for row in rest.mutations if row["operation"] == "place"]
        recorder.stage(
            "07_limit_entry_split_with_attached_tpsl",
            {
                "response": response,
                "entry_split": json.loads(str(trade.get("entry_split_json") or "{}")),
                "entry_child_count": trade.get("entry_child_count"),
                "expected_cost": json.loads(str(trade.get("expected_cost_json") or "{}")),
                "sent_payloads": places,
                "per_child_notional_at_limit": [
                    str(dec(row["payload"]["qty"]) * dec(row["payload"]["price"])) for row in places
                ],
            },
        )
        if response.get("protection_mode") != service.adapter.PROTECTION_MODE_ATTACHED:
            raise AssertionError(f"unexpected_protection_mode:{response.get('protection_mode')}")

        # -------------------------------------------------------------- fills
        def filled() -> bool:
            _tick(service)
            rows = [row for row in service.store.order_rows(execution_id) if row["role"] == "entry"]
            return bool(rows) and all(str(row["status"]) == "Filled" for row in rows)

        fills_ok = _wait(filled, FILL_DEADLINE_SEC, "entry_children_filled", recorder)
        recorder.stage(
            "08_authoritative_fills",
            {
                "all_children_filled": fills_ok,
                "fill_authority": "private_websocket_execution_events",
                "entry_rows": [
                    {key: row[key] for key in ("order_link_id", "order_id", "status", "qty", "cum_exec_qty")}
                    for row in service.store.order_rows(execution_id) if row["role"] == "entry"
                ],
                "trade": _trade_snapshot(service, execution_id),
            },
        )

        # --------------------------------------- attached protection read-back
        def protected() -> bool:
            _tick(service)
            row = service.store.trade(execution_id)
            return (
                row is not None
                and str(row["protection_state"]).startswith("VERIFIED")
                and service.adapter.reconciliation_complete
            )

        verified = _wait(protected, PROTECTION_DEADLINE_SEC, "attached_protection_verified", recorder)
        readback = _protection_readback(service, execution_id, symbol, pair)
        readback["verified"] = verified
        recorder.stage("09_attached_protection_read_back", readback)
        if not verified:
            raise AssertionError("attached_protection_never_verified:" + service.adapter.reconciliation_reason)

        # ------------------------------------- held exposure + idempotent replay
        held = _manifest_view(service, symbol)
        sent_before = len(rest.mutations)
        replay = service.adapter.submit_approved_plan(request)
        recorder.stage(
            "10_manifest_held_and_idempotent_replay",
            {
                "managed_exposure_state": held["symbol_row"].get("managed_exposure_state"),
                "has_managed_exposure": held["symbol_row"].get("has_managed_exposure"),
                "strategy_managed_qty": held["symbol_row"].get("strategy_managed_qty"),
                "new_entries_blocked": held["top_level"]["new_entries_blocked"],
                "replay_response": replay,
                "orders_sent_by_the_replay": len(rest.mutations) - sent_before,
            },
        )
        if not replay.get("idempotent_replay") or len(rest.mutations) != sent_before:
            raise AssertionError("resubmitted_plan_was_not_idempotent")

        # ----------------------------------------------------- restart (§11.9)
        bound_before = readback["protective_rows_bound_in_state"]
        service.close()
        alive = False
        rest = _guarded(config)
        ledgers.append(rest)
        service = BybitSpotService(config, rest=rest)
        alive = True
        service.refresh_universe()
        service.start_websockets()
        if not _wait(lambda: service.adapter.private_connected, CONNECT_DEADLINE_SEC, "private_ws_restart", recorder):
            raise AssertionError("private_websocket_never_connected_after_restart")
        restart_reconcile = service.reconcile()
        end = time.monotonic() + RESTART_SETTLE_SEC
        while time.monotonic() < end:
            _tick(service)
            time.sleep(POLL_SEC)
        after = _protection_readback(service, execution_id, symbol, pair)
        recorder.stage(
            "11_restart_on_the_same_state",
            {
                "history_origin_after_restart": {
                    name: state.history_origin for name, state in service.market.states.items()
                },
                "reconcile_result": restart_reconcile,
                "protective_rows_before_restart": bound_before,
                "protective_rows_after_restart": after["protective_rows_bound_in_state"],
                "protection_state_after_restart": after["protection_state"],
                "attached_rows_read_back_after_restart": after["attached_rows_count"],
                "reconciliation_complete": service.adapter.reconciliation_complete,
                "mutations_sent_by_the_restarted_service": rest.mutations,
            },
        )
        if rest.mutations:
            raise AssertionError("restart_sent_mutations")
        if after["protective_rows_bound_in_state"] != bound_before or not after["protection_state"].startswith("VERIFIED"):
            raise AssertionError("restart_changed_protection")
    finally:
        if execution_id and alive:
            try:
                recorder.stage("12_teardown", _teardown(service, execution_id, pair, recorder))
                links |= _trade_links(service, execution_id)
            except Exception as exc:  # the safety net below still runs
                recorder.stage("12_teardown", {"failed": f"{type(exc).__name__}: {exc}"})
        if alive:
            service.close()
        if execution_id:
            recorder.stage(
                "13_safety_net_after_close",
                _safety_net(config, symbol, links, pair, start_base, base_coin),
            )
        recorder.evidence["mutation_ledger"] = [row for ledger in ledgers for row in ledger.mutations]
        recorder.evidence["mutation_hosts"] = sorted(
            {row["base_url"] for ledger in ledgers for row in ledger.mutations}
        )
        recorder.evidence["service_log_tagged"] = [
            line for line in collector.lines if any(tag in line for tag in LOG_TAGS)
        ][:400]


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
        recorder.evidence["verdict"] = "part2_chain_proven_on_demo"
        return 0
    except Exception as exc:
        recorder.evidence["verdict"] = "failed"
        recorder.evidence["fatal_error"] = f"{type(exc).__name__}: {exc}"
        recorder.log(f"FATAL {type(exc).__name__}: {exc}")
        raise
    finally:
        recorder.save()


if __name__ == "__main__":
    sys.exit(main())
