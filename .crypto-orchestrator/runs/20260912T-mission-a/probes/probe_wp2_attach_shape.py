"""WP2-attach — capture the *complete* raw shape of the attached-protection row.

``probe_wp2_limit`` proved the entry shape (L1X/L2X) but summarised the rows it
read back to a fixed key list.  Attribution cannot be written against a summary:
the protective row Bybit creates carries an **exchange-generated**
``orderLinkId``, so whether the adapter can bind it to its own trade depends on
fields the summary dropped — ``parentOrderLinkId``, ``orderFilter``,
``createType``, and whatever else the payload actually contains.

This probe therefore places one L2X entry, dumps every key of every row from
``/v5/order/realtime`` (under each listing filter), of the order history and of
the execution list, then flattens itself back to the baseline.  Nothing here
reads, prints or stores a credential value.
"""

from __future__ import annotations

import json
import sys
import time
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
from bybit_spot.config import BybitConfig, BybitEnvironment
from bybit_spot.models import Instrument
from bybit_spot.rest import BybitRestClient
from probe_wp2 import (
    ALLOWED_REST_URLS,
    _assert_non_mainnet,
    _available_base_balance,
    _cancel_order,
    _fmt,
    _log,
    _market_sell,
    _mutate,
    _new_link,
    _now,
    _open_rows,
    _round_down,
    _round_up,
    _row_filter_hint,
    _wait_for_fill,
)
from probe_wp2_limit import EVIDENCE_DIR, PROBE_SYMBOL, QUOTE_NOTIONAL

EVIDENCE_FILE = EVIDENCE_DIR / "WP2_attached_row_shape.json"
TRANSCRIPT_FILE = EVIDENCE_DIR / "WP2_attached_row_shape_transcript.txt"
MARKETABLE_OFFSET = Decimal("1.002")
TP_PCT = Decimal("1.05")
SL_PCT = Decimal("0.95")


def _run(transcript: list[str], evidence: dict[str, Any]) -> None:
    cfg = BybitConfig.from_env()
    assert cfg.environment in (BybitEnvironment.DEMO, BybitEnvironment.TESTNET)
    assert cfg.rest_url in ALLOWED_REST_URLS, f"REST URL must be demo or testnet: {cfg.rest_url}"
    evidence["config"] = {"environment": cfg.environment.value, "rest_url": cfg.rest_url}
    _log(transcript, f"=== attached-row shape probe === rest_url={cfg.rest_url}")

    client = BybitRestClient(
        base_url=cfg.rest_url,
        api_key=cfg.api_key,
        api_secret=cfg.api_secret,
        timeout_sec=cfg.rest_timeout_sec,
        retries=cfg.rest_retries,
        recv_window_ms=cfg.recv_window_ms,
    )
    _assert_non_mainnet(client)
    instrument = Instrument.from_api(client.instrument(PROBE_SYMBOL))
    baseline_orders = set(_open_rows(client, PROBE_SYMBOL, transcript))
    baseline_base, _ = _available_base_balance(client, instrument.base_coin, transcript)

    book = client.orderbook(PROBE_SYMBOL, limit=1)
    ask = Decimal(str(book["a"][0][0]))
    price = _round_up(ask * MARKETABLE_OFFSET, instrument.tick_size)
    qty = _round_down(QUOTE_NOTIONAL / price, instrument.qty_step)
    link = _new_link("shape")
    payload = {
        "category": "spot",
        "symbol": PROBE_SYMBOL,
        "side": "Buy",
        "orderType": "Limit",
        "timeInForce": "IOC",
        "qty": _fmt(qty),
        "price": _fmt(price),
        "takeProfit": _fmt(_round_down(ask * TP_PCT, instrument.tick_size)),
        "stopLoss": _fmt(_round_up(ask * SL_PCT, instrument.tick_size)),
        "tpOrderType": "Market",
        "slOrderType": "Market",
        "orderLinkId": link,
    }
    evidence["entry_request"] = dict(payload)
    _log(transcript, f"entry_payload = {json.dumps(payload)}")
    response = _mutate(client, client.place_spot_order, payload)
    evidence["entry_response"] = response
    _log(transcript, f"entry_response = {json.dumps(response)}")
    entry_order_id = str(response.get("result", {}).get("orderId", ""))

    _wait_for_fill(client, PROBE_SYMBOL, link, transcript)
    time.sleep(2.0)

    # Every listing filter, every key: this is the whole point of the probe.
    realtime: dict[str, list[dict[str, Any]]] = {}
    for order_filter in (None, "Order", "tpslOrder", "StopOrder", "OcoOrder", "BidirectionalTpslOrder"):
        try:
            rows = client.open_orders(symbol=PROBE_SYMBOL, order_filter=order_filter)
        except Exception as exc:  # a refused filter is itself evidence
            realtime[str(order_filter)] = [{"_error": f"{type(exc).__name__}: {exc}"}]
            continue
        realtime[str(order_filter)] = [dict(row) for row in rows]
    evidence["order_realtime_full_rows"] = realtime
    for name, rows in realtime.items():
        _log(transcript, f"realtime[{name}] rows={len(rows)}")
        for row in rows:
            _log(transcript, f"  {json.dumps(row, sort_keys=True)}")

    evidence["order_history_full_rows"] = [
        dict(row) for row in client.order_history(symbol=PROBE_SYMBOL)
    ][:10]
    evidence["execution_full_rows"] = [
        dict(row) for row in client.executions(symbol=PROBE_SYMBOL)
    ][:10]
    evidence["entry_order_id"] = entry_order_id
    evidence["entry_order_link_id"] = link
    _log(transcript, f"entry_order_id={entry_order_id} entry_order_link_id={link}")

    # ------------------------------------------------------------- teardown
    for order_id, row in _open_rows(client, PROBE_SYMBOL, transcript).items():
        if order_id in baseline_orders:
            continue
        _cancel_order(
            client, PROBE_SYMBOL, transcript, order_id=order_id, order_filter=_row_filter_hint(row)
        )
    time.sleep(2.0)
    available, _ = _available_base_balance(client, instrument.base_coin, transcript)
    delta = _round_down(available - baseline_base, instrument.qty_step)
    last = Decimal(str(client.ticker(PROBE_SYMBOL).get("lastPrice") or "0"))
    if delta >= instrument.min_qty and delta * last >= instrument.min_notional:
        _market_sell(client, PROBE_SYMBOL, delta, "shape-sellback", transcript)
    time.sleep(2.0)
    final_base, final_locked = _available_base_balance(client, instrument.base_coin, transcript)
    leftover = sorted(set(_open_rows(client, PROBE_SYMBOL, transcript)) - baseline_orders)
    evidence["teardown"] = {
        "leftover_order_ids": leftover,
        "base_delta_vs_baseline": str(final_base - baseline_base),
        "locked_base": str(final_locked),
        "clean": not leftover and (final_base - baseline_base) < instrument.min_qty,
    }
    _log(transcript, f"teardown = {json.dumps(evidence['teardown'])}")


def main() -> int:
    transcript: list[str] = []
    evidence: dict[str, Any] = {"probe": "WP2-attached-row-shape", "started_at": _now()}
    try:
        _run(transcript, evidence)
    except Exception as exc:
        evidence["fatal_error"] = f"{type(exc).__name__}: {exc}"
        _log(transcript, f"FATAL {evidence['fatal_error']}")
        raise
    finally:
        evidence["finished_at"] = _now()
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        EVIDENCE_FILE.write_text(
            json.dumps(evidence, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
        )
        TRANSCRIPT_FILE.write_text("\n".join(transcript), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
