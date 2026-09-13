"""WP7 — the whole Part 1 chain, proven once against live Bybit Demo.

It walks the target chain end to end and records what Bybit itself reported at
every stage:

    Bybit universe -> Bybit market data -> live quote -> approved plan ->
    Bybit Spot MARKET BUY -> authoritative fill from the private stream ->
    native Spot stop installed and read back -> persisted managed exposure ->
    strategy-owned teardown.

Safety, enforced structurally rather than by convention:

* every REST client used here is a ``DemoGuardedRest``, which re-asserts that
  the resolved base URL is ``https://api-demo.bybit.com`` or
  ``https://api-testnet.bybit.com`` immediately before **every** mutating call
  (place / amend / cancel).  The adapter's own mutations pass through the same
  gate, so no code path in this run can mutate mainnet;
* the exposure is a single probe-sized MARKET BUY, sized from a real risk
  budget through the production sizing formula, never a forced quantity;
* teardown cancels only rows this run created and sells only the
  strategy-owned inventory of this one execution identity, through
  ``sell_exit`` -> ``validate_sell``, which cannot exceed it;
* a failure anywhere runs the same teardown before re-raising.

Nothing here reads, prints or stores credential values.  The REST client signs
headers; bodies are persisted as sent, and bodies never carry credentials.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path
from typing import Any

# --- probe bootstrap -------------------------------------------------------
# These probes are one-off exchange-evidence tools, not shipped runtime.  They
# live beside the evidence they produced, outside the `bybit_spot` package,
# so the service dependency preflight covers only genuine runtime imports.
# Run them from anywhere:  <interpreter> <this file>
_PROBE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = Path(__file__).resolve().parents[4]
for _candidate in (str(_REPO_ROOT / "python"), str(_PROBE_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)
# ---------------------------------------------------------------------------
from bybit_spot.config import BybitConfig, BybitEnvironment, ExecutionVenue, startup_banner
from bybit_spot.models import dec
from bybit_spot.rest import BybitAPIError, BybitDeadlineExceeded, BybitRestClient
from bybit_spot.service import BybitSpotService

RUN_ID = "20260911T-direct-part1"
EVIDENCE_DIR = (
    _REPO_ROOT / ".crypto-orchestrator" / "runs" / RUN_ID / "evidence"
)
EVIDENCE_FILE = EVIDENCE_DIR / "WP7_demo_e2e_evidence.json"
TRANSCRIPT_FILE = EVIDENCE_DIR / "WP7_demo_e2e_transcript.txt"

ALLOWED_REST_URLS = ("https://api-demo.bybit.com", "https://api-testnet.bybit.com")
PREFERRED_SYMBOL = "BTCUSDT"
# The probe's economic size.  Small enough to be irrelevant, large enough to
# clear the Spot minimum notional on any liquid USDT pair.
TARGET_NOTIONAL = Decimal("15")
STOP_FRACTION = Decimal("0.02")  # stop 2% under the live ask
TARGET_FRACTION = Decimal("0.05")  # strategy take-profit 5% above
TOLERANCE_FRACTION = Decimal("0.002")  # MT5 market_ok worst tolerated price

CONNECT_DEADLINE_SEC = 60.0
QUOTE_DEADLINE_SEC = 120.0
FILL_DEADLINE_SEC = 45.0
PROTECTION_DEADLINE_SEC = 90.0
# The exit is a two-step exchange sequence — cancel the native stop, prove it
# terminal, then market-sell — so it needs more room than a single order.
EXIT_DEADLINE_SEC = 120.0
POLL_SEC = 0.5

LOGGER = logging.getLogger("bybit_spot.wp7")


class MainnetMutationRefused(AssertionError):
    """Raised instead of mutating anything outside demo/testnet."""


class DemoGuardedRest(BybitRestClient):
    """A REST client whose every mutation is gated on a non-mainnet base URL.

    The gate is re-evaluated per call rather than once at construction, so a
    later reconfiguration cannot open a window in which a mutation escapes it.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # Every mutating body this run sent, in order.  Bodies carry no
        # credentials: the client signs headers, never the payload.
        self.mutations: list[dict[str, Any]] = []

    def _guard(self, operation: str, payload: Mapping[str, Any]) -> None:
        if self.base_url not in ALLOWED_REST_URLS:
            raise MainnetMutationRefused(
                f"mutation_refused_non_demo_rest_url:{operation}:{self.base_url}"
            )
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


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Recorder:
    def __init__(self) -> None:
        self.transcript: list[str] = []
        self.evidence: dict[str, Any] = {
            "work_package": "WP7",
            "run_id": RUN_ID,
            "purpose": "prove the Part 1 chain end to end on live Bybit Demo",
            "started_at": _now(),
            "stages": {},
        }

    def log(self, message: str) -> None:
        line = f"[{_now()}] {message}"
        self.transcript.append(line)
        print(line, flush=True)

    def stage(self, name: str, payload: Mapping[str, Any]) -> None:
        self.evidence["stages"][name] = payload
        self.log(f"{name} = {json.dumps(payload, default=str)}")

    def save(self) -> None:
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        self.evidence["finished_at"] = _now()
        EVIDENCE_FILE.write_text(
            json.dumps(self.evidence, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
        )
        TRANSCRIPT_FILE.write_text("\n".join(self.transcript) + "\n", encoding="utf-8")


def _floor_tick(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_DOWN) * tick


def _ceil_tick(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_UP) * tick


def _load_demo_config(recorder: Recorder) -> BybitConfig:
    """Load the deployed configuration, then narrow the universe for one probe.

    ``BybitConfig.from_env()`` loads ``python/.env`` into the process
    environment.  This function never opens, prints or stores that file; it
    only overrides the three universe-width variables so a single probe does
    not bootstrap 180,000 M1 bars for thirty symbols.  Every authority-bearing
    variable — environment, credentials, protection mode, deadlines — is taken
    exactly as deployed.
    """

    BybitConfig.from_env()  # side effect: load_dotenv(override=True)
    env = dict(os.environ)
    overrides = {
        "BYBIT_TOP_GAINERS": "0",
        "BYBIT_TOP_LOSERS": "0",
        "BYBIT_TOP_VOLUME": "2",
        # A cold 180,000-bar bootstrap is 184 sequential kline pages, and the
        # demo host serves them at roughly half mainnet's rate.  The default
        # 8-second per-request deadline is enough for a single page in the
        # normal case but not for the occasional stall, and one stalled page
        # fails the whole bootstrap.  Widening the per-request deadline changes
        # no validation; see the WP7 findings.
        "BYBIT_REST_TIMEOUT_SEC": "30",
    }
    env.update(overrides)
    config = BybitConfig.from_env(env, load_file=False)
    if config.venue is not ExecutionVenue.BYBIT:
        raise AssertionError(f"execution_venue_must_be_bybit:{config.venue.value}")
    if config.environment not in (BybitEnvironment.DEMO, BybitEnvironment.TESTNET):
        raise AssertionError(f"environment_must_be_demo_or_testnet:{config.environment.value}")
    if config.rest_url not in ALLOWED_REST_URLS:
        raise AssertionError(f"rest_url_must_be_demo_or_testnet:{config.rest_url}")
    recorder.stage(
        "01_environment",
        {
            "venue": config.venue.value,
            "environment": config.environment.value,
            "rest_url": config.rest_url,
            "private_ws_url": config.private_ws_url,
            "public_ws_url": config.public_ws_url,
            "public_data_host_is_mainnet": config.environment is BybitEnvironment.DEMO,
            "public_split_note": (
                "Demo Trading publishes no public stream; public market data is "
                "read unauthenticated from the mainnet public host, while every "
                "authenticated and every mutating call goes to the demo host."
            ),
            "market_protection_mode": config.market_protection_mode,
            "protection_deadline_sec": config.protection_deadline_sec,
            "history_m1_bars": config.history_m1_bars,
            "universe_overrides_for_this_probe": overrides,
            "startup_banner": startup_banner(config),
        },
    )
    return config


def _wait(predicate, deadline_sec: float, label: str, recorder: Recorder) -> bool:
    end = time.monotonic() + deadline_sec
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(POLL_SEC)
    recorder.log(f"wait_timeout label={label} deadline_sec={deadline_sec}")
    return False


def _service_loop_tick(service: BybitSpotService) -> None:
    """The duties ``BybitSpotService.run`` performs once per loop iteration.

    This probe drives the service by hand instead of calling ``run``, so the
    maintenance the main loop owns has to be driven here too — otherwise the
    probe measures the absence of its own driver rather than the product.  A
    cold start bootstraps 180,000 bars per symbol over several minutes, so the
    first live kline legitimately arrives one or more bars after the last
    bootstrapped bar; ``live_kline_gap`` is the correct fail-closed reading of
    that, and REST resync is the recovery the service already implements.
    """

    if (
        service.public_resync_requested
        and service.market.public_connected
        and time.monotonic() >= service.next_public_resync_monotonic
    ):
        service._resync_public_market()
    if service.reconcile_requested and service.adapter.private_connected:
        service.reconcile()


def _trade_snapshot(service: BybitSpotService, execution_id: str) -> dict[str, Any]:
    trade = service.store.trade(execution_id)
    if trade is None:
        return {}
    snapshot = {key: trade[key] for key in trade.keys()}
    snapshot.pop("request_json", None)
    return snapshot


def _native_stop_rows(service: BybitSpotService, symbol: str) -> list[dict[str, Any]]:
    rows = service.rest.open_orders(symbol=symbol, order_filter="tpslOrder")
    keys = (
        "orderId", "orderLinkId", "side", "orderType", "orderStatus", "orderFilter",
        "stopOrderType", "qty", "leavesQty", "price", "triggerPrice", "isLeverage",
    )
    return [{key: row.get(key) for key in keys if key in row} for row in rows]


def _teardown(service: BybitSpotService, execution_id: str, recorder: Recorder) -> dict[str, Any]:
    """Close only this run's exposure, through the adapter's own exit sequence.

    A hand-rolled "cancel the stop, then sell" teardown cannot succeed, and it
    should not: the protection maintainer re-arms an unprotected managed
    quantity on the very next tick, and ``sell_exit`` refuses inventory that a
    live native stop still reserves.  Both refusals are fail-closed behaviours
    this run exists to prove, so the teardown drives the one sequence the
    adapter owns — cancel the native stop, prove it terminal on the exchange,
    then market-sell exactly the managed quantity — instead of racing it.
    """

    record: dict[str, Any] = {}
    trade = service.store.trade(execution_id)
    if trade is None:
        record["skipped"] = "trade_identity_unknown"
        return record
    symbol = str(trade["symbol"])
    instrument = service.adapter.instruments.get(symbol)
    tolerance = instrument.qty_step if instrument is not None else Decimal("0")
    record["qty_step_tolerance"] = str(tolerance)
    record["native_rows_before_exit"] = _native_stop_rows(service, symbol)
    record["managed_open_qty_before_exit"] = str(trade["managed_open_qty"])

    # Only used for the adapter's own exit log line; the REST quote keeps the
    # teardown independent of a public feed the probe may already have closed.
    try:
        observed_bid = dec(service.rest.ticker(symbol).get("bid1Price"))
    except (BybitAPIError, BybitDeadlineExceeded, OSError, ValueError):
        observed_bid = Decimal("0")
    service.adapter._begin_strategy_exit(trade, "wp7_teardown", observed_bid)
    current = service.store.trade(execution_id)
    record["exit_state_after_begin"] = str(current["exit_state"]) if current else ""
    recorder.log(
        f"teardown exit_started kind=wp7_teardown observed_bid={observed_bid}"
        f" exit_state={record['exit_state_after_begin']}"
    )

    def flat() -> bool:
        service.adapter.maintain()
        row = service.store.trade(execution_id)
        if row is None:
            return False
        return (
            Decimal(str(row["managed_open_qty"])) <= tolerance
            and not str(row["exit_state"] or "")
            and not _native_stop_rows(service, symbol)
        )

    record["inventory_closed"] = _wait(flat, EXIT_DEADLINE_SEC, "exit_flat", recorder)
    record["final_trade"] = _trade_snapshot(service, execution_id)
    record["final_native_rows"] = _native_stop_rows(service, symbol)
    record["final_open_protection_obligations"] = [
        str(row["execution_id"]) for row in service.store.open_protection_obligations()
    ]
    record["clean"] = (
        record["inventory_closed"]
        and not record["final_native_rows"]
        and not record["final_open_protection_obligations"]
    )
    recorder.log(f"teardown_clean={record['clean']}")
    return record


def _run(recorder: Recorder) -> None:
    config = _load_demo_config(recorder)
    rest = DemoGuardedRest(
        base_url=config.rest_url,
        api_key=config.api_key,
        api_secret=config.api_secret,
        timeout_sec=config.rest_timeout_sec,
        retries=config.rest_retries,
        recv_window_ms=config.recv_window_ms,
    )
    service = BybitSpotService(config, rest=rest)
    execution_id = ""
    try:
        # ------------------------------------------------------- universe
        universe = service.refresh_universe()
        recorder.stage(
            "02_universe",
            {
                "rows": [
                    {
                        "symbol": row.instrument.symbol,
                        "rank_sources": sorted(row.rank_sources),
                        "active_universe": row.active_universe,
                        "allow_new_entries": row.allow_new_entries,
                        "history_ready": row.history_ready,
                        "tick_size": str(row.instrument.tick_size),
                        "qty_step": str(row.instrument.qty_step),
                        "min_qty": str(row.instrument.min_qty),
                        "min_notional": str(row.instrument.min_notional),
                    }
                    for row in universe
                ],
                "instrument_catalog_size": len(service.instruments),
                "history_bars_required": config.history_m1_bars,
                "instrument_metadata_source": config.rest_url,
                "public_kline_source": config.rest_url,
            },
        )
        # ``allow_new_entries`` is only meaningful once the streams are up and
        # the account is reconciled; at this point only history readiness can
        # be judged.  The real entry gate is re-read after reconciliation.
        with_history = [row for row in universe if row.active_universe and row.history_ready]
        if not with_history:
            raise AssertionError("no_universe_row_has_history")

        # ------------------------------------------------------ websockets
        service.start_websockets()
        connected = _wait(
            lambda: service.adapter.private_connected, CONNECT_DEADLINE_SEC, "private_ws", recorder
        )
        if not connected:
            raise AssertionError("private_websocket_never_connected")
        reconciliation = service.reconcile()
        recorder.stage(
            "03_private_stream_and_reconciliation",
            {
                "private_connected": service.adapter.private_connected,
                "reconciliation": reconciliation,
                "reconciliation_complete": service.adapter.reconciliation_complete,
                "reconciliation_reason": service.adapter.reconciliation_reason,
            },
        )
        if not service.adapter.reconciliation_complete:
            raise AssertionError(
                f"reconciliation_incomplete:{service.adapter.reconciliation_reason}"
            )

        # --------------------------------------------- entry-gated symbol
        # Re-publish the manifest so ``allow_new_entries`` reflects the live
        # stream and reconciliation state, then trade only a symbol the venue
        # contract itself says may take a new entry.
        def entry_allowed() -> bool:
            _service_loop_tick(service)
            service.publish_manifest()
            return any(row.allow_new_entries for row in with_history)

        if not _wait(entry_allowed, QUOTE_DEADLINE_SEC, "allow_new_entries", recorder):
            diagnosis = {
                "public_connected": service.market.public_connected,
                "private_connected": service.adapter.private_connected,
                "account_reconciled": service.account.reconciled,
                "reconciliation_complete": service.adapter.reconciliation_complete,
                "has_ambiguity": service.store.has_ambiguity(),
                "open_protection_obligations": [
                    dict(row) for row in service.store.open_protection_obligations()
                ],
                "universe_fault": service.universe_fault,
                "readiness": {
                    row.instrument.symbol: list(service.market.readiness(row.instrument.symbol))
                    for row in with_history
                },
            }
            recorder.stage("02b_entry_gate_diagnosis", diagnosis)
            raise AssertionError("no_universe_row_ready_for_new_entries")
        tradable = [row for row in with_history if row.allow_new_entries]
        chosen = next(
            (row for row in tradable if row.instrument.symbol == PREFERRED_SYMBOL), tradable[0]
        )
        symbol = chosen.instrument.symbol
        instrument = chosen.instrument
        recorder.log(f"probe_symbol={symbol} selected_by={sorted(chosen.rank_sources)}")

        # ----------------------------------------------------- live quote
        def quote_ready() -> bool:
            _service_loop_tick(service)
            return service.market.live_quote(symbol) is not None

        if not _wait(quote_ready, QUOTE_DEADLINE_SEC, "live_quote", recorder):
            ready, reason = service.market.readiness(symbol)
            raise AssertionError(f"live_quote_never_ready:{reason}:ready={ready}")
        bid, ask = service.market.live_quote(symbol)  # type: ignore[misc]
        recorder.stage(
            "04_market_data",
            {
                "symbol": symbol,
                "bid": str(bid),
                "ask": str(ask),
                "readiness": list(service.market.readiness(symbol)),
                "history_bars": len(service.market.states[symbol].history),
                "quote_authority": "public_websocket_ticker_gated_on_history_and_freshness",
            },
        )

        # -------------------------------------------------- approved plan
        tick = instrument.tick_size
        entry = _floor_tick(ask, tick)
        stop = _floor_tick(ask * (Decimal("1") - STOP_FRACTION), tick)
        target = _ceil_tick(ask * (Decimal("1") + TARGET_FRACTION), tick)
        max_entry = _ceil_tick(ask * (Decimal("1") + TOLERANCE_FRACTION), tick)
        loss_per_base = entry - stop
        if loss_per_base <= 0:
            raise AssertionError("probe_geometry_degenerate")
        # Choose the risk budget so the production sizing formula lands near the
        # target notional.  The formula is untouched; only its input is chosen.
        risk_money = (TARGET_NOTIONAL * loss_per_base / entry).quantize(Decimal("0.00000001"))
        request = {
            "schema_version": service.adapter.SCHEMA_VERSION,
            "venue": "BYBIT",
            "category": "spot",
            "request_id": f"wp7-{RUN_ID}-{int(time.time())}",
            "system_request_id": f"wp7-system-{int(time.time())}",
            "candidate_hash": f"wp7-candidate-{symbol}",
            "execution_fingerprint": f"wp7-fingerprint-{symbol}-{int(time.time())}",
            "action": "OPEN",
            "side": "BUY",
            "order_type": "MARKET",
            "bybit_symbol": symbol,
            "mt5_symbol": instrument.mt5_symbol,
            "entry": str(entry),
            "stop_loss": str(stop),
            "take_profit": str(target),
            "max_entry_price": str(max_entry),
            "expires_at_ms": int(time.time() * 1000) + 120_000,
            "risk": {
                "money": str(risk_money),
                "percent": "0",
                "max_percent": "2.5",
                "multipliers": {"strategy": "1", "ai": "1"},
            },
        }
        recorder.stage("05_approved_plan", {"request": request, "live_ask_at_build": str(ask)})

        # ---------------------------------------------------- market BUY
        response = service.adapter.submit_approved_plan(request)
        execution_id = str(response["execution_id"])
        recorder.stage(
            "06_market_buy",
            {
                "response": response,
                "entry_order_snapshot": [
                    row for row in service.store.order_rows(execution_id) if row["role"] == "entry"
                ],
                "sent_payload": [
                    row for row in rest.mutations if row["operation"] == "place"
                ],
            },
        )
        if response.get("protection_mode") != service.adapter.PROTECTION_MODE_DEGRADED:
            raise AssertionError(f"unexpected_protection_mode:{response.get('protection_mode')}")

        # ------------------------------------------ fill from private WS
        def filled() -> bool:
            trade = service.store.trade(execution_id)
            return trade is not None and Decimal(str(trade["filled_qty"])) > 0

        fill_observed = _wait(filled, FILL_DEADLINE_SEC, "entry_fill", recorder)
        executions = [
            row
            for row in service.store.order_rows(execution_id)
            if row["role"] == "entry"
        ]
        recorder.stage(
            "07_authoritative_fill",
            {
                "fill_observed": fill_observed,
                "fill_authority": "private_websocket_execution_events",
                "trade": _trade_snapshot(service, execution_id),
                "entry_orders": executions,
            },
        )
        if not fill_observed:
            raise AssertionError("entry_never_filled_within_deadline")

        # ------------------------------- native stop installed + read back
        def settled() -> bool:
            # A refusal is as settled as a verification; waiting out the full
            # deadline after Bybit has already said no proves nothing.
            service.adapter.maintain()
            trade = service.store.trade(execution_id)
            if trade is None:
                return False
            state = str(trade["protection_state"])
            return state.startswith("VERIFIED") or state in {"UNPROTECTED", "DUST_BELOW_QTY_STEP"}

        _wait(settled, PROTECTION_DEADLINE_SEC, "native_stop_settled", recorder)
        trade = service.store.trade(execution_id)
        verified = trade is not None and str(trade["protection_state"]).startswith("VERIFIED")
        stop_rows = _native_stop_rows(service, symbol)
        recorder.stage(
            "08_native_protection",
            {
                "verified": verified,
                "protection_state": str(trade["protection_state"]) if trade else "",
                "protection_mode": str(trade["protection_mode"]) if trade else "",
                "protected_qty": str(trade["protected_qty"]) if trade else "",
                "managed_open_qty": str(trade["managed_open_qty"]) if trade else "",
                "stop_rows_read_back_from_bybit": stop_rows,
                "protection_order_rows": [
                    row
                    for row in service.store.order_rows(execution_id)
                    if row["role"] in {"sl", "protective", "tp"}
                ],
                "open_protection_obligations": [
                    str(row["execution_id"])
                    for row in service.store.open_protection_obligations()
                ],
            },
        )
        if not verified:
            raise AssertionError("native_stop_never_verified_within_deadline")

        # ----------------------------------------- persisted managed state
        recorder.stage(
            "09_persisted_state",
            {
                "state_db": str(config.state_db),
                "trade": _trade_snapshot(service, execution_id),
                "orders": service.store.order_rows(execution_id),
                "managed_symbols": sorted(service.store.managed_symbols()),
                "managed_open_quantity": str(service.store.managed_open_quantity(symbol)),
                "manifest": str(service.publish_manifest()),
            },
        )
    finally:
        if execution_id:
            recorder.stage("10_teardown", _teardown(service, execution_id, recorder))
        # The complete mutation ledger, with the base URL each one was gated on.
        recorder.evidence["mutation_ledger"] = rest.mutations
        recorder.evidence["mutation_hosts"] = sorted({row["base_url"] for row in rest.mutations})
        service.close()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    recorder = Recorder()
    try:
        _run(recorder)
        recorder.evidence["verdict"] = "chain_proven_on_demo"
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
