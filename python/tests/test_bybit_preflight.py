"""The readiness check must be incapable of changing anything it inspects.

The preflight exists to be run against a funded demo account before trading, so
its safety properties are the point of the tool, not a detail of it:

* no order is ever sent, even by a production code path that decides to send;
* the deployed state database is never written, including by ``reconcile()``,
  which blocks trades and records ambiguity as part of doing its job;
* the bus is never created or modified;
* no credential value appears in the report.

The verdict rules are tested too: ``private_websocket_not_connected`` is the
preflight's own doing and must not read as "the account is blocked", while a
real orphan must, with the time it stops being one.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from bybit_spot import preflight
from bybit_spot.config import BybitConfig, BybitEnvironment
from bybit_spot.state import BybitStateStore

from test_bybit_spot_account_execution import FakeRest, instrument, wallet


def demo_config(**overrides: Any) -> BybitConfig:
    env = {
        "BYBIT_ENV": "demo",
        "EXECUTION_VENUE": "BYBIT",
        "BYBIT_API_KEY": "k" * 18,
        "BYBIT_API_SECRET": "s" * 36,
        **{key: str(value) for key, value in overrides.items()},
    }
    return BybitConfig.from_env(env, load_file=False)


# --------------------------------------------------------------------------
# no mutation is reachable
# --------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["place_spot_order", "amend_spot_order", "cancel_spot_order"])
def test_the_preflight_rest_client_refuses_every_mutating_entry_point(method: str) -> None:
    rest = preflight.ReadOnlyRest(base_url=preflight.ALLOWED_REST_URLS[0], api_key="", api_secret="")
    with pytest.raises(preflight.MutationRefused):
        getattr(rest, method)({"category": "spot", "symbol": "BTCUSDT", "orderLinkId": "p3x"})


def test_every_mutating_rest_method_is_overridden_by_the_read_only_client() -> None:
    """A new mutating endpoint on the client must not silently become reachable."""

    from bybit_spot.rest import BybitRestClient

    mutating = {
        name
        for name in dir(BybitRestClient)
        if name.endswith("_spot_order") or name.startswith(("place", "amend", "cancel", "submit"))
    }
    assert mutating, "no mutating rest methods found -- the guard would be vacuous"
    for name in mutating:
        assert name in vars(preflight.ReadOnlyRest), f"{name} is not refused by ReadOnlyRest"


def test_a_reconciliation_that_tries_to_submit_is_reported_not_performed(tmp_path: Path) -> None:
    """A mutation attempt becomes a failed check, never an order."""

    store = BybitStateStore(tmp_path / "s.sqlite3")
    rest = preflight.ReadOnlyRest(base_url=preflight.ALLOWED_REST_URLS[0], api_key="", api_secret="")

    class Exploding(preflight.ReadOnlyRest):
        def wallet_balance(self) -> dict[str, Any]:
            return wallet()

        def open_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def order_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            return []

        def executions(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.place_spot_order({"orderLinkId": "p3escape"})
            return []

    exploding = Exploding(base_url=rest.base_url, api_key="", api_secret="")
    check = preflight.check_reconciliation(
        exploding, store, demo_config(), {"BTCUSDT": instrument()}
    )
    store.close()
    assert check.ok is False
    assert "preflight_refused_mutation:place:p3escape" in check.detail["mutation_attempted"]


# --------------------------------------------------------------------------
# nothing under inspection is written
# --------------------------------------------------------------------------


def test_the_state_database_is_copied_so_checks_cannot_write_the_deployed_one(tmp_path: Path) -> None:
    source = tmp_path / "deployed" / "bybit_spot.sqlite3"
    original = BybitStateStore(source)
    original.close()
    before = source.read_bytes()
    (source.with_name(source.name + "-wal")).write_bytes(b"wal-bytes")

    copy = preflight.copy_state_db(source, tmp_path / "scratch")
    assert copy != source
    assert copy.parent == tmp_path / "scratch"
    # The write-ahead log travels with the database: without it a copy can be
    # missing committed rows that the deployed service can see.
    assert (tmp_path / "scratch" / "bybit_spot.sqlite3-wal").read_bytes() == b"wal-bytes"

    connection = sqlite3.connect(copy)
    connection.execute("CREATE TABLE preflight_probe(x)")
    connection.commit()
    connection.close()

    assert source.read_bytes() == before, "the deployed database was modified"
    assert not (source.parent / "preflight_probe").exists()


def test_the_bus_check_creates_nothing(tmp_path: Path) -> None:
    root = tmp_path / "PO3_AI_BUS"
    config = demo_config(BYBIT_BUS_ROOT=str(root))
    check = preflight.check_bus(config)
    assert not root.exists(), "the preflight created bus directories"
    assert check.detail["missing_or_unwritable"], "a missing bus should be reported"
    # Directories the service creates on startup are reported, not blocking.
    assert check.ok is True


def test_an_existing_bus_is_reported_writable(tmp_path: Path) -> None:
    from bybit_spot.service import BybitBus

    root = tmp_path / "bus"
    BybitBus(root).ensure()
    check = preflight.check_bus(demo_config(BYBIT_BUS_ROOT=str(root)))
    assert check.ok is True
    assert check.detail["missing_or_unwritable"] == []
    assert all(entry["writable"] for entry in check.detail["directories"].values())
    assert check.detail["pending_execution_requests"] == []


# --------------------------------------------------------------------------
# no credential value is reported
# --------------------------------------------------------------------------


def test_the_report_never_carries_a_credential_value() -> None:
    secret = "s" * 36
    key = "k" * 18
    check = preflight.check_configuration(demo_config())
    blob = json.dumps(check.as_dict())
    assert secret not in blob and key not in blob
    assert check.detail["api_key_set"] is True
    assert check.detail["api_secret_set"] is True


def test_a_configuration_without_credentials_is_not_ready_and_opens_no_session() -> None:
    import dataclasses

    # ``from_env`` refuses to build a Bybit config without credentials, so the
    # unusable case is constructed directly rather than through the loader.
    config = dataclasses.replace(demo_config(), api_key="", api_secret="")
    report = preflight.run(config)
    assert report["verdict"] == "not_ready"
    assert [check["name"] for check in report["checks"]] == ["runtime_dependencies", "configuration"]
    assert "configuration" in report["blocking"]


def test_a_mainnet_configuration_is_refused_before_any_private_call() -> None:
    config = demo_config(BYBIT_ENV="mainnet", BYBIT_ALLOW_MAINNET="true")
    assert config.environment is BybitEnvironment.MAINNET
    check = preflight.check_configuration(config)
    assert check.ok is False
    assert check.detail["rest_url_allowed"] is False
    report = preflight.run(config)
    assert report["verdict"] == "not_ready"
    assert len(report["checks"]) == 2, "a refused configuration must stop before private calls"


# --------------------------------------------------------------------------
# the verdict rules
# --------------------------------------------------------------------------


def test_the_private_stream_being_closed_is_not_a_blocking_reason(tmp_path: Path) -> None:
    """The preflight opens no websocket; only the service does."""

    store = BybitStateStore(tmp_path / "s.sqlite3")
    rest = _reconciling_rest()
    check = preflight.check_reconciliation(rest, store, demo_config(), {"BTCUSDT": instrument()})
    store.close()
    assert check.detail["reason"] == "private_websocket_not_connected"
    assert check.detail["blocking_reason"] == ""
    assert check.detail["trading_gate"] == "open"
    assert check.ok is True


def test_a_strategy_orphan_blocks_and_is_dated_to_the_hour_it_stops_blocking(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "s.sqlite3")
    rest = _reconciling_rest()
    created = rest.clock_ms() - 3_600_000  # one hour old
    rest.history.append(
        {
            "symbol": "BTCUSDT",
            "orderId": "o-1",
            "orderLinkId": "p3orphan1",
            "orderStatus": "Cancelled",
            "createdTime": str(created),
            "qty": "0.001",
            "cumExecQty": "0",
        }
    )
    check = preflight.check_reconciliation(rest, store, demo_config(), {"BTCUSDT": instrument()})
    store.close()
    assert check.ok is False
    assert check.detail["blocking_reason"] == "orphan_orders"
    assert check.detail["orphaned"] == ["p3orphan1"]
    assert check.detail["trading_gate"] == "closed"
    assert check.detail["orphan_ages"][0]["created_ms"] == created
    assert check.detail["orphan_ages"][0]["age_hours"] == pytest.approx(1.0, abs=0.01)
    assert check.detail["orphans_leave_lookback_ms"] == created + 86_400_000
    assert check.detail["orphans_leave_lookback_utc"].endswith("Z")


def test_an_orphan_execution_is_dated_too_so_the_clear_time_is_not_promised_early(
    tmp_path: Path,
) -> None:
    """The newest orphan sets the clear time, whether it is an order or a fill."""

    store = BybitStateStore(tmp_path / "s.sqlite3")
    rest = _reconciling_rest()
    now = rest.clock_ms()
    rest.history.append(
        {
            "symbol": "BTCUSDT",
            "orderId": "o-1",
            "orderLinkId": "p3orphan1",
            "orderStatus": "Filled",
            "createdTime": str(now - 7_200_000),  # two hours old
            "qty": "0.001",
            "cumExecQty": "0.001",
        }
    )
    rest.exec_rows.append(
        {
            "symbol": "BTCUSDT",
            "execId": "e-9",
            "orderId": "o-9",
            "orderLinkId": "p3orphan2",
            "execQty": "0.001",
            "execPrice": "100",
            "execTime": str(now - 600_000),  # ten minutes old: the newest orphan
            "side": "Buy",
        }
    )
    check = preflight.check_reconciliation(rest, store, demo_config(), {"BTCUSDT": instrument()})
    store.close()
    assert check.ok is False
    ages = {row["identity"]: row for row in check.detail["orphan_ages"]}
    assert "execution:e-9" in ages, check.detail["orphaned"]
    assert ages["execution:e-9"]["created_ms"] == now - 600_000
    # The fill is newer than the order, so it -- not the order -- sets the time.
    assert check.detail["orphans_leave_lookback_ms"] == (now - 600_000) + 86_400_000


def test_a_foreign_order_does_not_block(tmp_path: Path) -> None:
    """Only strategy-prefixed identities are ours to account for."""

    store = BybitStateStore(tmp_path / "s.sqlite3")
    rest = _reconciling_rest()
    rest.history.append(
        {
            "symbol": "ETHUSDT",
            "orderId": "o-2",
            "orderLinkId": "manual-click-1",
            "orderStatus": "Filled",
            "createdTime": str(rest.clock_ms() - 7_200_000),
            "qty": "1",
            "cumExecQty": "1",
        }
    )
    check = preflight.check_reconciliation(rest, store, demo_config(), {"BTCUSDT": instrument()})
    store.close()
    assert check.detail["orphaned"] == []
    assert check.detail["blocking_reason"] == ""
    assert check.detail["foreign_activity"]["orders"] == 1


def test_the_preview_uses_the_same_lookback_the_service_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bybit_spot.execution import BybitSpotExecutionAdapter

    # A clock that moves on every read.  Against the wall clock an unfrozen
    # preview only *sometimes* prints a different window than it read, so the
    # defect would reproduce by luck; here it is deterministic.
    ticks = iter(range(10_000))
    base = time.time()
    monkeypatch.setattr(time, "time", lambda: base + next(ticks))

    store = BybitStateStore(tmp_path / "s.sqlite3")
    rest = _reconciling_rest()
    check = preflight.check_reconciliation(rest, store, demo_config(), {"BTCUSDT": instrument()})
    store.close()
    assert check.detail["lookback_hours"] == pytest.approx(
        BybitSpotExecutionAdapter.RECONCILE_MIN_LOOKBACK_MS / 3_600_000, abs=0.01
    )
    # The preview is a snapshot: the window it prints must be the exact window
    # its own reconciliation read, not one recomputed a few milliseconds later.
    windows = [start for endpoint, start in rest.history_windows if start is not None]
    assert windows and all(start == check.detail["lookback_start_ms"] for start in windows)
    assert (
        check.detail["observed_at_ms"] - check.detail["lookback_start_ms"]
        == BybitSpotExecutionAdapter.RECONCILE_MIN_LOOKBACK_MS
    )


def test_an_endpoint_outside_the_allow_list_fails_the_configuration_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The allow-list is the guard, independently of how the URL was derived."""

    monkeypatch.setattr(preflight, "ALLOWED_REST_URLS", ())
    check = preflight.check_configuration(demo_config())
    assert check.ok is False
    assert check.detail["rest_url_allowed"] is False


def test_run_refuses_to_open_a_session_on_an_endpoint_outside_the_allow_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if the configuration check passed, the session itself is guarded."""

    monkeypatch.setattr(preflight, "ALLOWED_REST_URLS", ())
    monkeypatch.setattr(
        preflight, "check_configuration", lambda config: preflight.Check("configuration", True)
    )
    with pytest.raises(AssertionError, match="preflight_refused_non_demo_rest_url"):
        preflight.run(demo_config())


def test_the_clock_check_fails_when_drift_exceeds_half_the_signing_window() -> None:
    config = demo_config(BYBIT_RECV_WINDOW_MS="5000")

    class Skewed(preflight.ReadOnlyRest):
        def __init__(self, offset_ms: int) -> None:
            super().__init__(base_url=preflight.ALLOWED_REST_URLS[0], api_key="", api_secret="")
            self.offset_ms = offset_ms

        def request(self, method: str, path: str, params: Any = None, **kwargs: Any) -> dict[str, Any]:
            import time as _time

            assert path == "/v5/market/time"
            return {"time": int(_time.time() * 1000) + self.offset_ms, "result": {}}

    assert preflight.check_clock(Skewed(0), config).ok is True
    skewed = preflight.check_clock(Skewed(9_000), config)
    assert skewed.ok is False
    assert skewed.detail["budget_ms"] == 2500
    assert skewed.detail["drift_ms"] > 2500


def test_the_state_check_reports_every_open_trade_row(tmp_path: Path) -> None:
    store = BybitStateStore(tmp_path / "s.sqlite3")
    check = preflight.check_state(store, tmp_path / "s.sqlite3")
    store.close()
    assert check.ok is True
    assert check.detail["open_trades"] == 0
    assert check.detail["has_ambiguity"] is False
    assert check.detail["trades"] == []


def test_the_report_is_json_serialisable_and_names_its_schema() -> None:
    import dataclasses

    report = preflight.run(dataclasses.replace(demo_config(), api_key="", api_secret=""))
    assert report["schema_version"] == "bybit_spot_preflight_v1"
    json.dumps(report, default=str)
    assert "verdict" in preflight.format_report(report)


def _reconciling_rest() -> FakeRest:
    """A FakeRest that also refuses mutations, as the preflight's client does."""

    rest = FakeRest()

    def refuse(payload: Any) -> None:
        raise preflight.MutationRefused("preflight_refused_mutation:place:" + str(payload.get("orderLinkId", "")))

    rest.place_hook = refuse
    # The adapter's own wall clock drives the lookback, so the fixture's rows
    # must be dated against the same clock for their ages to mean anything.
    rest.clock_ms = lambda: int(time.time() * 1000)
    return rest
