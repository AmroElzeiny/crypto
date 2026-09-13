"""WP2 probe — settle Bybit Spot protection shapes from live Demo API responses.

One-shot, sequentially ordered probe. It:

1. loads ``BybitConfig.from_env()`` and hard-asserts that the resolved REST URL is
   ``https://api-demo.bybit.com`` or ``https://api-testnet.bybit.com``; the same
   assertion is repeated immediately before every mutating call;
2. reads public instrument info and the latest ticker for a liquid USDT symbol;
3. buys a small amount of the base asset (market BUY, quoteCoin notional);
4. waits for the fill and derives the probe-owned quantity net of the
   base-denominated fee;
5. attempts the protection shapes from MIGRATION_CONTRACT.md section 5 against
   the held inventory, one at a time, each followed by a realtime read-back, a
   wallet ``locked`` read-back and cancellation of exactly the rows it created:

   * P1  Sell LIMIT at the TP price with an attached ``stopLoss``;
   * P2  ``orderFilter=tpslOrder`` Limit carrying both ``takeProfit`` and ``stopLoss``;
   * P2M ``orderFilter=tpslOrder`` Market carrying both ``takeProfit`` and ``stopLoss``;
   * P3  ``orderFilter=tpslOrder`` single-sided stop, Limit at the trigger;
   * P3M ``orderFilter=tpslOrder`` single-sided stop, Market on trigger;
   * CONTROL a plain Sell LIMIT at TP, to interpret any rejection;

6. sells back exactly the probe-acquired quantity (never unrelated inventory);
7. proves cleanliness against the pre-probe open-order and balance baseline.

Nothing here reads, prints or stores credential values: the REST client signs
headers, never the body, and bodies are persisted through ``_redact_body``.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from decimal import Decimal, ROUND_UP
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
from bybit_spot.config import BybitConfig, BybitEnvironment, startup_banner
from bybit_spot.models import Instrument
from bybit_spot.rest import BybitAPIError, BybitDeadlineExceeded, BybitRestClient

RUN_ID = "20260911T-direct-part1"
EVIDENCE_DIR = (
    _REPO_ROOT / ".crypto-orchestrator" / "runs" / RUN_ID / "evidence"
)
EVIDENCE_FILE = EVIDENCE_DIR / "WP2_probe_evidence.json"
TRANSCRIPT_FILE = EVIDENCE_DIR / "WP2_probe_transcript.txt"

ALLOWED_REST_URLS = ("https://api-demo.bybit.com", "https://api-testnet.bybit.com")
PROBE_SYMBOL = "BTCUSDT"
QUOTE_NOTIONAL = Decimal("15")
TP_PCT = Decimal("1.05")
SL_PCT = Decimal("0.95")
FILL_POLL_SEC = 0.5
FILL_DEADLINE_SEC = 30.0
EXEC_POLL_SEC = 0.5
EXEC_POLL_DEADLINE_SEC = 20.0
WALLET_POLL_DEADLINE_SEC = 10.0
# Leftover base inventory is only sold by the preflight when it is probe-sized.
# Anything larger is somebody else's holding and stays untouched.
PREFLIGHT_MAX_QUOTE_VALUE = QUOTE_NOTIONAL * 3
LIST_FILTERS: tuple[str | None, ...] = (None, "tpslOrder", "StopOrder")
CANCEL_FILTERS = ("Order", "tpslOrder", "StopOrder", "OcoOrder", "BidirectionalTpslOrder")
# Spot "order does not exist" / "already finished" / parameter-invalid for this
# filter.  Each means "not cancellable under this filter", so the next is tried.
NOT_UNDER_FILTER_CODES = {170213, 170120, 170121, 110001, 10001}


class ExecutionsNotVisible(RuntimeError):
    def __init__(self, order_link_id: str, waited_sec: float) -> None:
        super().__init__(f"executions_not_visible:{order_link_id}:waited_sec={waited_sec:.1f}")
        self.order_link_id = order_link_id
        self.waited_sec = waited_sec


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _log(transcript: list[str], msg: str) -> None:
    line = f"[{_now()}] {msg}"
    transcript.append(line)
    print(line, flush=True)


def _redact_body(body: Mapping[str, Any]) -> dict[str, Any]:
    forbidden = {
        "apiKey",
        "apiSecret",
        "X-BAPI-API-KEY",
        "X-BAPI-SIGN",
        "X-BAPI-TIMESTAMP",
        "X-BAPI-RECV-WINDOW",
    }
    return {k: v for k, v in body.items() if k not in forbidden}


def _save(transcript: list[str], evidence: dict[str, Any]) -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    EVIDENCE_FILE.write_text(
        json.dumps(evidence, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )
    TRANSCRIPT_FILE.write_text("\n".join(transcript), encoding="utf-8")


def _round_down(value: Decimal, step: Decimal) -> Decimal:
    return (value // step) * step


def _round_up(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).quantize(Decimal("1"), rounding=ROUND_UP) * step


def _fmt(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _new_link(prefix: str) -> str:
    link = f"wp2-{prefix}-{uuid.uuid4().hex[:8]}"
    assert len(link) <= 36, link
    return link


def _assert_non_mainnet(client: BybitRestClient) -> None:
    """Hard gate evaluated immediately before every mutating call."""

    if client.base_url not in ALLOWED_REST_URLS:
        raise AssertionError(f"mutation_refused_non_demo_rest_url:{client.base_url}")


def _mutate(client: BybitRestClient, call: Callable[[Mapping[str, Any]], dict[str, Any]], payload: Mapping[str, Any]) -> dict[str, Any]:
    _assert_non_mainnet(client)
    return call(payload)


READ_ATTEMPTS = 4
# Reads only.  A mutation is never blindly resubmitted: its outcome is proved
# by re-listing instead.
TRANSIENT_READ_ERRORS = (BybitDeadlineExceeded, OSError)
_CLEANUP_CONTEXT: dict[str, Any] = {}


def _read(call: Callable[[], Any], transcript: list[str], label: str) -> Any:
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            return call()
        except TRANSIENT_READ_ERRORS as exc:
            _log(transcript, f"transient_read_error label={label} attempt={attempt} error={type(exc).__name__}")
            if attempt == READ_ATTEMPTS:
                raise
            time.sleep(1.0 * attempt)
    raise AssertionError("unreachable")


def _open_rows(client: BybitRestClient, symbol: str, transcript: list[str]) -> dict[str, dict[str, Any]]:
    """All active rows for the symbol, keyed by orderId, across every listing."""

    rows: dict[str, dict[str, Any]] = {}
    for order_filter in LIST_FILTERS:
        try:
            listing = _read(
                lambda flt=order_filter: client.open_orders(symbol=symbol, order_filter=flt),
                transcript,
                f"open_orders:{order_filter}",
            )
        except BybitAPIError as exc:
            _log(transcript, f"list_error filter={order_filter} code={exc.code} msg={exc}")
            continue
        for row in listing:
            order_id = str(row.get("orderId", ""))
            if order_id and order_id not in rows:
                rows[order_id] = dict(row, _listed_under=order_filter or "default")
    return rows


def _row_filter_hint(row: Mapping[str, Any]) -> str | None:
    explicit = str(row.get("orderFilter", "") or "")
    if explicit in CANCEL_FILTERS:
        return explicit
    listed = str(row.get("_listed_under", ""))
    if listed in CANCEL_FILTERS:
        return listed
    kind = str(row.get("stopOrderType", "") or "")
    if kind in CANCEL_FILTERS:
        return kind
    return None


def _cancel_order(
    client: BybitRestClient,
    symbol: str,
    transcript: list[str],
    *,
    order_link_id: str | None = None,
    order_id: str | None = None,
    order_filter: str | None = None,
) -> dict[str, Any] | None:
    """Cancel one order, trying its own filter first and then every other.

    Bybit Spot cancel defaults to ``orderFilter=Order``; a tpslOrder row is
    reported "not exists" under that default, so a single-filter cancel would
    report success while leaving the stop live.  Absence is proved afterwards
    by re-listing, never inferred from a cancel response.
    """

    filters = [order_filter] if order_filter else []
    filters += [candidate for candidate in CANCEL_FILTERS if candidate not in filters]
    identity = {"orderId": order_id} if order_id else {"orderLinkId": order_link_id}
    for candidate in filters:
        payload = {"category": "spot", "symbol": symbol, "orderFilter": candidate, **identity}
        try:
            response = _mutate(client, client.cancel_spot_order, payload)
        except BybitAPIError as exc:
            if isinstance(exc.code, int) and exc.code in NOT_UNDER_FILTER_CODES:
                continue
            raise
        _log(transcript, f"cancelled {identity} orderFilter={candidate} retCode={response.get('retCode')}")
        return {"filter": candidate, "response": response}
    _log(transcript, f"cancel_not_found_under_any_filter {identity}")
    return None


def _available_base_balance(client: BybitRestClient, base_coin: str, transcript: list[str]) -> tuple[Decimal, Decimal]:
    wallet = _read(client.wallet_balance, transcript, "wallet_balance")
    for coin in wallet.get("coin", []):
        if str(coin.get("coin", "")).upper() == base_coin.upper():
            balance = Decimal(str(coin.get("walletBalance") or "0"))
            locked = Decimal(str(coin.get("locked") or "0"))
            _log(transcript, f"base_balance coin={base_coin} wallet={balance} locked={locked}")
            return balance - locked, locked
    _log(transcript, f"base_balance coin={base_coin} wallet=0 locked=0")
    return Decimal("0"), Decimal("0")


def _market_sell(client: BybitRestClient, symbol: str, qty: Decimal, prefix: str, transcript: list[str]) -> dict[str, Any]:
    link = _new_link(prefix)
    payload = {
        "category": "spot",
        "symbol": symbol,
        "side": "Sell",
        "orderType": "Market",
        "marketUnit": "baseCoin",
        "qty": _fmt(qty),
        "orderLinkId": link,
    }
    _log(transcript, f"{prefix}_payload = {json.dumps(_redact_body(payload))}")
    response = _mutate(client, client.place_spot_order, payload)
    _log(transcript, f"{prefix}_response = {json.dumps(response)}")
    time.sleep(1.0)
    return {"order_link_id": link, "request": _redact_body(payload), "response": response}


def _preflight_cleanup(
    client: BybitRestClient,
    instrument: Instrument,
    transcript: list[str],
    evidence: dict[str, Any],
) -> None:
    _log(transcript, "=== preflight cleanup ===")
    record: dict[str, Any] = {"cancelled": [], "sell": None}
    for order_id, row in _open_rows(client, instrument.symbol, transcript).items():
        link = str(row.get("orderLinkId", ""))
        parent = str(row.get("parentOrderLinkId", "") or "")
        if not (link.startswith("wp2-") or parent.startswith("wp2-")):
            continue
        try:
            _cancel_order(client, instrument.symbol, transcript, order_id=order_id, order_filter=_row_filter_hint(row))
            record["cancelled"].append(link or order_id)
        except BybitAPIError as exc:
            _log(transcript, f"preflight_cancel_error orderId={order_id} code={exc.code} msg={exc}")
    available, _ = _available_base_balance(client, instrument.base_coin, transcript)
    sellable = _round_down(available, instrument.qty_step)
    last = Decimal(str(client.ticker(instrument.symbol).get("lastPrice") or "0"))
    value = sellable * last
    if sellable < instrument.min_qty or value < instrument.min_notional:
        record["sell"] = {"skipped": "below_exchange_minimum", "available": str(available)}
    elif last <= 0 or value > PREFLIGHT_MAX_QUOTE_VALUE:
        record["sell"] = {
            "skipped": "not_probe_sized_inventory_left_untouched",
            "available": str(available),
            "quote_value": str(value),
        }
        _log(transcript, f"preflight_sell_skipped unrelated_inventory quote_value={value}")
    else:
        record["sell"] = _market_sell(client, instrument.symbol, sellable, "preflight-sell", transcript)
    evidence["preflight"] = record


def _wait_for_fill(client: BybitRestClient, symbol: str, order_link_id: str, transcript: list[str]) -> dict[str, Any]:
    deadline = time.monotonic() + FILL_DEADLINE_SEC
    while time.monotonic() < deadline:
        for row in _read(lambda: client.order_history(symbol=symbol), transcript, "order_history"):
            if row.get("orderLinkId") == order_link_id:
                status = str(row.get("orderStatus", ""))
                cum = Decimal(str(row.get("cumExecQty") or "0"))
                _log(transcript, f"fill_poll history orderStatus={status} cumExecQty={cum}")
                if status in {"Filled", "PartiallyFilledCanceled", "Cancelled"} and cum > 0:
                    return row
        time.sleep(FILL_POLL_SEC)
    raise RuntimeError(f"fill_wait_timeout:{order_link_id}")


def _executions_for(client: BybitRestClient, symbol: str, order_link_id: str, transcript: list[str]) -> list[dict[str, Any]]:
    """Poll the execution list until it shows the link's fills.

    Demo leaves ``/v5/execution/list`` blind for about a second after a market
    fill; a single read returned nothing and killed the previous run.
    """

    started = time.monotonic()
    attempt = 0
    while True:
        attempt += 1
        listing = _read(lambda: client.executions(symbol=symbol), transcript, "executions")
        rows = [row for row in listing if row.get("orderLinkId") == order_link_id]
        _log(transcript, f"executions_poll attempt={attempt} rows={len(rows)}")
        if rows:
            return rows
        if time.monotonic() - started >= EXEC_POLL_DEADLINE_SEC:
            raise ExecutionsNotVisible(order_link_id, time.monotonic() - started)
        time.sleep(EXEC_POLL_SEC)


def main() -> int:
    transcript: list[str] = []
    evidence: dict[str, Any] = {
        "probe": "WP2",
        "purpose": "settle MIGRATION_CONTRACT.md section 5 from live Bybit Demo API",
        "symbol": PROBE_SYMBOL,
        "quote_notional": str(QUOTE_NOTIONAL),
        "tp_pct": str(TP_PCT),
        "sl_pct": str(SL_PCT),
        "started_at": _now(),
        "config": {},
        "protection_attempts": [],
        "cleanup": {},
        "verdict": {},
    }
    try:
        _run_probe(transcript, evidence)
    except Exception as exc:
        evidence["fatal_error"] = f"{type(exc).__name__}: {exc}"
        _log(transcript, f"FATAL {evidence['fatal_error']}")
        _emergency_cleanup(transcript, evidence)
        raise
    finally:
        evidence["finished_at"] = _now()
        _save(transcript, evidence)
    return 0


def _emergency_cleanup(transcript: list[str], evidence: dict[str, Any]) -> None:
    """After a fatal error: cancel every probe-created row, sell only the probe delta."""

    if not _CLEANUP_CONTEXT or _CLEANUP_CONTEXT.get("done"):
        return
    client: BybitRestClient = _CLEANUP_CONTEXT["client"]
    instrument: Instrument = _CLEANUP_CONTEXT["instrument"]
    baseline_orders: set[str] = _CLEANUP_CONTEXT["baseline_orders"]
    baseline_base: Decimal = _CLEANUP_CONTEXT["baseline_base"]
    record: dict[str, Any] = {"cancelled": [], "sell": None}
    try:
        for order_id, row in _open_rows(client, instrument.symbol, transcript).items():
            if order_id not in baseline_orders:
                _cancel_order(client, instrument.symbol, transcript, order_id=order_id, order_filter=_row_filter_hint(row))
                record["cancelled"].append(order_id)
        time.sleep(1.0)
        available, _ = _available_base_balance(client, instrument.base_coin, transcript)
        delta = _round_down(available - baseline_base, instrument.qty_step)
        last = Decimal(str(client.ticker(instrument.symbol).get("lastPrice") or "0"))
        if delta >= instrument.min_qty and delta * last >= instrument.min_notional:
            record["sell"] = _market_sell(client, instrument.symbol, delta, "emergency-sell", transcript)
        final_orders = _open_rows(client, instrument.symbol, transcript)
        final_base, _ = _available_base_balance(client, instrument.base_coin, transcript)
        record["probe_leftover_order_ids"] = sorted(set(final_orders) - baseline_orders)
        record["base_delta_vs_baseline"] = str(final_base - baseline_base)
    except Exception as exc:  # Evidence must survive a second failure.
        record["error"] = f"{type(exc).__name__}: {exc}"
        _log(transcript, f"emergency_cleanup_error {record['error']}")
    evidence["emergency_cleanup"] = record
    _CLEANUP_CONTEXT["done"] = True


def _run_probe(transcript: list[str], evidence: dict[str, Any]) -> None:
    cfg = BybitConfig.from_env()
    assert cfg.enabled, "EXECUTION_VENUE must be BYBIT"
    assert cfg.environment in (BybitEnvironment.DEMO, BybitEnvironment.TESTNET), (
        f"environment must be demo or testnet, got {cfg.environment.value}"
    )
    assert cfg.rest_url in ALLOWED_REST_URLS, f"REST URL must be demo or testnet, got {cfg.rest_url}"
    evidence["config"] = {
        "environment": cfg.environment.value,
        "rest_url": cfg.rest_url,
        "public_ws_url": cfg.public_ws_url,
        "private_ws_url": cfg.private_ws_url,
        "venue": cfg.venue.value,
    }
    _log(transcript, "=== WP2 probe starting ===")
    _log(transcript, f"environment={cfg.environment.value} rest_url={cfg.rest_url}")
    _log(transcript, "startup_banner:\n" + startup_banner(cfg))

    client = BybitRestClient(
        base_url=cfg.rest_url,
        api_key=cfg.api_key,
        api_secret=cfg.api_secret,
        timeout_sec=cfg.rest_timeout_sec,
        retries=cfg.rest_retries,
        recv_window_ms=cfg.recv_window_ms,
    )
    _assert_non_mainnet(client)

    raw_instrument = client.instrument(PROBE_SYMBOL)
    instrument = Instrument.from_api(raw_instrument)
    _log(
        transcript,
        f"instrument symbol={instrument.symbol} status={instrument.status} tick={instrument.tick_size} "
        f"qty_step={instrument.qty_step} min_qty={instrument.min_qty} min_notional={instrument.min_notional} "
        f"max_market_qty={instrument.max_market_qty}",
    )
    evidence["instrument"] = {"raw": raw_instrument}

    _preflight_cleanup(client, instrument, transcript, evidence)
    baseline_orders = _open_rows(client, PROBE_SYMBOL, transcript)
    baseline_base, _ = _available_base_balance(client, instrument.base_coin, transcript)
    evidence["baseline"] = {"open_order_ids": sorted(baseline_orders), "available_base": str(baseline_base)}
    _CLEANUP_CONTEXT.update(
        client=client, instrument=instrument, baseline_orders=set(baseline_orders), baseline_base=baseline_base
    )

    raw_ticker = client.ticker(PROBE_SYMBOL)
    last_price = Decimal(str(raw_ticker.get("lastPrice") or "0"))
    evidence["ticker"] = raw_ticker
    assert last_price > 0, "ticker last price missing"

    # ------------------------------------------------------------------ BUY
    buy_link = _new_link("buy")
    buy_payload = {
        "category": "spot",
        "symbol": PROBE_SYMBOL,
        "side": "Buy",
        "orderType": "Market",
        "marketUnit": "quoteCoin",
        "qty": _fmt(QUOTE_NOTIONAL),
        "orderLinkId": buy_link,
    }
    _log(transcript, f"buy_payload = {json.dumps(_redact_body(buy_payload))}")
    buy_response = _mutate(client, client.place_spot_order, buy_payload)
    _log(transcript, f"buy_response = {json.dumps(buy_response)}")
    evidence["buy"] = {"order_link_id": buy_link, "request": _redact_body(buy_payload), "response": buy_response}
    assert int(buy_response.get("retCode", -1)) == 0, "market buy failed"

    fill_row = _wait_for_fill(client, PROBE_SYMBOL, buy_link, transcript)
    evidence["buy"]["order_row"] = fill_row
    try:
        exec_rows = _executions_for(client, PROBE_SYMBOL, buy_link, transcript)
        evidence["buy"]["executions"] = exec_rows
        filled_qty = sum((Decimal(str(r.get("execQty") or "0")) for r in exec_rows), Decimal("0"))
        notional = sum(
            (Decimal(str(r.get("execQty") or "0")) * Decimal(str(r.get("execPrice") or "0")) for r in exec_rows),
            Decimal("0"),
        )
        avg_price = notional / filled_qty
        base_fee = Decimal("0")
        for row in exec_rows:
            currency = str(row.get("feeCurrency") or instrument.base_coin)
            if currency.upper() == instrument.base_coin.upper():
                base_fee += Decimal(str(row.get("execFee") or "0"))
        evidence["buy"]["fill_authority_source"] = "execution_list"
    except ExecutionsNotVisible as exc:
        filled_qty = Decimal(str(fill_row.get("cumExecQty") or "0"))
        avg_price = Decimal(str(fill_row.get("avgPrice") or "0")) or last_price
        detail = fill_row.get("cumFeeDetail") or {}
        base_fee = Decimal(str(detail.get(instrument.base_coin) or fill_row.get("cumExecFee") or "0"))
        evidence["buy"]["fill_authority_source"] = "rest_order_history_probe_only"
        evidence["buy"]["fill_authority_note"] = f"{exc}; product path uses private WS execution events"
    _log(transcript, f"market_buy_filled qty={filled_qty} avg={avg_price} base_fee={base_fee}")
    assert filled_qty > 0, "market buy produced zero filled quantity"

    net_acquired = filled_qty - base_fee
    deadline = time.monotonic() + WALLET_POLL_DEADLINE_SEC
    held_delta = Decimal("0")
    while time.monotonic() < deadline:
        available, _ = _available_base_balance(client, instrument.base_coin, transcript)
        held_delta = available - baseline_base
        if held_delta + instrument.qty_step >= net_acquired:
            break
        time.sleep(0.5)
    protect_qty = _round_down(min(net_acquired, held_delta), instrument.qty_step)
    tp_price = _round_down(avg_price * TP_PCT, instrument.tick_size)
    sl_price = _round_up(avg_price * SL_PCT, instrument.tick_size)
    evidence["protection_inputs"] = {
        "filled_qty_gross": str(filled_qty),
        "base_fee": str(base_fee),
        "net_acquired": str(net_acquired),
        "wallet_delta": str(held_delta),
        "protect_qty": str(protect_qty),
        "avg_fill_price": str(avg_price),
        "tp_price": str(tp_price),
        "sl_price": str(sl_price),
    }
    _log(transcript, f"protection_inputs {json.dumps(evidence['protection_inputs'])}")
    assert protect_qty >= instrument.min_qty, "probe-owned quantity below min_qty"

    qty = _fmt(protect_qty)
    tp, sl = _fmt(tp_price), _fmt(sl_price)
    shapes: list[tuple[str, dict[str, Any]]] = [
        ("P1", {"side": "Sell", "orderType": "Limit", "price": tp, "qty": qty, "stopLoss": sl}),
        ("P2", {"side": "Sell", "orderFilter": "tpslOrder", "orderType": "Limit", "price": tp, "qty": qty,
                "takeProfit": tp, "stopLoss": sl}),
        ("P2M", {"side": "Sell", "orderFilter": "tpslOrder", "orderType": "Market", "marketUnit": "baseCoin",
                 "qty": qty, "takeProfit": tp, "stopLoss": sl, "tpOrderType": "Market", "slOrderType": "Market"}),
        # P2 was rejected live with 170202 "Please enter the trigger price":
        # the combined form is retried carrying a trigger.
        ("P2T", {"side": "Sell", "orderFilter": "tpslOrder", "orderType": "Market", "marketUnit": "baseCoin",
                 "qty": qty, "triggerPrice": sl, "takeProfit": tp, "stopLoss": sl, "tpOrderType": "Market",
                 "slOrderType": "Market"}),
        # Query-only filters in the docs; create attempts are Limit-priced at TP
        # so a silently-ignored filter can only produce a resting sell, never an
        # immediate market sale of the held inventory.
        ("P2O", {"side": "Sell", "orderFilter": "OcoOrder", "orderType": "Limit", "price": tp, "qty": qty,
                 "triggerPrice": sl}),
        ("P2B", {"side": "Sell", "orderFilter": "BidirectionalTpslOrder", "orderType": "Limit", "price": tp,
                 "qty": qty, "takeProfit": tp, "stopLoss": sl}),
        ("P3", {"side": "Sell", "orderFilter": "tpslOrder", "orderType": "Limit", "price": sl, "qty": qty,
                "triggerPrice": sl}),
        ("P3M", {"side": "Sell", "orderFilter": "tpslOrder", "orderType": "Market", "marketUnit": "baseCoin",
                 "qty": qty, "triggerPrice": sl}),
        ("CONTROL", {"side": "Sell", "orderType": "Limit", "price": tp, "qty": qty}),
    ]
    created_links: list[str] = [buy_link]
    for name, body in shapes:
        link = _new_link(name.lower())
        created_links.append(link)
        payload = {"category": "spot", "symbol": PROBE_SYMBOL, **body, "orderLinkId": link}
        _attempt(name, payload, client, instrument, transcript, evidence)
        available, locked = _available_base_balance(client, instrument.base_coin, transcript)
        if available + locked - baseline_base + instrument.qty_step < protect_qty:
            evidence["probe_inventory_consumed_by"] = name
            _log(transcript, f"probe_inventory_consumed_by={name}; remaining attempts skipped")
            break

    # ---------------------------------------------------------------- cleanup
    _log(transcript, "=== cleanup ===")
    leftovers = {
        order_id: row
        for order_id, row in _open_rows(client, PROBE_SYMBOL, transcript).items()
        if order_id not in baseline_orders
    }
    for order_id, row in leftovers.items():
        _cancel_order(client, PROBE_SYMBOL, transcript, order_id=order_id, order_filter=_row_filter_hint(row))
    evidence["cleanup"]["late_sweep_cancelled"] = sorted(leftovers)

    available, _ = _available_base_balance(client, instrument.base_coin, transcript)
    sell_qty = _round_down(available - baseline_base, instrument.qty_step)
    if sell_qty >= instrument.min_qty and sell_qty * last_price >= instrument.min_notional:
        evidence["cleanup"]["sell"] = _market_sell(client, PROBE_SYMBOL, sell_qty, "sell", transcript)
    else:
        evidence["cleanup"]["sell"] = {"skipped": "probe_delta_below_exchange_minimum", "delta": str(available - baseline_base)}

    final_orders = _open_rows(client, PROBE_SYMBOL, transcript)
    probe_leftover = sorted(set(final_orders) - set(baseline_orders))
    final_base, final_locked = _available_base_balance(client, instrument.base_coin, transcript)
    evidence["cleanup"].update(
        {
            "created_links": created_links,
            "probe_leftover_order_ids": probe_leftover,
            "final_available_base": str(final_base),
            "final_locked_base": str(final_locked),
            "base_delta_vs_baseline": str(final_base - baseline_base),
            "clean": not probe_leftover and final_base - baseline_base < instrument.min_qty,
        }
    )
    _CLEANUP_CONTEXT["done"] = True
    _log(transcript, f"cleanup_result {json.dumps({k: v for k, v in evidence['cleanup'].items() if k != 'sell'})}")

    evidence["verdict"] = {
        attempt["name"]: {
            "accepted": attempt["ret_code"] == 0,
            "ret_code": attempt["ret_code"],
            "ret_msg": attempt["ret_msg"],
            "rows_created": [_row_summary(row) for row in attempt.get("rows_created", [])],
            "locked_after_create": attempt.get("locked_after_create"),
        }
        for attempt in evidence["protection_attempts"]
    }
    _log(transcript, f"VERDICT = {json.dumps(evidence['verdict'], indent=2)}")


def _attempt(
    name: str,
    payload: dict[str, Any],
    client: BybitRestClient,
    instrument: Instrument,
    transcript: list[str],
    evidence: dict[str, Any],
) -> None:
    _log(transcript, f"=== {name} attempt ===")
    _log(transcript, f"{name}_payload = {json.dumps(_redact_body(payload))}")
    before = _open_rows(client, PROBE_SYMBOL, transcript)
    record: dict[str, Any] = {"name": name, "order_link_id": payload["orderLinkId"], "request": _redact_body(payload)}
    try:
        response = _mutate(client, client.place_spot_order, payload)
        record["response"] = response
        record["ret_code"] = int(response.get("retCode", -1))
        record["ret_msg"] = str(response.get("retMsg", ""))
        _log(transcript, f"{name}_response = {json.dumps(response)}")
    except BybitAPIError as exc:
        record["ret_code"] = int(exc.code) if isinstance(exc.code, int) else -1
        record["ret_msg"] = str(exc)
        _log(transcript, f"{name}_error = {exc}")
    time.sleep(1.0)
    after = _open_rows(client, PROBE_SYMBOL, transcript)
    created = [row for order_id, row in after.items() if order_id not in before]
    record["rows_created"] = created
    record["realtime_after"] = [_row_summary(row) for row in after.values()]
    _log(transcript, f"{name}_rows_created = {json.dumps([_row_summary(r) for r in created])}")
    if created:
        _, locked = _available_base_balance(client, instrument.base_coin, transcript)
        record["locked_after_create"] = str(locked)
    cancels = []
    for row in created:
        try:
            cancels.append(
                _cancel_order(client, PROBE_SYMBOL, transcript, order_id=str(row["orderId"]), order_filter=_row_filter_hint(row))
            )
        except BybitAPIError as exc:
            cancels.append({"error": {"code": exc.code, "message": str(exc)}})
            _log(transcript, f"{name}_cancel_error = {exc}")
    record["cancels"] = cancels
    time.sleep(0.5)
    remaining = [oid for oid in _open_rows(client, PROBE_SYMBOL, transcript) if oid not in before]
    record["rows_remaining_after_cancel"] = remaining
    evidence["protection_attempts"].append(record)


def _row_summary(row: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "orderId", "orderLinkId", "parentOrderLinkId", "side", "orderType", "orderStatus", "orderFilter",
        "stopOrderType", "ocoTriggerBy", "triggerDirection", "qty", "price", "triggerPrice", "takeProfit",
        "stopLoss", "tpLimitPrice", "slLimitPrice", "tpTriggerBy", "slTriggerBy", "isLeverage", "_listed_under",
    )
    return {key: row.get(key) for key in keys if key in row}


if __name__ == "__main__":
    sys.exit(main())
