"""Read-only operational readiness check for the Bybit Spot authority service.

The operator needs one command that answers "can I start trading now, and if
not, exactly what is stopping me" *before* the service is started against a
funded account.  Reading the service log after the fact answers that too late:
the startup reconciliation is the gate, and a refusal there looks identical to
a broken deployment unless the reason is named.

Every check here is read-only by construction:

* the REST client is :class:`ReadOnlyRest`, whose three mutating entry points
  raise :class:`MutationRefused` instead of reaching the exchange, so even a
  code path that decides to submit an order cannot;
* the base URL is asserted to be a demo/testnet host before any private call;
* the state database is **copied** and every check runs on the copy, so the
  deployed database is never written -- including by ``reconcile()``, which
  legitimately blocks trades and records ambiguity;
* the bus is inspected with ``exists``/``os.access`` only; nothing is written.

The reconciliation preview runs the production ``reconcile()`` itself rather
than re-implementing its rules, so what it reports is what the service will do.
``private_websocket_not_connected`` is the expected reason here and is not a
blocker: the preflight opens no websocket, and the service opens it on startup.

No credential value is read, printed or stored; credentials are reported as
set/unset only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from .account import BybitSpotAccount
from .config import BybitConfig, BybitEnvironment
from .execution import BybitSpotExecutionAdapter
from .models import Instrument
from .rest import BybitAPIError, BybitRestClient
from .state import BybitStateStore

# Hosts a preflight may talk to.  Mainnet is refused outright: this tool reads
# private endpoints, and a readiness report is not a reason to touch real money.
ALLOWED_REST_URLS = ("https://api-demo.bybit.com", "https://api-testnet.bybit.com")

# Reasons ``reconcile()`` can return that the preflight itself causes and that
# the service resolves on its own at startup.
NON_BLOCKING_RECONCILE_REASONS = frozenset({"", "private_websocket_not_connected"})


class MutationRefused(RuntimeError):
    """A readiness check reached a code path that would mutate the exchange."""


class ReadOnlyRest(BybitRestClient):
    """A REST client whose every mutating entry point refuses to send."""

    def place_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raise MutationRefused("preflight_refused_mutation:place:" + str(payload.get("orderLinkId", "")))

    def amend_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raise MutationRefused("preflight_refused_mutation:amend:" + str(payload.get("orderLinkId", "")))

    def cancel_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raise MutationRefused("preflight_refused_mutation:cancel:" + str(payload.get("orderLinkId", "")))


@dataclass
class Check:
    """One readiness fact.

    ``blocking`` separates "the service cannot trade until this is fixed" from
    "worth knowing".  A failed non-blocking check never downgrades the verdict.
    """

    name: str
    ok: bool
    blocking: bool = True
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "blocking": self.blocking, "detail": self.detail}


def check_dependencies() -> Check:
    from .service import RUNTIME_DEPENDENCIES, MissingRuntimeDependency, check_runtime_dependencies

    try:
        check_runtime_dependencies()
    except MissingRuntimeDependency as exc:
        return Check("runtime_dependencies", False, detail={"error": str(exc)})
    return Check(
        "runtime_dependencies",
        True,
        detail={"declared": [dist for _module, dist in RUNTIME_DEPENDENCIES], "interpreter": sys.executable},
    )


def check_configuration(config: BybitConfig) -> Check:
    """Environment, endpoints and whether credentials are present.

    Only the presence of a credential is reported -- never its value, length or
    any prefix of it.
    """

    demo = config.environment in (BybitEnvironment.DEMO, BybitEnvironment.TESTNET)
    detail = {
        "environment": config.environment.value,
        "venue": config.venue.value,
        "enabled": bool(config.enabled),
        "rest_url": config.rest_url,
        "public_ws_url": config.public_ws_url,
        "private_ws_url": config.private_ws_url,
        "rest_url_allowed": config.rest_url in ALLOWED_REST_URLS,
        "api_key_set": bool(config.api_key),
        "api_secret_set": bool(config.api_secret),
        "quote": config.quote,
        "bus_root": str(config.bus_root),
        "state_db": str(config.state_db),
        "max_total_cost_r": str(config.max_total_cost_r),
        "max_open_trades": config.max_open_trades,
        "order_split_enabled": bool(config.order_split_enabled),
        "max_child_order_notional": str(config.max_child_order_notional),
        "market_protection_mode": config.market_protection_mode,
        "correlation_enabled": bool(config.correlation_enabled),
    }
    ok = bool(
        demo
        and config.enabled
        and config.rest_url in ALLOWED_REST_URLS
        and config.api_key
        and config.api_secret
    )
    return Check("configuration", ok, detail=detail)


def check_clock(rest: BybitRestClient, config: BybitConfig) -> Check:
    """Local clock against the exchange, measured against the signing window.

    A signed request whose timestamp is outside ``recv_window`` is rejected by
    Bybit, so clock drift presents as an authentication failure rather than as
    a clock problem.
    """

    before = int(time.time() * 1000)
    response = rest.request("GET", "/v5/market/time", {})
    after = int(time.time() * 1000)
    result = response.get("result")
    server_ms = int(response.get("time") or 0)
    if not server_ms and isinstance(result, Mapping):
        nano = int(result.get("timeNano") or 0)
        second = int(result.get("timeSecond") or 0)
        server_ms = nano // 1_000_000 if nano else second * 1000
    local_mid = (before + after) // 2
    drift = server_ms - local_mid
    budget = config.recv_window_ms // 2
    return Check(
        "clock_drift",
        abs(drift) <= budget,
        detail={
            "server_ms": server_ms,
            "local_ms": local_mid,
            "drift_ms": drift,
            "recv_window_ms": config.recv_window_ms,
            "budget_ms": budget,
            "round_trip_ms": after - before,
        },
    )


def check_market(rest: BybitRestClient, config: BybitConfig) -> tuple[Check, dict[str, Instrument]]:
    """The instrument catalog the sizing, rounding and minimum rules come from."""

    instruments = {row.symbol: row for row in (Instrument.from_api(raw) for raw in rest.instruments())}
    quoted = [item for item in instruments.values() if item.quote_coin == config.quote]
    trading = [item for item in quoted if item.status == "Trading"]
    return (
        Check(
            "instrument_catalog",
            bool(trading),
            detail={
                "instruments_total": len(instruments),
                "quote": config.quote,
                "quoted_total": len(quoted),
                "tradable_total": len(trading),
                "sample": sorted(item.symbol for item in trading)[:5],
            },
        ),
        instruments,
    )


def check_account(rest: BybitRestClient, config: BybitConfig) -> Check:
    """Signed connectivity, the quote balance, and the real fee rate."""

    wallet = rest.wallet_balance()
    balance = Decimal("0")
    for coin in wallet.get("coin", []):
        if str(coin.get("coin")) == config.quote:
            balance = Decimal(str(coin.get("walletBalance") or "0"))
    fee_rows = rest.fee_rates(symbol="BTCUSDT")
    taker = fee_rows[0].get("takerFeeRate") if fee_rows else None
    return Check(
        "account",
        balance > 0,
        detail={
            "quote": config.quote,
            "wallet_balance": str(balance),
            "coins_held": len(wallet.get("coin", [])),
            "taker_fee_rate_btcusdt": taker,
            "fee_rate_source": "account_api" if taker is not None else "unavailable",
            "configured_fallback_taker": str(config.estimated_taker_fee_rate),
        },
    )


def check_bus(config: BybitConfig) -> Check:
    """The file bus the EA and the service exchange requests through.

    Existence and writability only -- the preflight never creates or removes a
    bus file, because the deployed bus lives in the terminal's own tree.
    """

    from .service import BybitBus

    bus = BybitBus(config.bus_root)
    paths = {
        "market": bus.market,
        "execution_requests": bus.requests,
        "execution_processing": bus.processing,
        "execution_responses": bus.responses,
        "execution_rejected": bus.rejected,
        "config": bus.config,
        "logs": bus.logs,
    }
    detail: dict[str, Any] = {"root": str(config.bus_root), "directories": {}}
    missing: list[str] = []
    for name, path in paths.items():
        exists = path.is_dir()
        writable = bool(exists and os.access(path, os.W_OK))
        detail["directories"][name] = {"path": str(path), "exists": exists, "writable": writable}
        if not exists or not writable:
            missing.append(name)
    pending = sorted(p.name for p in bus.requests.glob("*.json")) if bus.requests.is_dir() else []
    detail["pending_execution_requests"] = pending
    # A directory the service creates itself is not a blocker; an existing one
    # that cannot be written to is.
    unwritable = [name for name in missing if paths[name].is_dir()]
    detail["missing_or_unwritable"] = missing
    return Check("bus", not unwritable, detail=detail)


def copy_state_db(source: Path, destination: Path) -> Path:
    """Copy the state database and its WAL sidecars so checks never write it."""

    destination.mkdir(parents=True, exist_ok=True)
    target = destination / source.name
    if source.exists():
        for suffix in ("", "-wal", "-shm"):
            sidecar = source.with_name(source.name + suffix)
            if sidecar.exists():
                shutil.copy2(sidecar, destination / sidecar.name)
    return target


def check_state(store: BybitStateStore, source: Path) -> Check:
    """What the service already believes it owns.

    Reported per trade because a single unprotected or ambiguous row is what
    makes ``reconcile()`` refuse, and the operator cannot act on a count.
    """

    open_trades = store.open_trades()
    rows = []
    for trade in open_trades:
        rows.append(
            {
                "execution_id": str(trade.get("execution_id")),
                "symbol": str(trade.get("symbol")),
                "status": str(trade.get("status")),
                "managed_open_qty": str(trade.get("managed_open_qty")),
                "protection_state": str(trade.get("protection_state")),
                "exit_state": str(trade.get("exit_state")),
                "reconciliation_state": str(trade.get("reconciliation_state")),
                "active_orders": [
                    {"role": str(row["role"]), "status": str(row["status"]), "link": str(row["order_link_id"])}
                    for row in store.order_rows(str(trade.get("execution_id")))
                    if str(row["status"]) in {"Created", "REST_ACK", "New", "PartiallyFilled", "Untriggered", "Triggered"}
                ],
            }
        )
    ambiguous = store.has_ambiguity()
    return Check(
        "state_database",
        not ambiguous,
        detail={
            "source": str(source),
            "source_exists": source.exists(),
            "open_trades": len(open_trades),
            "has_ambiguity": ambiguous,
            "trades": rows,
        },
    )


def check_reconciliation(
    rest: ReadOnlyRest,
    store: BybitStateStore,
    config: BybitConfig,
    instruments: Mapping[str, Instrument],
) -> Check:
    """Run the production startup gate against the copied state.

    The adapter is the real one, so the answer is the service's answer and not
    a re-implementation of it.  Orphan links are dated from order history so
    the report can say *when* a 24 h lookback stops seeing them.
    """

    account = BybitSpotAccount(store, quote=config.quote)
    # One instant for the whole preview.  With the wall clock the lookback the
    # report prints and the lookback ``reconcile()`` computes milliseconds
    # later are different numbers, and every age in the report is measured
    # against a moment that has already passed.
    now_ms = int(time.time() * 1000)
    adapter = BybitSpotExecutionAdapter(
        rest,
        store,
        account,
        instruments,
        clock_ms=lambda: now_ms,
        fee_rate=config.estimated_taker_fee_rate,
        slippage_rate=config.estimated_slippage_rate,
        max_total_cost_r=config.max_total_cost_r,
        max_open_trades=config.max_open_trades,
        market_protection_mode=config.market_protection_mode,
        # The preview must use the operator's configured lookback, not the class
        # default: otherwise it reports a window the service will not use.
        reconcile_min_lookback_ms=config.reconcile_min_lookback_sec * 1000,
    )
    start_ms = adapter._reconcile_history_start_ms(now_ms)
    acknowledged = store.acknowledged_orphans()
    detail: dict[str, Any] = {
        "observed_at_ms": now_ms,
        "observed_at_utc": _iso(now_ms),
        "lookback_start_ms": start_ms,
        "lookback_hours": round((now_ms - start_ms) / 3_600_000, 2),
        "lookback_floor_hours": round(adapter.reconcile_min_lookback_ms / 3_600_000, 2),
        "lookback_floor_is_default": (
            adapter.reconcile_min_lookback_ms == adapter.RECONCILE_MIN_LOOKBACK_MS
        ),
        # Every identity the operator has disowned, with who did it and why.
        # A silent acknowledgement would make this gate untrustworthy; it is
        # printed whether or not it is still being exercised.
        "acknowledged_orphans": acknowledged,
        "acknowledged_orphan_count": len(acknowledged),
    }
    try:
        result = adapter.reconcile()
    except MutationRefused as exc:
        return Check("reconciliation", False, detail={**detail, "mutation_attempted": str(exc)})
    except BybitAPIError as exc:
        return Check("reconciliation", False, detail={**detail, "api_error": exc.code})
    reason = str(result.get("reason", ""))
    orphans = [str(item) for item in result.get("orphaned", [])]
    detail.update(
        {
            "complete": bool(result.get("complete")),
            "reason": reason,
            "orphaned": orphans,
            "duplicates": result.get("duplicates", []),
            "unprotected": result.get("unprotected", []),
            "missing_orders": result.get("missing_orders", []),
            "encroachment": result.get("encroachment", []),
            "foreign_activity": result.get("foreign_activity", {}),
            # Identities this very pass skipped because they are acknowledged.
            # Without it an acknowledgement that no longer matches anything on
            # the exchange looks the same as one that is doing the work.
            "acknowledged_applied": result.get("acknowledged", []),
        }
    )
    if orphans:
        detail["orphan_ages"] = _orphan_ages(rest, orphans, start_ms=start_ms, now_ms=now_ms)
        newest = max((row["created_ms"] for row in detail["orphan_ages"] if row["created_ms"]), default=0)
        if newest:
            detail["orphans_leave_lookback_ms"] = newest + adapter.reconcile_min_lookback_ms
            detail["orphans_leave_lookback_utc"] = _iso(newest + adapter.reconcile_min_lookback_ms)
    blocking_reason = "" if reason in NON_BLOCKING_RECONCILE_REASONS else reason
    detail["blocking_reason"] = blocking_reason
    detail["trading_gate"] = "open" if not blocking_reason else "closed"
    return Check("reconciliation", not blocking_reason, detail=detail)


def _orphan_ages(
    rest: BybitRestClient, orphans: list[str], *, start_ms: int, now_ms: int
) -> list[dict[str, Any]]:
    """Date every orphan so its age is a fact, not a guess.

    Executions are dated too, from the execution feed.  Dating only the orders
    would let an orphan execution younger than every orphan order go unseen,
    and the report would then promise a clear time that has not arrived.
    """

    wanted_orders = {item for item in orphans if not item.startswith("execution:")}
    wanted_execs = {item[len("execution:") :] for item in orphans if item.startswith("execution:")}
    created: dict[str, int] = {}
    if wanted_orders:
        for row in rest.order_history(start_ms=start_ms):
            link = str(row.get("orderLinkId", "")) or str(row.get("orderId", ""))
            if link in wanted_orders:
                created[link] = _int(row.get("createdTime"))
    if wanted_execs:
        for row in rest.executions(start_ms=start_ms):
            exec_id = str(row.get("execId", ""))
            if exec_id in wanted_execs:
                created["execution:" + exec_id] = _int(row.get("execTime"))
    return [
        {
            "identity": item,
            "created_ms": created.get(item, 0),
            "created_utc": _iso(created[item]) if created.get(item) else "",
            "age_hours": round((now_ms - created[item]) / 3_600_000, 2) if created.get(item) else None,
        }
        for item in orphans
    ]


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _iso(ms: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(config: BybitConfig | None = None, *, workdir: Path | None = None) -> dict[str, Any]:
    """Execute every check and return the report."""

    config = config or BybitConfig.from_env()
    configuration = check_configuration(config)
    checks: list[Check] = [check_dependencies(), configuration]
    report: dict[str, Any] = {
        "schema_version": "bybit_spot_preflight_v1",
        "generated_at_utc": _iso(int(time.time() * 1000)),
    }
    if not configuration.ok:
        # Never open a private session against an endpoint the configuration
        # check just refused.
        report["checks"] = [check.as_dict() for check in checks]
        report["verdict"] = "not_ready"
        report["blocking"] = [check.name for check in checks if not check.ok and check.blocking]
        return report
    rest = ReadOnlyRest(
        base_url=config.rest_url,
        api_key=config.api_key,
        api_secret=config.api_secret,
        timeout_sec=config.rest_timeout_sec,
        retries=config.rest_retries,
        recv_window_ms=config.recv_window_ms,
    )
    if rest.base_url not in ALLOWED_REST_URLS:
        raise AssertionError("preflight_refused_non_demo_rest_url:" + rest.base_url)
    checks.append(check_clock(rest, config))
    market, instruments = check_market(rest, config)
    checks.append(market)
    checks.append(check_account(rest, config))
    checks.append(check_bus(config))
    temp = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="po3_preflight_"))
    copy = copy_state_db(config.state_db, temp)
    store = BybitStateStore(copy)
    try:
        checks.append(check_state(store, config.state_db))
        checks.append(check_reconciliation(rest, store, config, instruments))
    finally:
        store.close()
    blocking = [check.name for check in checks if not check.ok and check.blocking]
    report["checks"] = [check.as_dict() for check in checks]
    report["blocking"] = blocking
    report["verdict"] = "ready" if not blocking else "not_ready"
    report["state_db_copy"] = str(copy)
    return report


def format_report(report: Mapping[str, Any]) -> str:
    lines = [f"bybit spot preflight  {report.get('generated_at_utc', '')}"]
    for check in report.get("checks", []):
        mark = "PASS" if check["ok"] else ("BLOCK" if check["blocking"] else "warn")
        lines.append(f"  [{mark:>5}] {check['name']}")
    lines.append(f"verdict: {report.get('verdict')}")
    if report.get("blocking"):
        lines.append("blocking: " + ", ".join(report["blocking"]))
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Bybit Spot readiness check")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON")
    parser.add_argument("--out", type=Path, default=None, help="Write the JSON report to this path")
    args = parser.parse_args()
    report = run()
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, indent=2, default=str) if args.json else format_report(report))
    return 0 if report.get("verdict") == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
