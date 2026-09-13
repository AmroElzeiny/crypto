"""Read-only census of strategy-prefixed ("p3") identities on the Bybit Demo account.

Only GET endpoints are called.  The REST client is the probe's guarded client,
so even an accidental mutation would be refused off demo/testnet.  No
credential value is read, printed or stored.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wpf_demo_e2e as probe  # noqa: E402

KEYS = ("symbol", "orderId", "orderLinkId", "parentOrderLinkId", "side", "orderType", "orderStatus",
        "orderFilter", "stopOrderType", "qty", "cumExecQty", "createdTime", "updatedTime")


def _iso(ms: str | int | None) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return ""


def main() -> int:
    config = probe._load_demo_config(probe.Recorder())
    rest = probe._guarded(config)
    assert rest.base_url in probe.ALLOWED_REST_URLS, rest.base_url
    now = int(time.time() * 1000)
    start = now - 26 * 3600 * 1000
    out: dict = {"base_url": rest.base_url, "now": _iso(now), "window_start": _iso(start)}

    open_rows = list(rest.open_orders())
    seen = {str(r.get("orderId")) for r in open_rows}
    open_rows += [r for r in rest.open_orders(order_filter="tpslOrder") if str(r.get("orderId")) not in seen]
    out["open_total"] = len(open_rows)
    out["open_p3"] = [{k: r.get(k) for k in KEYS} for r in open_rows
                      if str(r.get("orderLinkId", "")).startswith("p3") or str(r.get("parentOrderLinkId", "")).startswith("p3")]

    history = list(rest.order_history(start_ms=start))
    p3_hist = [r for r in history
               if str(r.get("orderLinkId", "")).startswith("p3") or str(r.get("parentOrderLinkId", "")).startswith("p3")]
    out["history_total"] = len(history)
    out["history_p3"] = [{**{k: r.get(k) for k in KEYS}, "created_iso": _iso(r.get("createdTime"))} for r in p3_hist]

    execs = list(rest.executions(start_ms=start))
    out["executions_total"] = len(execs)
    out["executions_p3"] = [
        {"execId": r.get("execId"), "orderLinkId": r.get("orderLinkId"), "symbol": r.get("symbol"),
         "side": r.get("side"), "execQty": r.get("execQty"), "execTime_iso": _iso(r.get("execTime"))}
        for r in execs if str(r.get("orderLinkId", "")).startswith("p3")
    ]
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
