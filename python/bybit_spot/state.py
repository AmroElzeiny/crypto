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


def canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def payload_hash(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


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
                """
            )

    def set_service_state(self, key: str, value: str) -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT INTO service_state(key,value,updated_ms) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_ms=excluded.updated_ms",
                (key, value, self.clock_ms()),
            )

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
                    protection_mode,created_ms,updated_ms
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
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
            row = self._connection.execute(
                """SELECT t.* FROM trades t JOIN orders o ON o.execution_id=t.execution_id
                   WHERE o.order_link_id=? OR (?<>'' AND o.order_id=?) LIMIT 1""",
                (order_link_id, order_id, order_id),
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
            db.execute(
                """INSERT INTO orders(
                    order_link_id,execution_id,role,order_id,parent_order_link_id,side,status,
                    qty,cum_exec_qty,raw_json,updated_ms
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(order_link_id) DO UPDATE SET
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
            order = db.execute(
                "SELECT * FROM orders WHERE order_link_id=? OR (?<>'' AND order_id=?) LIMIT 1",
                (order_link, order_id, order_id),
            ).fetchone()
            role = str(order["role"]) if order else "entry"
            side = str(raw.get("side", ""))
            qty = dec(raw.get("execQty"))
            price = dec(raw.get("execPrice"))
            fee = dec(raw.get("execFee"))
            fee_currency = str(raw.get("feeCurrency") or raw.get("feeCoin") or "")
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
            base_fee = fee if fee_currency.upper() == str(trade["base_coin"]).upper() else Decimal("0")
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
                "SELECT fee,fee_currency FROM executions WHERE execution_id=?", (execution_id,)
            ).fetchall()
            totals: dict[str, Decimal] = {}
            for row in fee_rows:
                currency = str(row["fee_currency"] or "UNKNOWN")
                totals[currency] = totals.get(currency, Decimal("0")) + dec(row["fee"])
            db.execute(
                "UPDATE trades SET total_fees_json=?,updated_ms=? WHERE execution_id=?",
                (canonical_json({key: str(value) for key, value in sorted(totals.items())}), self.clock_ms(), execution_id),
            )
        return True, role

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
                """SELECT o.execution_id,o.qty FROM orders o JOIN trades t ON t.execution_id=o.execution_id
                   WHERE t.symbol=? AND o.role IN ('tp','sl','exit') AND o.status IN ('Created','New','PartiallyFilled','Untriggered','Triggered')""",
                (symbol,),
            ).fetchall()
        maxima: dict[str, Decimal] = {}
        for row in rows:
            maxima[str(row["execution_id"])] = max(maxima.get(str(row["execution_id"]), Decimal("0")), dec(row["qty"]))
        with self._lock:
            protected = self._connection.execute(
                "SELECT execution_id,protected_qty FROM trades WHERE symbol=? AND CAST(managed_open_qty AS REAL)>0",
                (symbol,),
            ).fetchall()
        for row in protected:
            identity = str(row["execution_id"])
            maxima[identity] = max(maxima.get(identity, Decimal("0")), dec(row["protected_qty"]))
        return sum(maxima.values(), Decimal("0"))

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
                """SELECT DISTINCT symbol FROM trades
                   WHERE CAST(managed_open_qty AS REAL)>0 OR status IN ('CREATED','REST_ACK','NEW','PARTIALLY_FILLED')"""
            ).fetchall()
        return {str(row[0]) for row in rows}

    def open_trades(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM trades WHERE CAST(managed_open_qty AS REAL)>0 OR status NOT IN ('CLOSED','REJECTED','CANCELLED')"
            ).fetchall()
        return [dict(row) for row in rows]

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
