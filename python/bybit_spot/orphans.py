"""Operator tool for strategy-prefixed exchange activity nobody owns.

Startup reconciliation refuses to trade while any order or execution carrying
the ``p3`` strategy prefix has no owning row in the state database.  That gate
is correct: such an identity means either a lost trade this service must adopt
before it places another, or a second process writing under our identity.  In
both cases placing a new order first would be reckless.

It has one operational consequence, though.  The gate clears on its own only
when the identity falls out of the reconciliation lookback -- by default 24
hours after the identity was created.  An operator who has *examined* the
identity and knows it is inert (a finished probe, a manual test) otherwise has
no way to say so, and waits out a day for a fact already established.

This tool is that way of saying so, and it is deliberately narrow:

* **named identities only.**  There is no wildcard and no "ignore all orphans"
  switch.  Acknowledging is a statement about one identity, so it cannot
  silence the next, different orphan -- which is the event the gate exists for.
* **attributed and auditable.**  Every acknowledgement records who made it, why,
  and what the exchange said about the identity at the time.
* **not adoption.**  An acknowledged identity is demoted to foreign activity,
  not taken into the ledger.  If it is a live SELL it can still block by
  encroaching on inventory a managed trade is holding.
* **reversible.**  ``forget`` withdraws an acknowledgement and the identity
  blocks again on the next reconciliation.

Reading the exchange is read-only by construction: the REST client is the
preflight's :class:`~bybit_spot.preflight.ReadOnlyRest`, whose mutating entry
points refuse to send, the base URL is asserted to be demo/testnet, and the
preview runs against a *copy* of the state database.  The only write this tool
ever performs is the acknowledgement row itself, into the service's own state
database, and it names the file it is writing before it does.
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any, Mapping

from .config import BybitConfig
from .preflight import (
    ALLOWED_REST_URLS,
    ReadOnlyRest,
    _iso,
    check_market,
    check_reconciliation,
    copy_state_db,
)
from .state import BybitStateStore


def _kind_for(identity: str) -> str:
    return "execution" if identity.startswith("execution:") else "order"


def preview(config: BybitConfig, *, workdir: Path | None = None) -> dict[str, Any]:
    """What reconciliation says right now, without touching anything.

    The state database is copied first because ``reconcile()`` legitimately
    writes (it blocks trades and records ambiguity); a diagnostic read must not
    be able to change the service's own state.
    """

    rest = ReadOnlyRest(
        base_url=config.rest_url,
        api_key=config.api_key,
        api_secret=config.api_secret,
        timeout_sec=config.rest_timeout_sec,
        retries=config.rest_retries,
        recv_window_ms=config.recv_window_ms,
    )
    if rest.base_url not in ALLOWED_REST_URLS:
        raise AssertionError("orphans_refused_non_demo_rest_url:" + rest.base_url)
    _market, instruments = check_market(rest, config)
    temp = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="po3_orphans_"))
    store = BybitStateStore(copy_state_db(config.state_db, temp))
    try:
        check = check_reconciliation(rest, store, config, instruments)
    finally:
        store.close()
    detail = dict(check.detail)
    detail["ok"] = check.ok
    return detail


def _open_deployed(config: BybitConfig) -> BybitStateStore:
    if not config.state_db.exists():
        raise SystemExit("state database not found: " + str(config.state_db))
    return BybitStateStore(config.state_db)


def cmd_status(config: BybitConfig) -> int:
    detail = preview(config)
    print("state database : " + str(config.state_db))
    print("observed at    : " + str(detail.get("observed_at_utc", "")))
    print(
        "lookback       : {0} h (floor {1} h{2})".format(
            detail.get("lookback_hours"),
            detail.get("lookback_floor_hours"),
            "" if detail.get("lookback_floor_is_default") else ", BELOW DEFAULT",
        )
    )
    print("trading gate   : " + str(detail.get("trading_gate", "")))
    print("reason         : " + (str(detail.get("reason", "")) or "(none)"))
    orphans = list(detail.get("orphaned", []))
    if orphans:
        print(f"orphans        : {len(orphans)}")
        for row in detail.get("orphan_ages", []):
            print(
                "  {identity}  created={created}  age_hours={age}".format(
                    identity=row["identity"],
                    created=row["created_utc"] or "unknown",
                    age=row["age_hours"],
                )
            )
        if detail.get("orphans_leave_lookback_utc"):
            print("  they leave the lookback at " + str(detail["orphans_leave_lookback_utc"]))
    else:
        print("orphans        : none")
    applied = list(detail.get("acknowledged_applied", []))
    print("acknowledged   : {0} recorded, {1} applied this pass".format(
        detail.get("acknowledged_orphan_count", 0), len(applied)
    ))
    for row in detail.get("acknowledged_orphans", []):
        marker = "*" if row["identity"] in applied else " "
        print(
            "  {marker}{identity}  by={operator}  at={at}  reason={reason}".format(
                marker=marker,
                identity=row["identity"],
                operator=row["operator"],
                at=_iso(row["acknowledged_ms"]),
                reason=row["reason"],
            )
        )
    return 0 if detail.get("ok") else 1


def cmd_list(config: BybitConfig) -> int:
    store = _open_deployed(config)
    try:
        rows = store.acknowledged_orphans()
    finally:
        store.close()
    print(json.dumps(rows, indent=2, default=str))
    return 0


def _record(
    store: BybitStateStore,
    identities: list[str],
    *,
    operator: str,
    reason: str,
    evidence_by_identity: Mapping[str, Mapping[str, Any]],
) -> None:
    for identity in identities:
        evidence = dict(evidence_by_identity.get(identity, {}))
        store.acknowledge_orphan(
            identity,
            kind=_kind_for(identity),
            operator=operator,
            reason=reason,
            symbol=str(evidence.get("symbol", "")),
            created_ms=int(evidence.get("created_ms", 0) or 0),
            evidence=evidence,
        )
        print("acknowledged " + identity)


def cmd_acknowledge(config: BybitConfig, args: argparse.Namespace) -> int:
    identities = [item.strip() for item in args.identity if item.strip()]
    if not identities:
        raise SystemExit("no identity given")
    evidence: dict[str, dict[str, Any]] = {}
    if not args.force:
        # Verify against the exchange before disowning anything.  Acknowledging
        # an identity reconciliation is not reporting pre-authorises something
        # nobody has examined, which is the opposite of what this tool is for.
        detail = preview(config)
        reported = set(detail.get("orphaned", []))
        unknown = [item for item in identities if item not in reported]
        if unknown:
            raise SystemExit(
                "not currently reported as orphans: "
                + ", ".join(unknown)
                + "\nrun 'status' first, or pass --force to record them anyway"
            )
        for row in detail.get("orphan_ages", []):
            evidence[row["identity"]] = {
                "created_ms": row["created_ms"],
                "created_utc": row["created_utc"],
                "age_hours": row["age_hours"],
                "observed_at_utc": detail.get("observed_at_utc", ""),
                "source": "reconciliation_preview",
            }
    print("writing to " + str(config.state_db))
    store = _open_deployed(config)
    try:
        _record(store, identities, operator=args.operator, reason=args.reason, evidence_by_identity=evidence)
    finally:
        store.close()
    return 0


def cmd_acknowledge_current(config: BybitConfig, args: argparse.Namespace) -> int:
    detail = preview(config)
    identities = [str(item) for item in detail.get("orphaned", [])]
    if not identities:
        print("nothing to acknowledge: reconciliation reports no orphans")
        return 0
    print("orphans reported at " + str(detail.get("observed_at_utc", "")) + ":")
    evidence: dict[str, dict[str, Any]] = {}
    for row in detail.get("orphan_ages", []):
        print(
            "  {identity}  created={created}  age_hours={age}".format(
                identity=row["identity"], created=row["created_utc"] or "unknown", age=row["age_hours"]
            )
        )
        evidence[row["identity"]] = {
            "created_ms": row["created_ms"],
            "created_utc": row["created_utc"],
            "age_hours": row["age_hours"],
            "observed_at_utc": detail.get("observed_at_utc", ""),
            "source": "reconciliation_preview",
        }
    if not args.yes:
        print("\nnothing written.  re-run with --yes to acknowledge exactly these identities.")
        return 2
    print("writing to " + str(config.state_db))
    store = _open_deployed(config)
    try:
        _record(store, identities, operator=args.operator, reason=args.reason, evidence_by_identity=evidence)
    finally:
        store.close()
    return 0


def cmd_forget(config: BybitConfig, args: argparse.Namespace) -> int:
    print("writing to " + str(config.state_db))
    store = _open_deployed(config)
    try:
        for identity in args.identity:
            removed = store.forget_orphan(identity)
            print(("withdrew " if removed else "not acknowledged: ") + identity)
    finally:
        store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bybit_spot.orphans",
        description="Examine and disown strategy-prefixed exchange activity nobody owns",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="read-only: what reconciliation reports right now")
    sub.add_parser("list", help="acknowledgements recorded in the state database")

    ack = sub.add_parser("acknowledge", help="disown named identities")
    ack.add_argument("--identity", action="append", required=True, help="repeatable")
    ack.add_argument("--operator", required=True, help="who is making this statement")
    ack.add_argument("--reason", required=True, help="why this identity is known to be inert")
    ack.add_argument(
        "--force",
        action="store_true",
        help="record even if reconciliation does not currently report it",
    )

    cur = sub.add_parser(
        "acknowledge-current",
        help="disown exactly the identities reconciliation reports right now",
    )
    cur.add_argument("--operator", required=True)
    cur.add_argument("--reason", required=True)
    cur.add_argument("--yes", action="store_true", help="required to write anything")

    forget = sub.add_parser("forget", help="withdraw an acknowledgement")
    forget.add_argument("--identity", action="append", required=True, help="repeatable")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = BybitConfig.from_env()
    if args.command == "status":
        return cmd_status(config)
    if args.command == "list":
        return cmd_list(config)
    if args.command == "acknowledge":
        return cmd_acknowledge(config, args)
    if args.command == "acknowledge-current":
        return cmd_acknowledge_current(config, args)
    if args.command == "forget":
        return cmd_forget(config, args)
    raise SystemExit("unknown command: " + str(args.command))


if __name__ == "__main__":
    raise SystemExit(main())
