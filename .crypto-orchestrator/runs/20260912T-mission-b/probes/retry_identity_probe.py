"""WP-E1 demo evidence: is resending a Spot create under the same orderLinkId safe?

The retry policy resends ``/v5/order/create`` after an ambiguous failure only
because the body carries an ``orderLinkId``.  That is safe only if Bybit Spot
refuses a second create under an ``orderLinkId`` it has already seen -- not
merely while the first order is still open.  This probe asks Bybit Demo:

    A  resting limit, still open     -> resend the identical body
    B  the same limit after cancel   -> resend the identical body
    C  a filled market buy           -> resend the identical body
    D  a buy far above the balance   -> the real 170131 path, classified

Safety: every mutation passes ``_guard``, which re-asserts a demo/testnet base
URL immediately before the call.  Every order this run creates is cancelled or
sold back.  No credential value is read, printed or stored.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any, Mapping

_REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO_ROOT / "python"))

from bybit_spot.config import BybitConfig, BybitEnvironment  # noqa: E402
from bybit_spot.rest import BybitAPIError, BybitRestClient  # noqa: E402

ALLOWED_REST_URLS = ("https://api-demo.bybit.com", "https://api-testnet.bybit.com")
SYMBOL = "BTCUSDT"
EVIDENCE = _REPO_ROOT / ".crypto-orchestrator" / "runs" / "20260912T-mission-b" / "evidence"


class GuardedRest(BybitRestClient):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.mutations: list[dict[str, Any]] = []

    def _guard(self, op: str, payload: Mapping[str, Any]) -> None:
        if self.base_url not in ALLOWED_REST_URLS:
            raise AssertionError(f"mutation_refused_non_demo_rest_url:{op}:{self.base_url}")
        self.mutations.append({"op": op, "base_url": self.base_url, "payload": dict(payload)})

    def place_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._guard("place", payload)
        return super().place_spot_order(payload)

    def cancel_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._guard("cancel", payload)
        return super().cancel_spot_order(payload)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _attempt(rest: GuardedRest, body: Mapping[str, Any]) -> dict[str, Any]:
    try:
        response = rest.place_spot_order(body)
        return {"outcome": "accepted", "retCode": response.get("retCode"), "result": response.get("result")}
    except BybitAPIError as exc:
        return {
            "outcome": "refused",
            "code": exc.code,
            "message": str(exc),
            "failure": exc.failure.as_dict() if exc.failure else None,
        }


def _history(rest: GuardedRest, link: str, *, want_terminal: bool, wait_sec: float = 20.0) -> list[dict[str, Any]]:
    deadline = time.monotonic() + wait_sec
    rows: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        rows = [r for r in rest.order_history(symbol=SYMBOL) if r.get("orderLinkId") == link]
        if rows and (not want_terminal or all(r.get("orderStatus") in {"Filled", "Cancelled", "Rejected",
                                                                         "PartiallyFilledCanceled"} for r in rows)):
            return rows
        time.sleep(1.0)
    return rows


def _open(rest: GuardedRest, link: str) -> list[dict[str, Any]]:
    return [r for r in rest.open_orders(symbol=SYMBOL, order_filter="Order") if r.get("orderLinkId") == link]


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    BybitConfig.from_env()  # loads python/.env into the process; never printed
    config = BybitConfig.from_env(dict(os.environ), load_file=False)
    if config.environment not in (BybitEnvironment.DEMO, BybitEnvironment.TESTNET):
        raise AssertionError(f"environment_must_be_demo_or_testnet:{config.environment}")
    if config.rest_url not in ALLOWED_REST_URLS:
        raise AssertionError(f"rest_url_not_demo:{config.rest_url}")
    rest = GuardedRest(
        base_url=config.rest_url,
        api_key=config.api_key,
        api_secret=config.api_secret,
        timeout_sec=20.0,
        retries=config.rest_retries,
    )
    evidence: dict[str, Any] = {"started_at": _now(), "base_url": config.rest_url, "symbol": SYMBOL, "cases": {}}
    run = uuid.uuid4().hex[:10]
    to_cancel: list[str] = []
    to_sell = Decimal("0")

    instrument = rest.instrument(SYMBOL)
    lot = instrument["lotSizeFilter"]
    tick = Decimal(instrument["priceFilter"]["tickSize"])
    base_step = Decimal(lot["basePrecision"])
    ticker = rest.ticker(SYMBOL)
    bid = Decimal(ticker["bid1Price"])
    far_price = (bid * Decimal("0.6")).quantize(tick, rounding=ROUND_DOWN)
    qty = (Decimal("12") / far_price).quantize(base_step, rounding=ROUND_DOWN)
    evidence["instrument"] = {"tickSize": str(tick), "basePrecision": str(base_step),
                              "minOrderAmt": lot.get("minOrderAmt"), "bid": str(bid)}

    try:
        # ---- A: resend while the first order is still open --------------------
        link_a = f"wpe1probeA{run}"
        body_a = {"category": "spot", "symbol": SYMBOL, "side": "Buy", "orderType": "Limit",
                  "qty": str(qty), "price": str(far_price), "timeInForce": "GTC", "orderLinkId": link_a}
        first = _attempt(rest, body_a)
        to_cancel.append(link_a)
        second = _attempt(rest, body_a)
        evidence["cases"]["A_resend_while_open"] = {"first": first, "resend": second,
                                                    "open_rows": len(_open(rest, link_a))}

        # ---- B: resend after the same order was cancelled ---------------------
        rest.cancel_spot_order({"category": "spot", "symbol": SYMBOL, "orderLinkId": link_a})
        terminal = _history(rest, link_a, want_terminal=True)
        third = _attempt(rest, body_a)
        rows_b = _history(rest, link_a, want_terminal=False, wait_sec=5.0)
        evidence["cases"]["B_resend_after_cancel"] = {
            "history_before": [r.get("orderStatus") for r in terminal],
            "resend": third,
            "rows_with_link_after": [(r.get("orderId"), r.get("orderStatus")) for r in rows_b],
            "open_rows_after": len(_open(rest, link_a)),
        }

        # ---- C: resend after a filled market buy ------------------------------
        link_c = f"wpe1probeC{run}"
        body_c = {"category": "spot", "symbol": SYMBOL, "side": "Buy", "orderType": "Market",
                  "qty": "12", "marketUnit": "quoteCoin", "orderLinkId": link_c}
        first_c = _attempt(rest, body_c)
        filled = _history(rest, link_c, want_terminal=True)
        for row in filled:
            to_sell += Decimal(row.get("cumExecQty") or "0") - Decimal(row.get("cumExecFee") or "0")
        resend_c = _attempt(rest, body_c)
        time.sleep(2.0)
        rows_c = _history(rest, link_c, want_terminal=True)
        if len(rows_c) > len(filled):
            for row in rows_c[len(filled):]:
                to_sell += Decimal(row.get("cumExecQty") or "0") - Decimal(row.get("cumExecFee") or "0")
        evidence["cases"]["C_resend_after_fill"] = {
            "first": first_c,
            "history_before": [(r.get("orderId"), r.get("orderStatus"), r.get("cumExecQty")) for r in filled],
            "resend": resend_c,
            "rows_with_link_after": [(r.get("orderId"), r.get("orderStatus"), r.get("cumExecQty")) for r in rows_c],
        }

        # ---- D: the real insufficient-balance refusal -------------------------
        wallet = rest.wallet_balance()
        usdt = Decimal("0")
        for coin in wallet.get("coin", []):
            if coin.get("coin") == "USDT":
                usdt = Decimal(coin.get("walletBalance") or "0")
        big_qty = ((usdt * 3 + Decimal("100")) / far_price).quantize(base_step, rounding=ROUND_DOWN)
        max_qty = Decimal(lot.get("maxOrderQty") or "0")
        if max_qty > 0:
            big_qty = min(big_qty, max_qty)
        link_d = f"wpe1probeD{run}"
        body_d = {"category": "spot", "symbol": SYMBOL, "side": "Buy", "orderType": "Limit",
                  "qty": str(big_qty), "price": str(far_price), "timeInForce": "GTC", "orderLinkId": link_d}
        result_d = _attempt(rest, body_d)
        if result_d["outcome"] == "accepted":
            to_cancel.append(link_d)
        evidence["cases"]["D_insufficient_balance"] = {
            "notional_vs_balance": str((big_qty * far_price / usdt) if usdt else "inf"),
            "result": result_d,
        }
    finally:
        teardown: list[dict[str, Any]] = []
        for link in to_cancel:
            for row in _open(rest, link):
                try:
                    rest.cancel_spot_order({"category": "spot", "symbol": SYMBOL, "orderId": row["orderId"]})
                    teardown.append({"cancelled": row["orderId"]})
                except BybitAPIError as exc:
                    teardown.append({"cancel_failed": row["orderId"], "code": exc.code})
        sell_qty = to_sell.quantize(base_step, rounding=ROUND_DOWN)
        if sell_qty > 0:
            try:
                rest.place_spot_order({"category": "spot", "symbol": SYMBOL, "side": "Sell",
                                       "orderType": "Market", "qty": str(sell_qty),
                                       "orderLinkId": f"wpe1probeS{run}"})
                teardown.append({"sold_back": str(sell_qty)})
            except BybitAPIError as exc:
                teardown.append({"sell_back_failed": str(sell_qty), "code": exc.code})
        leftover = []
        for link in to_cancel:
            leftover.extend(r.get("orderId") for r in _open(rest, link))
        evidence["teardown"] = teardown
        evidence["open_orders_left_by_this_run"] = leftover
        evidence["mutations"] = rest.mutations
        evidence["finished_at"] = _now()
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / "WP_E1_retry_identity_probe.json").write_text(
            json.dumps(evidence, indent=2, default=str), encoding="utf-8"
        )
        print(json.dumps(evidence["cases"], indent=2, default=str))
        print("teardown", json.dumps(teardown, default=str), "leftover", leftover)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
