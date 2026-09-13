from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator, Mapping

from .models import dec


ACTIVE_ORDER_STATES = {"Created", "New", "PartiallyFilled", "Untriggered", "Triggered"}
TERMINAL_ORDER_STATES = {"Filled", "Cancelled", "Rejected", "Deactivated", "PartiallyFilledCanceled"}
#: A Spot MARKET entry protected by a native SELL tpslOrder stop only; the take
#: profit is strategy-managed (WP2 proved no combined TP+SL for held inventory).
PROTECTION_MODE_DEGRADED = "DEGRADED_SL_ONLY_NATIVE"

#: One definition of "this trade is still open", shared by ``open_trades`` and
#: ``managed_symbols`` so the maintenance loop and the universe can never
#: disagree about what the strategy still owns.
#:
#: The final clause retires settled dust.  ``DUST_BELOW_QTY_STEP`` is written
#: only after the exchange has proven there is no active entry and no live
#: protective order, and the residue is under one ``qty_step`` — which the venue
#: itself will not let anyone sell or protect.  Keeping such a row open would
#: pin its symbol in the managed universe for ever, keep the protection loop
#: polling a position that cannot exist, and make every later foreign order on
#: that symbol an unresolvable reconciliation orphan.  Nothing is forgotten:
#: ``managed_open_qty`` keeps the residue, so ``managed_inventory_rows`` and
#: ``managed_open_quantity`` still report it and a sell can never exceed it.
OPEN_TRADE_WHERE = """
                   LEFT JOIN orders o ON o.execution_id=t.execution_id
                     AND o.status IN ('Created','REST_ACK','New','PartiallyFilled','Untriggered','Triggered')
                   WHERE (CAST(t.managed_open_qty AS REAL)>0
                          OR t.reconciliation_state IN ('PENDING','AMBIGUOUS')
                          OR UPPER(t.status) IN ('CREATED','REST_ACK','AMBIGUOUS_SUBMISSION')
                          OR o.order_link_id IS NOT NULL)
                     AND NOT (t.protection_state='DUST_BELOW_QTY_STEP'
                              AND t.exit_state=''
                              AND t.reconciliation_state NOT IN ('PENDING','AMBIGUOUS')
                              AND o.order_link_id IS NULL)"""


def canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def payload_hash(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


#: Part 2 §7.  One closed name for what the strategy holds on a symbol, derived
#: from the two ledger facts the EA already consumes.  It adds no authority --
#: the booleans stay the contract -- it makes the lifecycle state readable in
#: one field instead of reconstructed from two.
MANAGED_EXPOSURE_FLAT = "FLAT"
MANAGED_EXPOSURE_ENTRY_WORKING = "ENTRY_WORKING"
MANAGED_EXPOSURE_HELD = "HELD"
MANAGED_EXPOSURE_HELD_AND_ENTRY_WORKING = "HELD_AND_ENTRY_WORKING"
MANAGED_EXPOSURE_STATES: tuple[str, ...] = (
    MANAGED_EXPOSURE_FLAT,
    MANAGED_EXPOSURE_ENTRY_WORKING,
    MANAGED_EXPOSURE_HELD,
    MANAGED_EXPOSURE_HELD_AND_ENTRY_WORKING,
)


def managed_exposure_state(has_managed_exposure: bool, has_active_entry_order: bool) -> str:
    if has_managed_exposure and has_active_entry_order:
        return MANAGED_EXPOSURE_HELD_AND_ENTRY_WORKING
    if has_managed_exposure:
        return MANAGED_EXPOSURE_HELD
    if has_active_entry_order:
        return MANAGED_EXPOSURE_ENTRY_WORKING
    return MANAGED_EXPOSURE_FLAT


class BybitStateStore:
    """Transactional identity ledger. Wallet balances are never ownership evidence."""

    def __init__(self, path: Path, *, clock_ms=lambda: int(time.time() * 1000)) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock_ms = clock_ms
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=FULL")
        self._migrate()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
            else:
                self._connection.execute("COMMIT")

    def _migrate(self) -> None:
        # sqlite3.executescript() owns its transaction boundary when the
        # connection is in autocommit mode.  Wrapping it in BEGIN/COMMIT makes
        # the implicit commit look like a lost transaction on Windows builds.
        with self._lock:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS trades (
                    execution_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL UNIQUE,
                    request_json TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    base_coin TEXT NOT NULL,
                    quote_coin TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    entry_order_link TEXT NOT NULL UNIQUE,
                    entry_order_id TEXT NOT NULL DEFAULT '',
                    tp_order_link TEXT NOT NULL,
                    sl_order_link TEXT NOT NULL,
                    tp_order_id TEXT NOT NULL DEFAULT '',
                    sl_order_id TEXT NOT NULL DEFAULT '',
                    requested_qty TEXT NOT NULL DEFAULT '0',
                    filled_qty TEXT NOT NULL DEFAULT '0',
                    average_fill_price TEXT NOT NULL DEFAULT '0',
                    managed_open_qty TEXT NOT NULL DEFAULT '0',
                    protected_qty TEXT NOT NULL DEFAULT '0',
                    total_fees_json TEXT NOT NULL DEFAULT '{}',
                    protection_mode TEXT NOT NULL,
                    protection_state TEXT NOT NULL DEFAULT 'PENDING',
                    reconciliation_state TEXT NOT NULL DEFAULT 'PENDING',
                    ambiguity_reason TEXT NOT NULL DEFAULT '',
                    created_ms INTEGER NOT NULL,
                    updated_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS orders (
                    order_link_id TEXT PRIMARY KEY,
                    execution_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    order_id TEXT NOT NULL DEFAULT '',
                    parent_order_link_id TEXT NOT NULL DEFAULT '',
                    side TEXT NOT NULL,
                    status TEXT NOT NULL,
                    qty TEXT NOT NULL DEFAULT '0',
                    cum_exec_qty TEXT NOT NULL DEFAULT '0',
                    raw_json TEXT NOT NULL,
                    updated_ms INTEGER NOT NULL,
                    FOREIGN KEY(execution_id) REFERENCES trades(execution_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS orders_order_id_unique
                ON orders(order_id) WHERE order_id <> '';
                CREATE TABLE IF NOT EXISTS executions (
                    exec_id TEXT PRIMARY KEY,
                    execution_id TEXT NOT NULL,
                    order_link_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    qty TEXT NOT NULL,
                    price TEXT NOT NULL,
                    fee TEXT NOT NULL,
                    fee_currency TEXT NOT NULL,
                    exec_time_ms INTEGER NOT NULL,
                    raw_json TEXT NOT NULL,
                    FOREIGN KEY(execution_id) REFERENCES trades(execution_id)
                );
                CREATE TABLE IF NOT EXISTS requests (
                    request_id TEXT PRIMARY KEY,
                    request_hash TEXT NOT NULL,
                    execution_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    response_json TEXT NOT NULL DEFAULT '{}',
                    updated_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS service_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_ms INTEGER NOT NULL
                );
                -- Part 2 §8.  Research and calibration only.  Nothing in this
                -- table is read by an authority path: sizing, gating and
                -- protection all read `trades`/`orders`/`executions`.  Every
                -- field carries its own classification in `field_authority`
                -- so a later reader cannot mistake a diagnostic for a fact.
                CREATE TABLE IF NOT EXISTS research_records (
                    record_id TEXT PRIMARY KEY,
                    execution_id TEXT NOT NULL DEFAULT '',
                    symbol TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    field_authority_json TEXT NOT NULL DEFAULT '{}',
                    created_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS research_records_symbol
                ON research_records(symbol, created_ms);
                CREATE INDEX IF NOT EXISTS research_records_execution
                ON research_records(execution_id);
                -- Strategy-prefixed exchange activity the operator has examined
                -- and declared not-ours.  Reconciliation stops treating exactly
                -- these identities as orphans; anything else with the strategy
                -- prefix still blocks, and an acknowledged order is demoted to
                -- foreign activity rather than adopted, so it can still block
                -- through inventory encroachment.  Acknowledgement is an
                -- explicit, attributed, auditable act: it records who did it,
                -- why, and what the exchange said about the identity.
                CREATE TABLE IF NOT EXISTS acknowledged_orphans (
                    identity TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    symbol TEXT NOT NULL DEFAULT '',
                    created_ms INTEGER NOT NULL DEFAULT 0,
                    acknowledged_ms INTEGER NOT NULL,
                    operator TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '{}'
                );
                """
            )
            existing = {
                str(row[1]) for row in self._connection.execute("PRAGMA table_info(trades)").fetchall()
            }
            # Additive, idempotent migration: a ledger written before degraded
            # protection existed keeps every row and gains neutral defaults.
            for column, ddl in (
                ("take_profit_mode", "TEXT NOT NULL DEFAULT ''"),
                ("protection_deadline_ms", "INTEGER NOT NULL DEFAULT 0"),
                ("exit_state", "TEXT NOT NULL DEFAULT ''"),
                # When held inventory last lost verified protection (0 = protected).
                ("unprotected_since_ms", "INTEGER NOT NULL DEFAULT 0"),
                # Measured gap between protection ending and the exit sell (-1 = none).
                ("unprotected_window_ms", "INTEGER NOT NULL DEFAULT -1"),
                # Part 2 §4.  The cost the plan was sized against, the cost the
                # round trip actually incurred, and the signed difference.  All
                # three are research/calibration evidence: they are written
                # after the fact and never fed back into sizing or gating,
                # which is what "no silent trading-authority mutation" means.
                ("expected_cost_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("realized_cost_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("cost_error_json", "TEXT NOT NULL DEFAULT '{}'"),
                # Mission B R5.  One approved entry may reach Bybit as several
                # child orders; these record the shape that was planned, how
                # many children actually exist, and their deterministic links.
                # 'SINGLE' is the neutral default a pre-split ledger keeps.
                ("entry_split_state", "TEXT NOT NULL DEFAULT 'SINGLE'"),
                ("entry_child_count", "INTEGER NOT NULL DEFAULT 1"),
                ("entry_child_links_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("entry_split_json", "TEXT NOT NULL DEFAULT '{}'"),
                # Weak-trade management (bybit_spot/penalty.py).  The named
                # state is a column so it can be queried; the path extremes,
                # strikes, pending action and bounded event history travel in
                # one JSON document owned by the penalty manager.
                ("penalty_state", "TEXT NOT NULL DEFAULT 'HEALTHY'"),
                ("penalty_json", "TEXT NOT NULL DEFAULT '{}'"),
                # The published closed-trade record (bybit_spot_trade_outcome_v1).
                ("outcome_json", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if column not in existing:
                    self._connection.execute(f"ALTER TABLE trades ADD COLUMN {column} {ddl}")

    def set_service_state(self, key: str, value: str) -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT INTO service_state(key,value,updated_ms) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_ms=excluded.updated_ms",
                (key, value, self.clock_ms()),
            )

    def acknowledge_orphan(
        self,
        identity: str,
        *,
        kind: str,
        operator: str,
        reason: str,
        symbol: str = "",
        created_ms: int = 0,
        evidence: Mapping[str, Any] | None = None,
    ) -> None:
        """Record that the operator examined this identity and disowned it.

        Named identities only.  There is deliberately no wildcard: a blanket
        "ignore strategy orphans" switch would silence the next real one, which
        is the failure this gate exists to catch.
        """

        identity = str(identity).strip()
        if not identity:
            raise ValueError("acknowledged_orphan_identity_empty")
        if kind not in {"order", "execution"}:
            raise ValueError("acknowledged_orphan_kind_invalid:" + str(kind))
        if not str(operator).strip() or not str(reason).strip():
            raise ValueError("acknowledged_orphan_requires_operator_and_reason")
        with self.transaction() as db:
            db.execute(
                "INSERT INTO acknowledged_orphans"
                "(identity,kind,symbol,created_ms,acknowledged_ms,operator,reason,evidence_json)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(identity) DO UPDATE SET"
                " kind=excluded.kind,symbol=excluded.symbol,created_ms=excluded.created_ms,"
                " acknowledged_ms=excluded.acknowledged_ms,operator=excluded.operator,"
                " reason=excluded.reason,evidence_json=excluded.evidence_json",
                (
                    identity,
                    kind,
                    str(symbol),
                    int(created_ms or 0),
                    self.clock_ms(),
                    str(operator),
                    str(reason),
                    json.dumps(dict(evidence or {}), sort_keys=True),
                ),
            )

    def forget_orphan(self, identity: str) -> bool:
        """Withdraw an acknowledgement; the identity blocks again at once."""

        with self.transaction() as db:
            cursor = db.execute("DELETE FROM acknowledged_orphans WHERE identity=?", (str(identity),))
        return cursor.rowcount > 0

    def acknowledged_orphan_identities(self) -> set[str]:
        with self._lock:
            rows = self._connection.execute("SELECT identity FROM acknowledged_orphans").fetchall()
        return {str(row[0]) for row in rows}

    def acknowledged_orphans(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT identity,kind,symbol,created_ms,acknowledged_ms,operator,reason,evidence_json"
                " FROM acknowledged_orphans ORDER BY acknowledged_ms"
            ).fetchall()
        return [
            {
                "identity": str(row[0]),
                "kind": str(row[1]),
                "symbol": str(row[2]),
                "created_ms": int(row[3]),
                "acknowledged_ms": int(row[4]),
                "operator": str(row[5]),
                "reason": str(row[6]),
                "evidence": json.loads(str(row[7]) or "{}"),
            }
            for row in rows
        ]

    def get_service_state(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._connection.execute("SELECT value FROM service_state WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else default

    def create_trade(
        self,
        *,
        execution_id: str,
        request_id: str,
        request: Mapping[str, Any],
        symbol: str,
        base_coin: str,
        quote_coin: str,
        order_type: str,
        entry_order_link: str,
        tp_order_link: str,
        sl_order_link: str,
        requested_qty: Decimal,
        protection_mode: str,
        take_profit_mode: str = "NATIVE_ATTACHED",
        protection_state: str = "PENDING",
        protection_deadline_ms: int = 0,
        expected_cost_json: str = "{}",
    ) -> tuple[bool, dict[str, Any]]:
        request_text = canonical_json(request)
        request_digest = hashlib.sha256(request_text.encode("utf-8")).hexdigest()
        now = self.clock_ms()
        with self.transaction() as db:
            existing = db.execute(
                "SELECT * FROM trades WHERE execution_id=? OR request_hash=?",
                (execution_id, request_digest),
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_digest:
                    raise ValueError("execution_identity_payload_mismatch")
                return False, dict(existing)
            request_row = db.execute("SELECT * FROM requests WHERE request_id=?", (request_id,)).fetchone()
            if request_row and request_row["request_hash"] != request_digest:
                raise ValueError("request_id_payload_mismatch")
            db.execute(
                """INSERT INTO trades(
                    execution_id,request_id,request_hash,request_json,symbol,base_coin,quote_coin,
                    order_type,status,entry_order_link,tp_order_link,sl_order_link,requested_qty,
                    protection_mode,take_profit_mode,protection_state,protection_deadline_ms,
                    expected_cost_json,created_ms,updated_ms
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    execution_id,
                    request_id,
                    request_digest,
                    request_text,
                    symbol,
                    base_coin,
                    quote_coin,
                    order_type,
                    "CREATED",
                    entry_order_link,
                    tp_order_link,
                    sl_order_link,
                    str(requested_qty),
                    protection_mode,
                    take_profit_mode,
                    protection_state,
                    int(protection_deadline_ms),
                    expected_cost_json,
                    now,
                    now,
                ),
            )
            db.execute(
                "INSERT OR REPLACE INTO requests(request_id,request_hash,execution_id,state,response_json,updated_ms) VALUES(?,?,?,?,?,?)",
                (request_id, request_digest, execution_id, "CREATED", "{}", now),
            )
            row = db.execute("SELECT * FROM trades WHERE execution_id=?", (execution_id,)).fetchone()
            return True, dict(row)

    def trade(self, execution_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute("SELECT * FROM trades WHERE execution_id=?", (execution_id,)).fetchone()
        return dict(row) if row else None

    def trade_for_order(self, order_link_id: str, order_id: str = "") -> dict[str, Any] | None:
        with self._lock:
            row = None
            if order_id:
                row = self._connection.execute(
                    """SELECT t.* FROM trades t JOIN orders o ON o.execution_id=t.execution_id
                       WHERE o.order_id=? LIMIT 1""",
                    (order_id,),
                ).fetchone()
            if row is None and order_link_id:
                row = self._connection.execute(
                    """SELECT t.* FROM trades t JOIN orders o ON o.execution_id=t.execution_id
                       WHERE o.order_link_id=? LIMIT 1""",
                    (order_link_id,),
                ).fetchone()
            if row is None:
                row = self._connection.execute(
                    "SELECT * FROM trades WHERE entry_order_link=? OR tp_order_link=? OR sl_order_link=? LIMIT 1",
                    (order_link_id, order_link_id, order_link_id),
                ).fetchone()
        return dict(row) if row else None

    def update_trade(self, execution_id: str, **fields: Any) -> None:
        allowed = {
            "status",
            # Rebound exactly once, by the insufficient-balance retry, to the
            # new deterministic link it creates the smaller entry under.
            "entry_order_link",
            "entry_order_id",
            "tp_order_id",
            "sl_order_id",
            "requested_qty",
            "filled_qty",
            "average_fill_price",
            "managed_open_qty",
            "protected_qty",
            "total_fees_json",
            "protection_state",
            "reconciliation_state",
            "ambiguity_reason",
            "take_profit_mode",
            "protection_deadline_ms",
            "exit_state",
            "unprotected_since_ms",
            "unprotected_window_ms",
            # Research/calibration payloads (§4, §8).  Writable like any other
            # column, but no read path in this package consults them for a
            # trading decision — see `tests/test_trade_cost_and_research.py`.
            "expected_cost_json",
            "realized_cost_json",
            "cost_error_json",
            # R5: the child-order shape of this entry (see bybit_spot/chunking.py).
            "entry_split_state",
            "entry_child_count",
            "entry_child_links_json",
            "entry_split_json",
            # A penalty cut hands an attached trade's remainder to the native
            # stop plus strategy take profit (DEGRADED_SL_ONLY_NATIVE).
            "protection_mode",
            "penalty_state",
            "penalty_json",
            "outcome_json",
        }
        invalid = set(fields) - allowed
        if invalid:
            raise ValueError("invalid_trade_update_fields:" + ",".join(sorted(invalid)))
        if not fields:
            return
        values = [str(value) if isinstance(value, Decimal) else value for value in fields.values()]
        assignments = ",".join(f"{key}=?" for key in fields)
        with self.transaction() as db:
            db.execute(
                f"UPDATE trades SET {assignments},updated_ms=? WHERE execution_id=?",
                (*values, self.clock_ms(), execution_id),
            )

    def upsert_order(self, execution_id: str, role: str, raw: Mapping[str, Any]) -> None:
        order_link = str(raw.get("orderLinkId", ""))
        order_id = str(raw.get("orderId", ""))
        if not order_link:
            raise ValueError("order_link_id_missing")
        with self.transaction() as db:
            if order_id:
                existing_identity = db.execute(
                    "SELECT order_link_id FROM orders WHERE order_id=?", (order_id,)
                ).fetchone()
                if existing_identity is not None:
                    order_link = str(existing_identity["order_link_id"])
            db.execute(
                """INSERT INTO orders(
                    order_link_id,execution_id,role,order_id,parent_order_link_id,side,status,
                    qty,cum_exec_qty,raw_json,updated_ms
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(order_link_id) DO UPDATE SET
                    role=CASE
                      WHEN orders.role='protective' AND excluded.role IN ('tp','sl') THEN excluded.role
                      ELSE orders.role END,
                    order_id=excluded.order_id,parent_order_link_id=excluded.parent_order_link_id,
                    status=excluded.status,qty=excluded.qty,cum_exec_qty=excluded.cum_exec_qty,
                    raw_json=excluded.raw_json,updated_ms=excluded.updated_ms""",
                (
                    order_link,
                    execution_id,
                    role,
                    order_id,
                    str(raw.get("parentOrderLinkId", "")),
                    str(raw.get("side", "")),
                    str(raw.get("orderStatus", "Created")),
                    str(raw.get("qty", "0")),
                    str(raw.get("cumExecQty", "0")),
                    canonical_json(raw),
                    self.clock_ms(),
                ),
            )

    def order_rows(self, execution_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM orders WHERE execution_id=? ORDER BY role,order_link_id", (execution_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def order_role(self, order_link_id: str = "", order_id: str = "") -> str:
        with self._lock:
            row = None
            if order_id:
                row = self._connection.execute(
                    "SELECT role, order_id FROM orders WHERE order_id=? LIMIT 1", (order_id,)
                ).fetchone()
            if row is None and order_link_id:
                row = self._connection.execute(
                    "SELECT role, order_id FROM orders WHERE order_link_id=? LIMIT 1", (order_link_id,)
                ).fetchone()
                if row is not None and order_id:
                    # An exchange child may reuse its parent's orderLinkId while
                    # carrying a new immutable exchange order ID.  A role
                    # resolved from a row whose order_id differs proves nothing
                    # about this new execution identity, so it stays unknown.
                    stored_order_id = str(row["order_id"])
                    if stored_order_id and stored_order_id != order_id:
                        row = None
        return str(row[0]) if row else ""

    def recorded_execution_quantity(self, order_link_id: str = "", order_id: str = "") -> Decimal:
        """Sum authoritative execution rows for one immutable order identity."""

        with self._lock:
            if order_id:
                order = self._connection.execute(
                    "SELECT order_link_id FROM orders WHERE order_id=? LIMIT 1", (order_id,)
                ).fetchone()
                if order is not None:
                    order_link_id = str(order[0])
            if not order_link_id:
                return Decimal("0")
            rows = self._connection.execute(
                "SELECT qty FROM executions WHERE order_link_id=?", (order_link_id,)
            ).fetchall()
        return sum((dec(row[0]) for row in rows), Decimal("0"))

    def record_execution(self, raw: Mapping[str, Any]) -> tuple[bool, str]:
        exec_id = str(raw.get("execId", ""))
        order_link = str(raw.get("orderLinkId", ""))
        order_id = str(raw.get("orderId", ""))
        if not exec_id:
            raise ValueError("exec_id_missing")
        trade = self.trade_for_order(order_link, order_id)
        if trade is None:
            return False, "orphan_execution"
        execution_id = str(trade["execution_id"])
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM executions WHERE exec_id=?", (exec_id,)).fetchone():
                return False, "duplicate_execution"
            order = None
            if order_id:
                order = db.execute(
                    "SELECT * FROM orders WHERE order_id=? LIMIT 1", (order_id,)
                ).fetchone()
            if order is None and order_link:
                order = db.execute(
                    "SELECT * FROM orders WHERE order_link_id=? LIMIT 1", (order_link,)
                ).fetchone()
            role = str(order["role"]) if order else "entry"
            side = str(raw.get("side", ""))
            qty = dec(raw.get("execQty"))
            price = dec(raw.get("execPrice"))
            fee = dec(raw.get("execFee"))
            fee_currency = str(raw.get("feeCurrency") or raw.get("feeCoin") or "")
            raw_extra_fees = raw.get("extraFees", [])
            if raw_extra_fees in (None, ""):
                raw_extra_fees = []
            if not isinstance(raw_extra_fees, list):
                raise ValueError("execution_extra_fees_invalid")
            extra_fees: list[tuple[str, Decimal]] = []
            for extra in raw_extra_fees:
                if not isinstance(extra, Mapping):
                    raise ValueError("execution_extra_fee_row_invalid")
                extra_coin = str(extra.get("feeCoin", ""))
                extra_amount = dec(extra.get("fee"))
                if not extra_coin or extra_amount < 0:
                    raise ValueError("execution_extra_fee_identity_invalid")
                extra_fees.append((extra_coin, extra_amount))
            if fee != 0 and not fee_currency:
                raise ValueError("execution_fee_currency_missing")
            if qty <= 0 or price <= 0:
                raise ValueError("execution_qty_or_price_invalid")
            db.execute(
                "INSERT INTO executions VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    exec_id,
                    execution_id,
                    order_link,
                    str(raw.get("side", "")),
                    str(qty),
                    str(price),
                    str(fee),
                    fee_currency,
                    int(raw.get("execTime", self.clock_ms())),
                    canonical_json(raw),
                ),
            )
            old_filled = dec(trade["filled_qty"])
            old_average = dec(trade["average_fill_price"])
            old_open = dec(trade["managed_open_qty"])
            base_coin = str(trade["base_coin"]).upper()
            base_fee = fee if fee_currency.upper() == base_coin else Decimal("0")
            base_fee += sum(
                (amount for coin, amount in extra_fees if coin.upper() == base_coin),
                Decimal("0"),
            )
            expected_side = "Buy" if role == "entry" else "Sell"
            if side != expected_side:
                db.execute(
                    "UPDATE trades SET reconciliation_state='AMBIGUOUS',ambiguity_reason='execution_side_identity_mismatch',updated_ms=? WHERE execution_id=?",
                    (self.clock_ms(), execution_id),
                )
                role = "side_mismatch"
            if role == "entry":
                acquired = qty - base_fee
                if acquired <= 0:
                    raise ValueError("entry_fee_exceeds_acquired_quantity")
                new_filled = old_filled + qty
                average = ((old_average * old_filled) + (price * qty)) / new_filled
                new_open = old_open + acquired
                status = "PARTIALLY_FILLED"
                db.execute(
                    "UPDATE trades SET filled_qty=?,average_fill_price=?,managed_open_qty=?,status=?,updated_ms=? WHERE execution_id=?",
                    (str(new_filled), str(average), str(new_open), status, self.clock_ms(), execution_id),
                )
            elif role != "side_mismatch":
                inventory_reduction = qty + base_fee
                if inventory_reduction > old_open:
                    db.execute(
                        "UPDATE trades SET managed_open_qty='0',status='OVERSELL_AMBIGUOUS',reconciliation_state='AMBIGUOUS',ambiguity_reason='exit_exceeds_managed_inventory',updated_ms=? WHERE execution_id=?",
                        (self.clock_ms(), execution_id),
                    )
                    role = "oversell"
                else:
                    new_open = old_open - inventory_reduction
                    db.execute(
                        "UPDATE trades SET managed_open_qty=?,status=?,updated_ms=? WHERE execution_id=?",
                        (str(new_open), "CLOSED" if new_open == 0 else "EXIT_PARTIAL", self.clock_ms(), execution_id),
                    )
            fee_rows = db.execute(
                "SELECT fee,fee_currency,raw_json FROM executions WHERE execution_id=?", (execution_id,)
            ).fetchall()
            totals: dict[str, Decimal] = {}
            for row in fee_rows:
                currency = str(row["fee_currency"] or "UNKNOWN")
                totals[currency] = totals.get(currency, Decimal("0")) + dec(row["fee"])
                try:
                    recorded_raw = json.loads(str(row["raw_json"]))
                except json.JSONDecodeError:
                    recorded_raw = {}
                recorded_extra = recorded_raw.get("extraFees", [])
                if isinstance(recorded_extra, list):
                    for extra in recorded_extra:
                        if not isinstance(extra, Mapping):
                            continue
                        extra_currency = str(extra.get("feeCoin") or "UNKNOWN")
                        totals[extra_currency] = totals.get(extra_currency, Decimal("0")) + dec(extra.get("fee"))
            db.execute(
                "UPDATE trades SET total_fees_json=?,updated_ms=? WHERE execution_id=?",
                (canonical_json({key: str(value) for key, value in sorted(totals.items())}), self.clock_ms(), execution_id),
            )
        return True, role

    def trade_fills(self, execution_id: str) -> list[dict[str, Any]]:
        """Every recorded fill of one trade, with the role of the order it filled.

        The role is resolved the way ``record_execution`` resolved it -- by the
        exchange order id first, then by the link -- so an attached protection
        child with an empty link is still attributed to its own order.
        """

        with self._lock:
            fills = self._connection.execute(
                """SELECT exec_id,order_link_id,side,qty,price,fee,fee_currency,exec_time_ms,raw_json
                   FROM executions WHERE execution_id=? ORDER BY exec_time_ms, exec_id""",
                (execution_id,),
            ).fetchall()
            orders = self._connection.execute(
                "SELECT order_link_id,order_id,role FROM orders WHERE execution_id=?",
                (execution_id,),
            ).fetchall()
        role_by_id = {str(row["order_id"]): str(row["role"]) for row in orders if str(row["order_id"])}
        role_by_link = {
            str(row["order_link_id"]): str(row["role"]) for row in orders if str(row["order_link_id"])
        }
        output: list[dict[str, Any]] = []
        for row in fills:
            try:
                raw = json.loads(str(row["raw_json"]))
            except json.JSONDecodeError:
                raw = {}
            if not isinstance(raw, Mapping):
                raw = {}
            order_id = str(raw.get("orderId", "") or "")
            link = str(row["order_link_id"] or "")
            role = role_by_id.get(order_id) or role_by_link.get(link) or ""
            extras = raw.get("extraFees")
            output.append(
                {
                    "exec_id": str(row["exec_id"]),
                    "order_link_id": link,
                    "order_id": order_id,
                    "role": role,
                    "side": str(row["side"]),
                    "qty": str(row["qty"]),
                    "price": str(row["price"]),
                    "fee": str(row["fee"]),
                    "fee_currency": str(row["fee_currency"]),
                    "exec_time_ms": int(row["exec_time_ms"]),
                    "extra_fees": [
                        {"fee": str(extra.get("fee", "0")), "fee_currency": str(extra.get("feeCoin", ""))}
                        for extra in extras
                        if isinstance(extra, Mapping)
                    ]
                    if isinstance(extras, list)
                    else [],
                }
            )
        return output

    def execution_exists(self, exec_id: str) -> bool:
        with self._lock:
            row = self._connection.execute(
                "SELECT 1 FROM executions WHERE exec_id=?", (exec_id,)
            ).fetchone()
        return row is not None

    def set_request_result(self, request_id: str, state: str, response: Mapping[str, Any]) -> None:
        with self.transaction() as db:
            db.execute(
                "UPDATE requests SET state=?,response_json=?,updated_ms=? WHERE request_id=?",
                (state, canonical_json(response), self.clock_ms(), request_id),
            )

    def managed_open_quantity(self, symbol: str) -> Decimal:
        with self._lock:
            rows = self._connection.execute(
                "SELECT managed_open_qty FROM trades WHERE symbol=?", (symbol,)
            ).fetchall()
        return sum((dec(row[0]) for row in rows), Decimal("0"))

    def reserved_quantity(self, symbol: str) -> Decimal:
        # OCO siblings represent one reservation, not two. Max per trade is the
        # quantity that can actually leave the strategy inventory.
        with self._lock:
            rows = self._connection.execute(
                """SELECT o.execution_id,o.role,o.qty,o.cum_exec_qty FROM orders o JOIN trades t ON t.execution_id=o.execution_id
                   WHERE t.symbol=? AND o.role IN ('tp','sl','protective','exit') AND o.status IN ('Created','REST_ACK','New','PartiallyFilled','Untriggered','Triggered')""",
                (symbol,),
            ).fetchall()
        tp_sum: dict[str, Decimal] = {}
        sl_sum: dict[str, Decimal] = {}
        paired: dict[str, Decimal] = {}
        exits: dict[str, Decimal] = {}
        for row in rows:
            identity = str(row["execution_id"])
            remaining = max(Decimal("0"), dec(row["qty"]) - dec(row["cum_exec_qty"]))
            role = str(row["role"])
            if role == "exit":
                exits[identity] = exits.get(identity, Decimal("0")) + remaining
            elif role == "tp":
                tp_sum[identity] = tp_sum.get(identity, Decimal("0")) + remaining
            elif role == "sl":
                # Degraded SL-only stops are independent quantity tranches that
                # each lock their own base, so one role is summed.
                sl_sum[identity] = sl_sum.get(identity, Decimal("0")) + remaining
            else:
                paired[identity] = max(paired.get(identity, Decimal("0")), remaining)
        # Native TP/SL siblings are one OCO reservation, so only the larger side
        # of the pair is economically reservable.
        protection: dict[str, Decimal] = {
            identity: max(
                tp_sum.get(identity, Decimal("0")),
                sl_sum.get(identity, Decimal("0")),
                paired.get(identity, Decimal("0")),
            )
            for identity in set(tp_sum) | set(sl_sum) | set(paired)
        }
        with self._lock:
            protected = self._connection.execute(
                "SELECT execution_id,protected_qty FROM trades WHERE symbol=? AND CAST(managed_open_qty AS REAL)>0",
                (symbol,),
            ).fetchall()
        for row in protected:
            identity = str(row["execution_id"])
            protection[identity] = max(protection.get(identity, Decimal("0")), dec(row["protected_qty"]))
        identities = set(protection) | set(exits)
        return sum(
            (protection.get(identity, Decimal("0")) + exits.get(identity, Decimal("0")) for identity in identities),
            Decimal("0"),
        )

    def reserved_quote_notional(self, quote_coin: str) -> Decimal:
        """Locally reserve accepted/pending BUY notional until wallet lock catches up."""

        with self._lock:
            rows = self._connection.execute(
                """SELECT o.qty,o.cum_exec_qty,o.raw_json FROM orders o
                   JOIN trades t ON t.execution_id=o.execution_id
                   WHERE t.quote_coin=? AND o.role='entry'
                   AND o.status IN ('Created','REST_ACK','New','PartiallyFilled','Untriggered','Triggered')""",
                (quote_coin.upper(),),
            ).fetchall()
        total = Decimal("0")
        for row in rows:
            try:
                raw = json.loads(str(row["raw_json"]))
            except json.JSONDecodeError:
                continue
            remaining = max(Decimal("0"), dec(row["qty"]) - dec(row["cum_exec_qty"]))
            total += remaining * dec(raw.get("price"))
        return total

    def managed_symbols(self) -> set[str]:
        with self._lock:
            rows = self._connection.execute(
                f"SELECT DISTINCT t.symbol FROM trades t{OPEN_TRADE_WHERE}"
            ).fetchall()
        return {str(row[0]) for row in rows}

    def managed_inventory_rows(self) -> list[dict[str, Any]]:
        """Return ownership records with their persisted instrument identity."""

        with self._lock:
            rows = self._connection.execute(
                """SELECT symbol,base_coin,quote_coin,managed_open_qty
                   FROM trades WHERE CAST(managed_open_qty AS REAL)>0"""
            ).fetchall()
        return [dict(row) for row in rows]

    def open_trades(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                f"SELECT DISTINCT t.* FROM trades t{OPEN_TRADE_WHERE}"
            ).fetchall()
        return [dict(row) for row in rows]

    def trades_awaiting_outcome(self, limit: int = 50) -> list[str]:
        """Finished trades whose closed-trade record has not been published.

        The candidates only; the outcome publisher re-derives "finished" from
        the same rules the cost measurement uses before it writes anything.
        """

        with self._lock:
            rows = self._connection.execute(
                """SELECT execution_id FROM trades
                   WHERE outcome_json IN ('', '{}')
                     AND (status='CLOSED' OR protection_state='DUST_BELOW_QTY_STEP')
                   ORDER BY updated_ms LIMIT ?""",
                (max(1, int(limit)),),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def trade_is_open(self, execution_id: str) -> bool:
        """``open_trades`` membership for one trade, from the same clause."""

        with self._lock:
            row = self._connection.execute(
                f"SELECT 1 FROM trades t{OPEN_TRADE_WHERE} AND t.execution_id=? LIMIT 1",
                (execution_id,),
            ).fetchone()
        return row is not None

    def protectable_trades(self, symbol: str) -> list[dict[str, Any]]:
        """Trades on ``symbol`` that could still own live exchange protection.

        Neither ``open_trades`` nor ``managed_inventory_rows`` answers this: a
        trade whose entry has filled but whose execution event has not landed
        yet holds no quantity and has no active order row, while the protection
        the exchange attached to that fill is already live.
        """

        with self._lock:
            rows = self._connection.execute(
                """SELECT * FROM trades
                   WHERE symbol=? AND UPPER(status) NOT IN ('CLOSED','CANCELLED','REJECTED')
                   ORDER BY created_ms""",
                (symbol,),
            ).fetchall()
        return [dict(row) for row in rows]

    def open_protection_obligations(self) -> list[dict[str, Any]]:
        """Trades whose native stop is not yet proven, or which are mid-exit.

        ``protection_deadline_ms`` is non-zero on a degraded trade from the
        MARKET submission until the stop is read back (or the trade proves it
        holds nothing), and is re-armed whenever protection must be
        re-established.  A protective or strategy exit is an obligation in
        every protection mode.
        """

        with self._lock:
            rows = self._connection.execute(
                """SELECT execution_id,symbol,protection_state,exit_state,protection_deadline_ms
                   FROM trades WHERE (protection_mode=? AND protection_deadline_ms>0)
                   OR exit_state<>''""",
                (PROTECTION_MODE_DEGRADED,),
            ).fetchall()
        return [dict(row) for row in rows]

    def exposure_by_symbol(self) -> dict[str, dict[str, Any]]:
        """Per-symbol strategy exposure, for the correlation filter (§2).

        Two independent facts, because they block for different reasons: held
        inventory is exposure that already exists, while a live entry order is
        exposure the strategy has already committed to and must not duplicate
        while it is still working.  Both are ledger facts — the wallet is never
        ownership evidence.
        """

        with self._lock:
            managed = self._connection.execute(
                """SELECT symbol, SUM(CAST(managed_open_qty AS REAL)) AS qty
                   FROM trades WHERE CAST(managed_open_qty AS REAL)>0 GROUP BY symbol"""
            ).fetchall()
            entries = self._connection.execute(
                """SELECT DISTINCT t.symbol FROM orders o JOIN trades t ON t.execution_id=o.execution_id
                   WHERE o.role='entry'
                   AND o.status IN ('Created','REST_ACK','New','PartiallyFilled')"""
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in managed:
            symbol = str(row["symbol"])
            out[symbol] = {
                "managed_qty": str(self.managed_open_quantity(symbol)),
                "has_managed_exposure": True,
                "has_active_entry_order": False,
            }
        for row in entries:
            symbol = str(row["symbol"])
            record = out.setdefault(
                symbol,
                {
                    "managed_qty": "0",
                    "has_managed_exposure": False,
                    "has_active_entry_order": False,
                },
            )
            record["has_active_entry_order"] = True
        return out

    def record_research(
        self,
        *,
        record_id: str,
        symbol: str,
        stage: str,
        schema_version: str,
        payload: Mapping[str, Any],
        field_authority: Mapping[str, str] | None = None,
        execution_id: str = "",
    ) -> None:
        """Append one research/calibration record (§8).

        ``field_authority`` classifies every published field as
        ``authoritative`` / ``derived`` / ``diagnostic`` / ``research_only``.
        It is stored beside the payload rather than in a doc so a consumer
        reading the row can check the classification of the exact field it is
        about to use.
        """

        with self.transaction() as db:
            db.execute(
                """INSERT INTO research_records
                   (record_id,execution_id,symbol,stage,schema_version,payload_json,
                    field_authority_json,created_ms)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(record_id) DO UPDATE SET
                     payload_json=excluded.payload_json,
                     field_authority_json=excluded.field_authority_json,
                     created_ms=excluded.created_ms""",
                (
                    record_id,
                    execution_id,
                    str(symbol).upper(),
                    stage,
                    schema_version,
                    canonical_json(dict(payload)),
                    canonical_json(dict(field_authority or {})),
                    self.clock_ms(),
                ),
            )

    def research_records(
        self, *, symbol: str = "", execution_id: str = "", limit: int = 200
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol=?")
            params.append(str(symbol).upper())
        if execution_id:
            clauses.append("execution_id=?")
            params.append(execution_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._connection.execute(
                f"SELECT * FROM research_records{where} ORDER BY created_ms DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        output: list[dict[str, Any]] = []
        for row in rows:
            record = dict(row)
            record["payload"] = json.loads(str(record.pop("payload_json")))
            record["field_authority"] = json.loads(str(record.pop("field_authority_json")))
            output.append(record)
        return output

    def block_trade(self, execution_id: str, reason: str) -> None:
        self.update_trade(
            execution_id,
            reconciliation_state="AMBIGUOUS",
            ambiguity_reason=reason,
        )

    def has_ambiguity(self) -> bool:
        with self._lock:
            row = self._connection.execute(
                "SELECT 1 FROM trades WHERE reconciliation_state='AMBIGUOUS' LIMIT 1"
            ).fetchone()
        return row is not None

    def ambiguous_trades(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT execution_id,symbol,base_coin,ambiguity_reason FROM trades"
                " WHERE reconciliation_state='AMBIGUOUS'"
            ).fetchall()
        return [dict(row) for row in rows]
