"""Disowning a strategy-prefixed identity: what it may and may not do.

Startup reconciliation blocks on any ``p3``-prefixed order or execution with no
owning trade.  The operator can now clear one by *naming* it.  That is a real
reduction in a safety gate, so the properties that keep it honest are asserted
here rather than assumed:

* it is **exact**.  Acknowledging one identity must not clear a different one,
  and there is no wildcard anywhere in the mechanism.
* it is **not adoption**.  An acknowledged identity never enters the ledger, and
  a live SELL under it can still block by encroaching on managed inventory.
* it is **reversible**, and withdrawal takes effect on the next reconciliation.
* it applies to the **live event paths too**, not only the startup sweep --
  otherwise the same identity arriving over the websocket re-blocks the service
  a second after reconciliation cleared it.
* it is **attributed**: an acknowledgement with no operator or no reason is
  refused, and every recorded one carries who, why and when.
* the lookback floor stays under the operator's control and **announces** every
  reduction, because shortening it is the other way to clear an orphan and it
  weakens a different guarantee.
"""

from __future__ import annotations

import ast
import logging
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import bybit_spot
from bybit_spot.account import BybitSpotAccount
from bybit_spot.execution import BybitSpotExecutionAdapter
from bybit_spot.state import BybitStateStore

from test_bybit_spot_account_execution import (
    FakeRest,
    _fill_entry,
    instrument,
    request,
    wallet,
)

# The adapter's logger, so a log assertion names the logger it is asserting on.
EXECUTION_LOGGER = "po3.bybit"


def build(tmp_path: Path, **kwargs: Any):
    store = BybitStateStore(tmp_path / "state.sqlite", clock_ms=lambda: 1_000_000)
    account = BybitSpotAccount(store)
    account.update_wallet(wallet())
    rest = FakeRest()
    adapter = BybitSpotExecutionAdapter(
        rest,  # type: ignore[arg-type]
        store,
        account,
        {"BTCUSDT": instrument()},
        clock_ms=lambda: 1_000_000,
        **kwargs,
    )
    adapter.set_private_connected(True)
    return store, account, rest, adapter


def orphan_order(link: str = "p3probeX", order_id: str = "oid-1") -> dict[str, Any]:
    return {
        "orderId": order_id,
        "orderLinkId": link,
        "symbol": "BTCUSDT",
        "side": "Buy",
        "orderStatus": "Filled",
        "qty": "0.01",
        "cumExecQty": "0.01",
        "price": "100",
        "createdTime": "900000",
    }


def orphan_execution(exec_id: str = "x-1", link: str = "p3probeX") -> dict[str, Any]:
    return {
        "execId": exec_id,
        "orderId": "oid-1",
        "orderLinkId": link,
        "symbol": "BTCUSDT",
        "side": "Buy",
        "execQty": "0.01",
        "execPrice": "100",
        "execFee": "0",
        "feeCurrency": "USDT",
        "execTime": "900000",
    }


# --------------------------------------------------------------------------
# the gate still closes on anything that was not examined
# --------------------------------------------------------------------------


def test_an_unacknowledged_strategy_orphan_still_blocks(tmp_path: Path) -> None:
    store, _account, rest, adapter = build(tmp_path)
    rest.history.append(orphan_order())
    result = adapter.reconcile()
    store.close()
    assert result["complete"] is False
    assert result["reason"] == "orphan_orders"
    assert result["orphaned"] == ["p3probeX"]


def test_acknowledging_one_identity_does_not_clear_a_different_one(tmp_path: Path) -> None:
    """The exactness property: this is the failure the gate exists to catch."""

    store, _account, rest, adapter = build(tmp_path)
    rest.history.append(orphan_order("p3probeKnown", "oid-known"))
    rest.history.append(orphan_order("p3probeNew", "oid-new"))
    store.acknowledge_orphan(
        "p3probeKnown", kind="order", operator="tester", reason="finished probe"
    )
    result = adapter.reconcile()
    store.close()
    assert result["complete"] is False
    assert result["orphaned"] == ["p3probeNew"]
    assert result["acknowledged"] == ["p3probeKnown"]


def test_there_is_no_wildcard_acknowledgement(tmp_path: Path) -> None:
    """A prefix, a glob or an empty identity must not disown a family."""

    store = BybitStateStore(tmp_path / "state.sqlite")
    store.acknowledge_orphan("p3*", kind="order", operator="tester", reason="attempted wildcard")
    store.acknowledge_orphan("p3", kind="order", operator="tester", reason="attempted prefix")
    identities = store.acknowledged_orphan_identities()
    store.close()
    # They are stored as the literal strings they are: no exchange identity of
    # the form p3probeX is matched by either.
    assert "p3probeX" not in identities
    assert identities == {"p3*", "p3"}


def test_a_prefix_of_an_identity_does_not_disown_it(tmp_path: Path) -> None:
    """Matching must be equality.

    Prefix matching would turn one acknowledgement into a family permission:
    disowning ``p3probe`` would silently disown every future ``p3probeN``, which
    is exactly the blanket switch this mechanism refuses to provide.
    """

    store, _account, rest, adapter = build(tmp_path)
    rest.history.append(orphan_order("p3probeX", "oid-1"))
    store.acknowledge_orphan("p3probe", kind="order", operator="tester", reason="prefix attempt")
    store.acknowledge_orphan("p3", kind="order", operator="tester", reason="shorter prefix")
    result = adapter.reconcile()
    store.close()
    assert result["complete"] is False
    assert result["orphaned"] == ["p3probeX"]
    assert result["acknowledged"] == []


def test_an_empty_identity_is_refused(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite")
    with pytest.raises(ValueError, match="acknowledged_orphan_identity_empty"):
        store.acknowledge_orphan("   ", kind="order", operator="tester", reason="why")
    store.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"operator": "", "reason": "why"},
        {"operator": "tester", "reason": ""},
        {"operator": "   ", "reason": "   "},
    ],
)
def test_an_unattributed_acknowledgement_is_refused(tmp_path: Path, kwargs: dict[str, str]) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite")
    with pytest.raises(ValueError, match="acknowledged_orphan_requires_operator_and_reason"):
        store.acknowledge_orphan("p3probeX", kind="order", **kwargs)
    store.close()


def test_an_invalid_kind_is_refused(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite")
    with pytest.raises(ValueError, match="acknowledged_orphan_kind_invalid"):
        store.acknowledge_orphan("p3probeX", kind="anything", operator="t", reason="r")
    store.close()


# --------------------------------------------------------------------------
# what an acknowledgement does, and what it refuses to do
# --------------------------------------------------------------------------


def test_an_acknowledged_order_clears_the_gate_and_is_recorded_as_foreign(tmp_path: Path) -> None:
    store, _account, rest, adapter = build(tmp_path)
    rest.history.append(orphan_order())
    store.acknowledge_orphan(
        "p3probeX", kind="order", operator="tester", reason="probe from the retry test"
    )
    result = adapter.reconcile()
    store.close()
    assert result["complete"] is True
    assert result["reason"] == ""
    assert result["acknowledged"] == ["p3probeX"]
    # Demoted, not adopted: it is counted as foreign activity.
    assert result["foreign_activity"]["orders"] == 1
    assert result["foreign_activity"]["acknowledged_orphans"] == 1


def test_an_acknowledged_identity_is_never_taken_into_the_ledger(tmp_path: Path) -> None:
    """Disowning says 'not ours'.  Adopting would say the opposite."""

    store, _account, rest, adapter = build(tmp_path)
    rest.history.append(orphan_order())
    rest.exec_rows.append(orphan_execution())
    store.acknowledge_orphan("p3probeX", kind="order", operator="tester", reason="probe")
    store.acknowledge_orphan("execution:x-1", kind="execution", operator="tester", reason="probe")
    result = adapter.reconcile()
    assert result["complete"] is True
    assert store.open_trades() == []
    assert store.execution_exists("x-1") is False
    assert store.managed_open_quantity("BTCUSDT") == Decimal("0")
    store.close()


def test_an_acknowledged_execution_clears_the_gate(tmp_path: Path) -> None:
    store, _account, rest, adapter = build(tmp_path)
    rest.exec_rows.append(orphan_execution())
    unacknowledged = adapter.reconcile()
    assert unacknowledged["orphaned"] == ["execution:x-1"]
    store.acknowledge_orphan(
        "execution:x-1", kind="execution", operator="tester", reason="probe fill"
    )
    result = adapter.reconcile()
    store.close()
    assert result["complete"] is True
    assert result["acknowledged"] == ["execution:x-1"]
    assert result["foreign_activity"]["executions"] == 1


def test_an_acknowledged_live_sell_can_still_block_by_encroachment(tmp_path: Path) -> None:
    """Acknowledgement is not a licence to let inventory be sold from under us.

    The identity stops being an *orphan*; it does not stop being an open SELL
    that locks base the strategy is holding.  A wallet that cannot cover the
    managed quantity once that lock is honoured still blocks.
    """

    store, _account, rest, adapter = build(tmp_path)
    assert adapter.reconcile()["complete"] is True
    response = adapter.submit_approved_plan(request())
    _fill_entry(rest, adapter, response, "0.2", "known-entry")
    assert adapter.reconcile()["complete"] is True
    # 2 BTC in the wallet, 0.1999 owned: a SELL locking 1.9 leaves 0.1, so
    # honouring it would sell inventory the strategy owns.  It carries the
    # strategy prefix and has been acknowledged, so it is not an orphan.
    rest.orders.append(
        {
            "orderId": "oid-sell",
            "orderLinkId": "p3probeSell",
            "symbol": "BTCUSDT",
            "side": "Sell",
            "orderType": "Limit",
            "orderStatus": "New",
            "qty": "1.9",
            "cumExecQty": "0",
            "price": "150",
            "createdTime": "900000",
        }
    )
    store.acknowledge_orphan(
        "p3probeSell", kind="order", operator="tester", reason="manual sell, examined"
    )
    result = adapter.reconcile()
    store.close()
    assert result["complete"] is False
    assert "foreign_inventory_encroachment" in result["reason"]
    assert result["encroachment"] == ["BTC"]
    # It was still skipped as an orphan -- the block comes from encroachment.
    assert result["acknowledged"] == ["p3probeSell"]


def test_withdrawing_an_acknowledgement_re_blocks_on_the_next_pass(tmp_path: Path) -> None:
    store, _account, rest, adapter = build(tmp_path)
    rest.history.append(orphan_order())
    store.acknowledge_orphan("p3probeX", kind="order", operator="tester", reason="probe")
    assert adapter.reconcile()["complete"] is True
    assert store.forget_orphan("p3probeX") is True
    result = adapter.reconcile()
    store.close()
    assert result["complete"] is False
    assert result["orphaned"] == ["p3probeX"]


def test_forgetting_an_unknown_identity_reports_that_it_was_not_acknowledged(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite")
    assert store.forget_orphan("p3neverSeen") is False
    store.close()


def test_every_acknowledgement_records_who_why_and_when(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite", clock_ms=lambda: 1_700_000_000_000)
    store.acknowledge_orphan(
        "p3probeX",
        kind="order",
        operator="amro",
        reason="probe left by the WP2 retry test",
        symbol="BTCUSDT",
        created_ms=900_000,
        evidence={"age_hours": 3.4, "source": "reconciliation_preview"},
    )
    rows = store.acknowledged_orphans()
    store.close()
    assert len(rows) == 1
    row = rows[0]
    assert row["identity"] == "p3probeX"
    assert row["kind"] == "order"
    assert row["operator"] == "amro"
    assert row["reason"] == "probe left by the WP2 retry test"
    assert row["symbol"] == "BTCUSDT"
    assert row["created_ms"] == 900_000
    assert row["acknowledged_ms"] == 1_700_000_000_000
    assert row["evidence"]["source"] == "reconciliation_preview"


def test_re_acknowledging_updates_the_attribution_instead_of_duplicating(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "state.sqlite")
    store.acknowledge_orphan("p3probeX", kind="order", operator="first", reason="one")
    store.acknowledge_orphan("p3probeX", kind="order", operator="second", reason="two")
    rows = store.acknowledged_orphans()
    store.close()
    assert len(rows) == 1
    assert rows[0]["operator"] == "second"
    assert rows[0]["reason"] == "two"


def test_the_acknowledgement_is_announced_in_the_log(tmp_path: Path, caplog) -> None:
    store, _account, rest, adapter = build(tmp_path)
    rest.history.append(orphan_order())
    store.acknowledge_orphan("p3probeX", kind="order", operator="tester", reason="probe")
    with caplog.at_level(logging.WARNING, logger=EXECUTION_LOGGER):
        adapter.reconcile()
    store.close()
    assert any(
        "bybit_acknowledged_orphans_skipped" in record.message and "p3probeX" in record.getMessage()
        for record in caplog.records
    )


# --------------------------------------------------------------------------
# the live event paths honour the same decision
# --------------------------------------------------------------------------


def test_a_live_order_event_for_an_acknowledged_identity_does_not_re_block(tmp_path: Path) -> None:
    """Otherwise the websocket re-poisons the service a second later."""

    store, _account, _rest, adapter = build(tmp_path)
    store.acknowledge_orphan("p3probeX", kind="order", operator="tester", reason="probe")
    adapter.reconciliation_complete = True
    assert adapter.on_order(orphan_order()) is False
    store.close()
    assert adapter.reconciliation_complete is True
    assert adapter.reconciliation_reason != "identity_bound_orphan_order"


def test_a_live_order_event_for_an_unacknowledged_identity_still_blocks(tmp_path: Path) -> None:
    store, _account, _rest, adapter = build(tmp_path)
    adapter.reconciliation_complete = True
    assert adapter.on_order(orphan_order("p3probeOther", "oid-other")) is False
    store.close()
    assert adapter.reconciliation_complete is False
    assert adapter.reconciliation_reason == "identity_bound_orphan_order"


def test_a_live_execution_event_for_an_acknowledged_identity_does_not_re_block(tmp_path: Path) -> None:
    store, _account, _rest, adapter = build(tmp_path)
    store.acknowledge_orphan("execution:x-1", kind="execution", operator="tester", reason="probe")
    adapter.reconciliation_complete = True
    assert adapter.on_execution(orphan_execution()) is False
    store.close()
    assert adapter.reconciliation_complete is True
    assert adapter.reconciliation_reason != "unbound_strategy_execution"


def test_a_live_execution_event_for_an_unacknowledged_identity_still_blocks(tmp_path: Path) -> None:
    store, _account, _rest, adapter = build(tmp_path)
    adapter.reconciliation_complete = True
    assert adapter.on_execution(orphan_execution("x-2")) is False
    store.close()
    assert adapter.reconciliation_complete is False
    assert adapter.reconciliation_reason == "unbound_strategy_execution"


def test_an_unreadable_acknowledgement_store_closes_the_gate(tmp_path: Path) -> None:
    """The lookup fails closed: an unreadable permission is not a permission."""

    store, _account, _rest, adapter = build(tmp_path)

    class Broken:
        def acknowledged_orphan_identities(self):
            raise sqlite_error()

    def sqlite_error() -> Exception:
        return RuntimeError("database is locked")

    adapter.store = Broken()  # type: ignore[assignment]
    assert adapter._orphan_acknowledged("p3probeX") is False
    adapter.store = store
    store.close()


# --------------------------------------------------------------------------
# the lookback floor: the other way to clear an orphan
# --------------------------------------------------------------------------


def test_the_lookback_floor_defaults_to_twenty_four_hours(tmp_path: Path) -> None:
    store, _account, _rest, adapter = build(tmp_path)
    store.close()
    assert adapter.reconcile_min_lookback_ms == 86_400_000
    assert adapter.reconcile_min_lookback_ms == adapter.RECONCILE_MIN_LOOKBACK_MS


def test_a_configured_floor_moves_the_history_window(tmp_path: Path) -> None:
    store, _account, rest, adapter = build(tmp_path, reconcile_min_lookback_ms=3_600_000)
    adapter.reconcile()
    windows = dict(rest.history_windows)
    store.close()
    assert adapter.reconcile_min_lookback_ms == 3_600_000
    assert windows["order_history"] == 1_000_000 - 3_600_000
    assert windows["executions"] == 1_000_000 - 3_600_000


def test_shortening_the_floor_is_announced_with_its_consequence(tmp_path: Path, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=EXECUTION_LOGGER):
        store, _account, _rest, _adapter = build(tmp_path, reconcile_min_lookback_ms=3_600_000)
    store.close()
    messages = [record.getMessage() for record in caplog.records]
    assert any("bybit_reconcile_lookback_below_default" in message for message in messages)
    assert any("place_it_again" in message for message in messages)


def test_the_floor_is_clamped_to_a_window_that_can_still_contain_a_pre_crash_order(
    tmp_path: Path, caplog
) -> None:
    with caplog.at_level(logging.WARNING, logger=EXECUTION_LOGGER):
        store, _account, _rest, adapter = build(tmp_path, reconcile_min_lookback_ms=0)
    store.close()
    assert adapter.reconcile_min_lookback_ms == 60_000
    assert any("bybit_reconcile_lookback_clamped" in r.getMessage() for r in caplog.records)


def test_the_floor_cannot_exceed_the_exchange_history_limit(tmp_path: Path) -> None:
    store, _account, _rest, adapter = build(tmp_path, reconcile_min_lookback_ms=30 * 86_400_000)
    store.close()
    assert adapter.reconcile_min_lookback_ms == adapter.RECONCILE_MAX_LOOKBACK_MS


def test_an_open_trade_still_widens_the_window_beyond_the_floor(tmp_path: Path) -> None:
    """The floor is a minimum, never a maximum: an older open trade wins."""

    old_ms = 1_000_000 - 20 * 3_600_000
    store = BybitStateStore(tmp_path / "state.sqlite", clock_ms=lambda: old_ms)
    account = BybitSpotAccount(store)
    account.update_wallet(wallet())
    rest = FakeRest()
    adapter = BybitSpotExecutionAdapter(
        rest,  # type: ignore[arg-type]
        store,
        account,
        {"BTCUSDT": instrument()},
        clock_ms=lambda: old_ms,
        reconcile_min_lookback_ms=3_600_000,
    )
    adapter.set_private_connected(True)
    assert adapter.reconcile()["complete"] is True
    adapter.submit_approved_plan(request())
    assert store.open_trades(), "the trade must be open for the window to widen"
    start = adapter._reconcile_history_start_ms(1_000_000)
    store.close()
    assert start == old_ms - 60_000


# --------------------------------------------------------------------------
# R5 (run 20260912T233722Z-ca076524): deleting an acknowledged orphan is an
# operator act only.  Acknowledgement rows vanished from the DEPLOYED state
# DB exactly once, and the only DELETE in the code base is the CLI-backed
# forget path.  These tests make that impossible to reach accidentally: they
# pin forget_orphan as the single DELETE site, cmd_forget as its single
# production caller, the test suite as unable to import either forget entry
# point, and the environment isolation that keeps a bare from_env() away from
# the deployed bus/state paths.
# --------------------------------------------------------------------------

PRODUCTION_PACKAGE = Path(bybit_spot.__file__).resolve().parent
TESTS_DIR = Path(__file__).resolve().parent


def _string_constants_under(stmt: ast.AST):
    for sub in ast.walk(stmt):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            yield sub.value
        elif isinstance(sub, ast.JoinedStr):  # f-string: join its literal parts
            yield "".join(
                str(value.value) for value in sub.values if isinstance(value, ast.Constant)
            )


def _non_function_statements(statements: list[ast.stmt]) -> list[ast.stmt]:
    return [
        statement
        for statement in statements
        if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _module_statements(tree: ast.AST) -> list[ast.stmt]:
    """Module-level statements, descending into class bodies but not into any
    function body (those are scanned under their own function name)."""

    found: list[ast.stmt] = []
    for statement in tree.body:
        if isinstance(statement, ast.ClassDef):
            found.extend(_non_function_statements(statement.body))
        elif not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append(statement)
    return found


def acknowledged_orphan_deletes(package: Path) -> list[dict[str, Any]]:
    """Every DELETE targeting acknowledged_orphans under *package*, located at
    the function that lexically encloses it (``None`` = module/class level)."""

    found: list[dict[str, Any]] = []
    for module in sorted(package.glob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8-sig"))
        scopes: list[tuple[str | None, list[ast.stmt]]] = [(None, _module_statements(tree))]
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scopes.append((node.name, _non_function_statements(node.body)))
        for function_name, statements in scopes:
            for statement in statements:
                for text in _string_constants_under(statement):
                    lowered = text.lower()
                    if "delete" in lowered and "acknowledged_orphans" in lowered:
                        found.append(
                            {"file": module.name, "function": function_name, "sql": text}
                        )
    return found


def _enclosing_function(tree: ast.AST, node: ast.AST) -> str | None:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    current: ast.AST | None = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
        current = parents.get(current)
    return None


def forget_orphan_callers(package: Path) -> list[dict[str, Any]]:
    """Every ``<anything>.forget_orphan(...)`` call site under *package*."""

    callers: list[dict[str, Any]] = []
    for module in sorted(package.glob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "forget_orphan"
            ):
                callers.append({"file": module.name, "function": _enclosing_function(tree, node)})
    return callers


def forget_entry_point_offenders(tests_dir: Path) -> list[str]:
    """Any test module importing ``bybit_spot.orphans``'s main/cmd_forget or
    attribute-reaching them is a violation."""

    offenders: list[str] = []
    for module in sorted(tests_dir.glob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                "bybit_spot.orphans"
            ):
                for alias in node.names:
                    if alias.name in {"main", "cmd_forget"}:
                        offenders.append(f"{module.name}: from {node.module} import {alias.name}")
            elif isinstance(node, ast.Attribute) and node.attr in {"main", "cmd_forget"}:
                base = node.value
                base_name = (
                    base.id if isinstance(base, ast.Name)
                    else base.attr if isinstance(base, ast.Attribute)
                    else None
                )
                if base_name is not None and "orphans" in str(base_name):
                    offenders.append(f"{module.name}: reaches {base_name}.{node.attr}")
    return offenders


def test_the_only_delete_on_acknowledged_orphans_is_forget_orphan() -> None:
    deletes = acknowledged_orphan_deletes(PRODUCTION_PACKAGE)
    assert deletes == [
        {
            "file": "state.py",
            "function": "forget_orphan",
            "sql": "DELETE FROM acknowledged_orphans WHERE identity=?",
        }
    ], (
        "acknowledgement withdrawal must stay a single, parameter-bound, "
        "identity-exact DELETE in forget_orphan; any other DELETE on the table "
        "is the un-attributed row loss R5 investigated"
    )


def test_the_only_production_caller_of_forget_orphan_is_the_operator_cli() -> None:
    callers = forget_orphan_callers(PRODUCTION_PACKAGE)
    assert callers == [{"file": "orphans.py", "function": "cmd_forget"}], (
        "forget_orphan is operator-CLI-only; a second caller turns "
        "acknowledgement loss into a reachable program path"
    )


def test_no_test_module_reaches_the_forget_entry_point() -> None:
    offenders = forget_entry_point_offenders(TESTS_DIR)
    assert offenders == [], f"tests must never be able to run forget: {offenders}"


def test_a_bare_from_env_cannot_name_the_deployed_bus_or_state_db() -> None:
    """The conftest isolation layer is what makes the sentence above true even
    for an accidental ``BybitConfig.from_env()``; if the fixture regressed, the
    deployed paths (they contain ``MetaQuotes``) would resolve again."""

    import bybit_spot.config as bybit_config

    assert bybit_config.load_dotenv is not None  # the real function exists to be patched
    cfg = bybit_config.BybitConfig.from_env(load_file=False)
    isolated = Path(os.environ["COMMON_FILES_DIR"])
    assert str(cfg.bus_root).startswith(str(isolated))
    assert str(cfg.state_db).startswith(str(isolated))
    assert "MetaQuotes" not in str(cfg.bus_root)
    assert "MetaQuotes" not in str(cfg.state_db)
    assert "MetaQuotes" not in str(os.environ.get("BYBIT_STATE_DB", ""))

