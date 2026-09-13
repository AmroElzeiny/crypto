"""WP2-Limit probe — settle L1-L4 and A1 from live Bybit Demo responses.

Part 1's WP2 settled protection of *held* inventory (P1..P3M).  It never touched
the entry order itself, so ``MIGRATION_CONTRACT.md`` §4 still lists five open
questions.  This probe answers them from raw demo request/response bodies and
``/v5/order/realtime`` read-backs, which §5 makes the only admissible evidence:

* **L1** marketable ``Limit`` BUY (GTC) carrying ``takeProfit`` + ``stopLoss``:
  accepted?  after the fill, which native rows exist, with what
  ``stopOrderType``, quantity and trigger?
* **L2** the same with ``timeInForce=IOC``.
* **L3** what those rows cover after a **partial** fill — only if observable
  inside the probe's own safety envelope.
* **L4** whether one side triggering cancels the sibling natively, inside a
  bounded wait; otherwise recorded unverified.
* **A1** whether ``amend_spot_order`` can raise the ``qty`` of a live P3M stop.

Safety, identical to ``probe_wp2``: the resolved REST base URL is asserted to be
demo or testnet immediately before every mutating call, every order is BTCUSDT
and at most ``QUOTE_NOTIONAL`` (well under the 20 USDT ceiling), inventory the
probe did not acquire is never sold, and every phase flattens itself back to the
baseline before the next one starts.  Nothing here reads, prints or stores a
credential value.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping
from decimal import Decimal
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
from bybit_spot.rest import BybitAPIError, BybitRestClient
from probe_wp2 import (
    ALLOWED_REST_URLS,
    ExecutionsNotVisible,
    _assert_non_mainnet,
    _available_base_balance,
    _cancel_order,
    _executions_for,
    _fmt,
    _log,
    _market_sell,
    _mutate,
    _new_link,
    _now,
    _open_rows,
    _preflight_cleanup,
    _redact_body,
    _round_down,
    _round_up,
    _row_filter_hint,
    _row_summary,
    _wait_for_fill,
)

RUN_ID = "20260912T-mission-a"
EVIDENCE_DIR = (
    _REPO_ROOT / ".crypto-orchestrator" / "runs" / RUN_ID / "evidence"
)
EVIDENCE_FILE = EVIDENCE_DIR / "WP2_limit_probe_evidence.json"
TRANSCRIPT_FILE = EVIDENCE_DIR / "WP2_limit_probe_transcript.txt"

PROBE_SYMBOL = "BTCUSDT"
QUOTE_NOTIONAL = Decimal("15")
# Per-order ceiling the mission fixes at 20 USDT; the teardown chunks to it too.
MAX_ORDER_NOTIONAL = Decimal("20")
# Crossing the book by 20 bps makes the Limit marketable without being a market
# order, which is exactly the S8 shape under test.
MARKETABLE_OFFSET = Decimal("1.002")
TP_PCT = Decimal("1.05")
SL_PCT = Decimal("0.95")
# L4 needs one side to actually fire inside the bounded wait, so its entry barely
# crosses the book and its take-profit sits one basis point above that entry —
# the minimum that satisfies the 170332 rule this probe measured.
L4_ENTRY_OFFSET = Decimal("1.0002")
L4_TP_PCT = Decimal("1.0001")
L4_WAIT_SEC = 300.0
L4_POLL_SEC = 5.0
SETTLE_SEC = 1.5

_CLEANUP: dict[str, Any] = {}


def _save(transcript: list[str], evidence: dict[str, Any]) -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    EVIDENCE_FILE.write_text(
        json.dumps(evidence, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )
    TRANSCRIPT_FILE.write_text("\n".join(transcript), encoding="utf-8")


def _book_ask(client: BybitRestClient, transcript: list[str]) -> Decimal:
    book = client.orderbook(PROBE_SYMBOL, limit=1)
    ask = Decimal(str(book["a"][0][0]))
    bid = Decimal(str(book["b"][0][0]))
    _log(transcript, f"orderbook bid={bid} ask={ask} ts={book.get('ts')}")
    if ask <= 0 or bid <= 0 or ask < bid:
        raise RuntimeError(f"orderbook_unusable:bid={bid}:ask={ask}")
    return ask


def _entry_geometry(instrument: Instrument, ask: Decimal) -> tuple[Decimal, Decimal]:
    """A marketable limit price and the base quantity that keeps it under the cap."""

    price = _round_up(ask * MARKETABLE_OFFSET, instrument.tick_size)
    qty = _round_down(QUOTE_NOTIONAL / price, instrument.qty_step)
    if qty < instrument.min_qty or qty * price < instrument.min_notional:
        raise RuntimeError(
            f"probe_notional_below_exchange_minimum:qty={qty}:min_qty={instrument.min_qty}"
        )
    if qty * price > MAX_ORDER_NOTIONAL:
        raise RuntimeError(f"probe_order_exceeds_notional_cap:{qty * price}")
    return price, qty


def _cancel_all_non_baseline(
    client: BybitRestClient, transcript: list[str], baseline_orders: set[str]
) -> list[str]:
    cancelled: list[str] = []
    for order_id, row in _open_rows(client, PROBE_SYMBOL, transcript).items():
        if order_id in baseline_orders:
            continue
        try:
            _cancel_order(
                client,
                PROBE_SYMBOL,
                transcript,
                order_id=order_id,
                order_filter=_row_filter_hint(row),
            )
            cancelled.append(order_id)
        except BybitAPIError as exc:
            _log(transcript, f"cancel_error orderId={order_id} code={exc.code} msg={exc}")
    return cancelled


def _sell_back_delta(
    client: BybitRestClient,
    instrument: Instrument,
    transcript: list[str],
    baseline_base: Decimal,
    label: str,
) -> list[dict[str, Any]]:
    """Sell only what the probe added, in chunks that respect the notional cap."""

    sells: list[dict[str, Any]] = []
    for _ in range(6):
        time.sleep(SETTLE_SEC)
        available, _locked = _available_base_balance(client, instrument.base_coin, transcript)
        delta = _round_down(available - baseline_base, instrument.qty_step)
        last = Decimal(str(client.ticker(PROBE_SYMBOL).get("lastPrice") or "0"))
        if last <= 0:
            raise RuntimeError("ticker_unusable_during_teardown")
        if delta < instrument.min_qty or delta * last < instrument.min_notional:
            _log(transcript, f"{label}_sell_back_complete delta={delta}")
            break
        chunk = delta
        if chunk * last > MAX_ORDER_NOTIONAL:
            chunk = _round_down(MAX_ORDER_NOTIONAL * Decimal("0.95") / last, instrument.qty_step)
        sells.append(_market_sell(client, PROBE_SYMBOL, chunk, f"{label}-sellback", transcript))
    return sells


def _flatten(
    client: BybitRestClient,
    instrument: Instrument,
    transcript: list[str],
    baseline_orders: set[str],
    baseline_base: Decimal,
    label: str,
) -> dict[str, Any]:
    cancelled = _cancel_all_non_baseline(client, transcript, baseline_orders)
    sells = _sell_back_delta(client, instrument, transcript, baseline_base, label)
    available, locked = _available_base_balance(client, instrument.base_coin, transcript)
    leftover = sorted(set(_open_rows(client, PROBE_SYMBOL, transcript)) - baseline_orders)
    record = {
        "cancelled": cancelled,
        "sell_back_orders": len(sells),
        "leftover_order_ids": leftover,
        "base_delta_vs_baseline": str(available - baseline_base),
        "locked_base": str(locked),
        "clean": not leftover and (available - baseline_base) < instrument.min_qty,
    }
    _log(transcript, f"{label}_flatten {json.dumps(record)}")
    return record


def _protective_rows(rows: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Rows that carry a native stop/TP identity rather than a plain resting sell."""

    out: list[dict[str, Any]] = []
    for row in rows.values():
        trigger = Decimal(str(row.get("triggerPrice") or "0"))
        if str(row.get("stopOrderType") or "") or trigger > 0:
            out.append(dict(row))
    return out


def _limit_entry_attempt(
    name: str,
    body: Mapping[str, Any],
    client: BybitRestClient,
    instrument: Instrument,
    transcript: list[str],
    evidence: dict[str, Any],
    baseline_orders: set[str],
    baseline_base: Decimal,
) -> dict[str, Any]:
    """One entry shape: place, read back before and after the fill, then flatten."""

    _log(transcript, f"=== {name} attempt ===")
    link = _new_link(name.lower())
    payload = {"category": "spot", "symbol": PROBE_SYMBOL, **body, "orderLinkId": link}
    _log(transcript, f"{name}_payload = {json.dumps(_redact_body(payload))}")
    before = _open_rows(client, PROBE_SYMBOL, transcript)
    record: dict[str, Any] = {
        "name": name,
        "order_link_id": link,
        "request": _redact_body(payload),
        "rows_before": [_row_summary(row) for row in before.values()],
    }
    try:
        response = _mutate(client, client.place_spot_order, payload)
        record["response"] = response
        record["ret_code"] = int(response.get("retCode", -1))
        record["ret_msg"] = str(response.get("retMsg", ""))
        _log(transcript, f"{name}_response = {json.dumps(response)}")
    except BybitAPIError as exc:
        record["ret_code"] = int(exc.code) if isinstance(exc.code, int) else -1
        record["ret_msg"] = str(exc)
        record["accepted"] = False
        _log(transcript, f"{name}_error = {exc}")
        evidence["attempts"].append(record)
        return record

    record["accepted"] = record["ret_code"] == 0
    if not record["accepted"]:
        evidence["attempts"].append(record)
        return record

    try:
        fill_row = _wait_for_fill(client, PROBE_SYMBOL, link, transcript)
        record["order_row"] = fill_row
        record["fill_status"] = str(fill_row.get("orderStatus", ""))
        record["cum_exec_qty"] = str(fill_row.get("cumExecQty") or "0")
    except RuntimeError as exc:
        record["fill_error"] = str(exc)
    try:
        record["executions"] = _executions_for(client, PROBE_SYMBOL, link, transcript)
    except ExecutionsNotVisible as exc:
        record["executions_error"] = str(exc)

    time.sleep(SETTLE_SEC)
    after = _open_rows(client, PROBE_SYMBOL, transcript)
    created = {oid: row for oid, row in after.items() if oid not in before}
    record["rows_after_fill"] = [_row_summary(row) for row in after.values()]
    record["rows_created_by_this_entry"] = [_row_summary(row) for row in created.values()]
    record["native_protective_rows"] = [_row_summary(row) for row in _protective_rows(created)]
    _available_base = _available_base_balance(client, instrument.base_coin, transcript)
    record["available_base_after"], record["locked_base_after"] = (
        str(_available_base[0]),
        str(_available_base[1]),
    )
    _log(
        transcript,
        f"{name}_native_protective_rows = {json.dumps(record['native_protective_rows'])}",
    )
    record["flatten"] = _flatten(
        client, instrument, transcript, baseline_orders, baseline_base, name
    )
    evidence["attempts"].append(record)
    return record


def _probe_a1(
    client: BybitRestClient,
    instrument: Instrument,
    transcript: list[str],
    evidence: dict[str, Any],
    baseline_orders: set[str],
    baseline_base: Decimal,
) -> dict[str, Any]:
    """A1 — can a live P3M stop have its quantity raised by /v5/order/amend?"""

    _log(transcript, "=== A1 attempt ===")
    record: dict[str, Any] = {"name": "A1"}
    ask = _book_ask(client, transcript)
    price, qty = _entry_geometry(instrument, ask)
    buy_link = _new_link("a1buy")
    buy_payload = {
        "category": "spot",
        "symbol": PROBE_SYMBOL,
        "side": "Buy",
        "orderType": "Limit",
        "timeInForce": "GTC",
        "qty": _fmt(qty),
        "price": _fmt(price),
        "orderLinkId": buy_link,
    }
    _log(transcript, f"A1_buy_payload = {json.dumps(_redact_body(buy_payload))}")
    buy_response = _mutate(client, client.place_spot_order, buy_payload)
    _log(transcript, f"A1_buy_response = {json.dumps(buy_response)}")
    record["buy"] = {"request": _redact_body(buy_payload), "response": buy_response}
    # A plain marketable Limit BUY is itself evidence: it is the S8 shape minus
    # the attached protection, so its acceptance separates "Limit refused" from
    # "attached TP/SL refused".
    record["plain_marketable_limit_accepted"] = int(buy_response.get("retCode", -1)) == 0

    fill_row = _wait_for_fill(client, PROBE_SYMBOL, buy_link, transcript)
    record["buy"]["order_row"] = fill_row
    time.sleep(SETTLE_SEC)
    available, _locked = _available_base_balance(client, instrument.base_coin, transcript)
    held = _round_down(available - baseline_base, instrument.qty_step)
    first = _round_down(held / 2, instrument.qty_step)
    sl_price = _round_up(Decimal(str(fill_row.get("avgPrice") or price)) * SL_PCT, instrument.tick_size)
    record["held"] = str(held)
    record["stop_qty_initial"] = str(first)
    record["stop_qty_amended_to"] = str(held)
    record["trigger_price"] = str(sl_price)
    if first < instrument.min_qty or first * sl_price < instrument.min_notional:
        record["skipped"] = "half_inventory_below_exchange_minimum"
        record["flatten"] = _flatten(
            client, instrument, transcript, baseline_orders, baseline_base, "A1"
        )
        evidence["attempts"].append(record)
        return record

    stop_link = _new_link("a1stop")
    stop_payload = {
        "category": "spot",
        "symbol": PROBE_SYMBOL,
        "side": "Sell",
        "orderFilter": "tpslOrder",
        "orderType": "Market",
        "marketUnit": "baseCoin",
        "qty": _fmt(first),
        "triggerPrice": _fmt(sl_price),
        "orderLinkId": stop_link,
    }
    _log(transcript, f"A1_stop_payload = {json.dumps(_redact_body(stop_payload))}")
    stop_response = _mutate(client, client.place_spot_order, stop_payload)
    _log(transcript, f"A1_stop_response = {json.dumps(stop_response)}")
    record["stop"] = {"request": _redact_body(stop_payload), "response": stop_response}
    order_id = str(stop_response.get("result", {}).get("orderId", ""))
    time.sleep(SETTLE_SEC)
    rows = _open_rows(client, PROBE_SYMBOL, transcript)
    record["stop"]["row_before_amend"] = next(
        (_row_summary(row) for oid, row in rows.items() if oid == order_id), None
    )

    amends: list[dict[str, Any]] = []
    for variant, extra in (("with_order_filter", {"orderFilter": "tpslOrder"}), ("bare", {})):
        amend_payload = {
            "category": "spot",
            "symbol": PROBE_SYMBOL,
            "orderId": order_id,
            "qty": _fmt(held),
            **extra,
        }
        _log(transcript, f"A1_amend_{variant}_payload = {json.dumps(_redact_body(amend_payload))}")
        try:
            amend_response = _mutate(client, client.amend_spot_order, amend_payload)
            amends.append(
                {
                    "variant": variant,
                    "request": _redact_body(amend_payload),
                    "response": amend_response,
                    "ret_code": int(amend_response.get("retCode", -1)),
                    "ret_msg": str(amend_response.get("retMsg", "")),
                }
            )
            _log(transcript, f"A1_amend_{variant}_response = {json.dumps(amend_response)}")
        except BybitAPIError as exc:
            amends.append(
                {
                    "variant": variant,
                    "request": _redact_body(amend_payload),
                    "ret_code": int(exc.code) if isinstance(exc.code, int) else -1,
                    "ret_msg": str(exc),
                }
            )
            _log(transcript, f"A1_amend_{variant}_error = {exc}")
            continue
        break
    record["amends"] = amends
    time.sleep(SETTLE_SEC)
    rows = _open_rows(client, PROBE_SYMBOL, transcript)
    after_row = next((_row_summary(row) for oid, row in rows.items() if oid == order_id), None)
    record["stop"]["row_after_amend"] = after_row
    observed = Decimal(str((after_row or {}).get("qty") or "0"))
    record["amend_raised_quantity"] = bool(after_row) and observed == held
    _log(
        transcript,
        f"A1_verdict amend_raised_quantity={record['amend_raised_quantity']} observed_qty={observed}",
    )
    record["flatten"] = _flatten(
        client, instrument, transcript, baseline_orders, baseline_base, "A1"
    )
    evidence["attempts"].append(record)
    return record


def _probe_l4(
    client: BybitRestClient,
    instrument: Instrument,
    transcript: list[str],
    evidence: dict[str, Any],
    baseline_orders: set[str],
    baseline_base: Decimal,
    proven_body: Mapping[str, Any],
) -> dict[str, Any]:
    """L4 — does one side firing cancel its sibling natively, inside a bounded wait?"""

    _log(transcript, "=== L4 attempt ===")
    record: dict[str, Any] = {"name": "L4"}
    ask = _book_ask(client, transcript)
    # L4 needs one side to fire inside the bounded wait, so this entry crosses the
    # book by the smallest offset that still fills rather than the S8 offset.
    price = _round_up(ask * L4_ENTRY_OFFSET, instrument.tick_size)
    qty = _round_down(QUOTE_NOTIONAL / price, instrument.qty_step)
    if qty < instrument.min_qty or qty * price < instrument.min_notional:
        raise RuntimeError("l4_notional_below_exchange_minimum")
    # 170332, measured on this very probe: the attached take-profit must sit above
    # the *order* price, not merely above the market.  A marketable limit prices
    # itself above the ask, so the trigger is derived from the limit price.
    tp = _round_up(price * L4_TP_PCT, instrument.tick_size)
    sl = _round_up(ask * SL_PCT, instrument.tick_size)
    link = _new_link("l4")
    payload = {
        "category": "spot",
        "symbol": PROBE_SYMBOL,
        **{k: v for k, v in proven_body.items() if k not in {"price", "qty", "takeProfit", "stopLoss"}},
        "price": _fmt(price),
        "qty": _fmt(qty),
        "takeProfit": _fmt(tp),
        "stopLoss": _fmt(sl),
        "orderLinkId": link,
    }
    _log(transcript, f"L4_payload = {json.dumps(_redact_body(payload))}")
    before = _open_rows(client, PROBE_SYMBOL, transcript)
    try:
        response = _mutate(client, client.place_spot_order, payload)
    except BybitAPIError as exc:
        record["ret_code"] = int(exc.code) if isinstance(exc.code, int) else -1
        record["ret_msg"] = str(exc)
        record["verified"] = False
        record["reason"] = "entry_refused"
        evidence["attempts"].append(record)
        return record
    record["response"] = response
    record["ret_code"] = int(response.get("retCode", -1))
    _wait_for_fill(client, PROBE_SYMBOL, link, transcript)
    time.sleep(SETTLE_SEC)
    created = {
        oid: row for oid, row in _open_rows(client, PROBE_SYMBOL, transcript).items()
        if oid not in before
    }
    record["rows_created"] = [_row_summary(row) for row in created.values()]
    if len(_protective_rows(created)) < 2:
        record["verified"] = False
        record["reason"] = "no_sibling_pair_created"
        record["flatten"] = _flatten(
            client, instrument, transcript, baseline_orders, baseline_base, "L4"
        )
        evidence["attempts"].append(record)
        return record

    deadline = time.monotonic() + L4_WAIT_SEC
    timeline: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        live = _open_rows(client, PROBE_SYMBOL, transcript)
        present = sorted(oid for oid in created if oid in live)
        timeline.append({"at": _now(), "still_open": present})
        if len(present) < len(created):
            break
        time.sleep(L4_POLL_SEC)
    record["timeline"] = timeline
    live = _open_rows(client, PROBE_SYMBOL, transcript)
    still = sorted(oid for oid in created if oid in live)
    if len(still) == len(created):
        record["verified"] = False
        record["reason"] = f"neither_side_triggered_within_{int(L4_WAIT_SEC)}s"
    else:
        record["verified"] = True
        record["sibling_auto_cancelled"] = not still
        record["rows_still_open_after_trigger"] = [
            _row_summary(live[oid]) for oid in still
        ]
        _log(
            transcript,
            f"L4_verdict sibling_auto_cancelled={record['sibling_auto_cancelled']} still_open={still}",
        )
    record["flatten"] = _flatten(
        client, instrument, transcript, baseline_orders, baseline_base, "L4"
    )
    evidence["attempts"].append(record)
    return record


def _run(transcript: list[str], evidence: dict[str, Any]) -> None:
    cfg = BybitConfig.from_env()
    assert cfg.enabled, "EXECUTION_VENUE must be BYBIT"
    assert cfg.environment in (BybitEnvironment.DEMO, BybitEnvironment.TESTNET), (
        f"environment must be demo or testnet, got {cfg.environment.value}"
    )
    assert cfg.rest_url in ALLOWED_REST_URLS, f"REST URL must be demo or testnet, got {cfg.rest_url}"
    evidence["config"] = {
        "environment": cfg.environment.value,
        "rest_url": cfg.rest_url,
        "venue": cfg.venue.value,
    }
    _log(transcript, "=== WP2 limit/amend probe starting ===")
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
    evidence["instrument"] = raw_instrument
    _log(
        transcript,
        f"instrument {instrument.symbol} status={instrument.status} tick={instrument.tick_size} "
        f"qty_step={instrument.qty_step} min_qty={instrument.min_qty} "
        f"min_notional={instrument.min_notional}",
    )
    assert instrument.tradable, "probe symbol is not tradable"

    _preflight_cleanup(client, instrument, transcript, evidence)
    baseline_orders = set(_open_rows(client, PROBE_SYMBOL, transcript))
    baseline_base, _ = _available_base_balance(client, instrument.base_coin, transcript)
    evidence["baseline"] = {
        "open_order_ids": sorted(baseline_orders),
        "available_base": str(baseline_base),
    }
    _CLEANUP.update(
        client=client,
        instrument=instrument,
        baseline_orders=baseline_orders,
        baseline_base=baseline_base,
    )

    # ------------------------------------------------------------------ A1
    # Run first: it also establishes whether a plain marketable Limit BUY is
    # accepted at all, which is what separates "Limit refused" from "attached
    # TP/SL refused" in the L1/L2 readings below.
    _probe_a1(client, instrument, transcript, evidence, baseline_orders, baseline_base)

    # ------------------------------------------------------------------ L1/L2
    ask = _book_ask(client, transcript)
    price, qty = _entry_geometry(instrument, ask)
    tp = _round_down(ask * TP_PCT, instrument.tick_size)
    sl = _round_up(ask * SL_PCT, instrument.tick_size)
    shared = {
        "side": "Buy",
        "orderType": "Limit",
        "price": _fmt(price),
        "qty": _fmt(qty),
        "takeProfit": _fmt(tp),
        "stopLoss": _fmt(sl),
    }
    shapes: list[tuple[str, dict[str, Any]]] = [
        ("L1", {**shared, "timeInForce": "GTC"}),
        ("L2", {**shared, "timeInForce": "IOC"}),
    ]
    # Both time-in-force families are always measured: market intent maps to IOC
    # (nothing may rest above the market), so a GTC-only proof would not settle S8.
    proven_by_tif: dict[str, dict[str, Any]] = {}
    for name, body in shapes:
        result = _limit_entry_attempt(
            name, body, client, instrument, transcript, evidence, baseline_orders, baseline_base
        )
        if result.get("accepted") and result.get("native_protective_rows"):
            proven_by_tif[str(body["timeInForce"])] = dict(body)
            continue
        if not result.get("accepted"):
            # Retry the same time-in-force declaring the trigger order types
            # explicitly, so a refusal is attributable to the shape and not to
            # an omitted default.
            explicit = dict(body, tpOrderType="Market", slOrderType="Market")
            retry = _limit_entry_attempt(
                f"{name}X",
                explicit,
                client,
                instrument,
                transcript,
                evidence,
                baseline_orders,
                baseline_base,
            )
            if retry.get("accepted") and retry.get("native_protective_rows"):
                proven_by_tif[str(explicit["timeInForce"])] = explicit
    # IOC is the shape S8 would adopt, so it wins when both are proven.
    proven = proven_by_tif.get("IOC") or proven_by_tif.get("GTC")
    evidence["proven_entry_shapes"] = sorted(proven_by_tif)

    # ------------------------------------------------------------------ L3
    evidence["L3"] = {
        "verified": False,
        "reason": (
            "a partial fill cannot be produced inside the probe's safety envelope: "
            f"a {QUOTE_NOTIONAL} USDT marketable BTCUSDT Limit is far smaller than "
            "top-of-book depth, and widening it past the 20 USDT per-order ceiling "
            "is forbidden"
        ),
        "consequence": "protection after a partial fill stays owned by the post-fill path",
    }

    # ------------------------------------------------------------------ L4
    if proven is None:
        evidence["L4"] = {
            "verified": False,
            "reason": "no entry shape produced a native sibling pair to observe",
        }
    else:
        _probe_l4(
            client, instrument, transcript, evidence, baseline_orders, baseline_base, proven
        )

    # ------------------------------------------------------------------ done
    evidence["final_teardown"] = _flatten(
        client, instrument, transcript, baseline_orders, baseline_base, "final"
    )
    _CLEANUP["done"] = True
    evidence["verdict"] = _verdict(evidence)
    _log(transcript, f"VERDICT = {json.dumps(evidence['verdict'], indent=2)}")


def _verdict(evidence: Mapping[str, Any]) -> dict[str, Any]:
    attempts = {a["name"]: a for a in evidence.get("attempts", [])}
    out: dict[str, Any] = {}
    for name in ("L1", "L1X", "L2", "L2X"):
        attempt = attempts.get(name)
        if not attempt:
            continue
        out[name] = {
            "accepted": bool(attempt.get("accepted")),
            "ret_code": attempt.get("ret_code"),
            "ret_msg": attempt.get("ret_msg"),
            "native_protective_rows": attempt.get("native_protective_rows", []),
            "proves_attached_protection": bool(
                attempt.get("accepted") and attempt.get("native_protective_rows")
            ),
        }
    a1 = attempts.get("A1")
    if a1:
        out["A1"] = {
            "plain_marketable_limit_accepted": a1.get("plain_marketable_limit_accepted"),
            "amends": [
                {k: v for k, v in amend.items() if k != "response"}
                for amend in a1.get("amends", [])
            ],
            "amend_raised_quantity": a1.get("amend_raised_quantity", False),
        }
    out["L3"] = evidence.get("L3")
    out["L4"] = evidence.get("L4") or {
        k: v for k, v in (attempts.get("L4") or {}).items() if k not in {"timeline", "flatten"}
    }
    return out


def _emergency(transcript: list[str], evidence: dict[str, Any]) -> None:
    if not _CLEANUP or _CLEANUP.get("done"):
        return
    try:
        evidence["emergency_teardown"] = _flatten(
            _CLEANUP["client"],
            _CLEANUP["instrument"],
            transcript,
            _CLEANUP["baseline_orders"],
            _CLEANUP["baseline_base"],
            "emergency",
        )
    except Exception as exc:  # Evidence must survive a second failure.
        evidence["emergency_teardown"] = {"error": f"{type(exc).__name__}: {exc}"}
        _log(transcript, f"emergency_teardown_error {exc}")
    _CLEANUP["done"] = True


def main() -> int:
    transcript: list[str] = []
    evidence: dict[str, Any] = {
        "probe": "WP2-limit",
        "purpose": "settle MIGRATION_CONTRACT.md section 4 items L1-L4 and A1 on Bybit Demo",
        "symbol": PROBE_SYMBOL,
        "quote_notional": str(QUOTE_NOTIONAL),
        "started_at": _now(),
        "attempts": [],
    }
    try:
        _run(transcript, evidence)
    except Exception as exc:
        evidence["fatal_error"] = f"{type(exc).__name__}: {exc}"
        _log(transcript, f"FATAL {evidence['fatal_error']}")
        _emergency(transcript, evidence)
        raise
    finally:
        evidence["finished_at"] = _now()
        _save(transcript, evidence)
    return 0


if __name__ == "__main__":
    sys.exit(main())
