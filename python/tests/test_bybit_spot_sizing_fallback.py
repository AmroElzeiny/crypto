"""Mission B WP-B: cost-aware sizing, the balance fallback, the one
insufficient-balance resend, and the 24h liquidity floor.

Reference behaviour ported from ``bybit_spot_python`` (sizing that falls back to
the free balance, a 170131 wallet re-read and smaller resend, a turnover floor
applied before the rankings), re-expressed under this service's rules: one cost
definition, risk that may fall but never rise, and no resend that could
duplicate exposure.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator, Mapping

import pytest

from bybit_spot.account import (
    SIZING_MODE_BALANCE_FALLBACK,
    SIZING_MODE_MAX_QTY_CAP,
    SIZING_MODE_RISK,
    BybitSpotAccount,
    SpotAccountError,
)
from bybit_spot.cost import (
    FEE_SOURCE_ACCOUNT,
    FEE_SOURCE_FALLBACK,
    IMPACT_NOT_REQUESTED,
    FeeRateBook,
    FeeRates,
    expected_trade_cost,
    per_base_cost,
)
from bybit_spot.execution import (
    BybitSpotExecutionAdapter,
    ExecutionAmbiguous,
    ExecutionRejected,
    _execution_id,
    _order_link,
)
from bybit_spot.models import Instrument
from bybit_spot.rest import BybitAPIError, BybitDeadlineExceeded
from bybit_spot.service import BybitSpotService
from bybit_spot.state import BybitStateStore
from bybit_spot.universe import UniverseBuilder
from tests.test_bybit_spot_account_execution import FakeRest, instrument, request, wallet
from tests.test_bybit_spot_end_to_end import EndToEndRest
from tests.test_bybit_spot_end_to_end import config as e2e_config
from tests.test_bybit_spot_universe_market import instrument as universe_instrument
from tests.test_bybit_spot_universe_market import ticker


TAKER = Decimal("0.001")
SLIP = Decimal("0.001")
EXIT_MULT = Decimal("1.5")
MAX_COST_R = Decimal("0.24")
PCT = Decimal("0.99")
FINAL_REASON = "insufficient_quote_balance_after_refresh"


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def bybit_log() -> Iterator[list[str]]:
    # Attached to the package logger itself: the service switches propagation
    # off, so a root-level caplog cannot be relied on here.
    logger = logging.getLogger("po3.bybit")
    handler = _Lines()
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler.lines
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


def account_rates(symbol: str = "BTCUSDT", taker: Decimal = TAKER) -> FeeRates:
    return FeeRates(symbol, taker, taker, FEE_SOURCE_ACCOUNT, 1)


def funded_account(tmp_path: Path, usdt: str = "1000") -> tuple[BybitStateStore, BybitSpotAccount]:
    store = BybitStateStore(tmp_path / "sizing.sqlite")
    account = BybitSpotAccount(store)
    account.update_wallet(wallet(usdt=usdt))
    return store, account


def size(account: BybitSpotAccount, item: Instrument | None = None, **overrides: Any):
    arguments: dict[str, Any] = {
        "entry": Decimal("100"),
        "stop": Decimal("90"),
        "risk_money": Decimal("10"),
        "risk_pct": Decimal("1"),
        "max_risk_pct": Decimal("2.5"),
        "risk_multiplier": Decimal("1"),
        "rates": account_rates(),
        "slippage_rate": SLIP,
        "exit_slippage_multiplier": EXIT_MULT,
        "max_total_cost_r": MAX_COST_R,
        "balance_fallback_enabled": True,
        "balance_fallback_pct": PCT,
        "market": False,
    }
    arguments.update(overrides)
    return account.size_buy(item or instrument(), **arguments)


# --- 1. one cost definition; the worst planned loss fits the budget ----------


def _coin(step: str, min_qty: str, max_qty: str) -> Instrument:
    return Instrument(
        symbol="COINUSDT",
        base_coin="COIN",
        quote_coin="USDT",
        status="Trading",
        tick_size=Decimal("0.00001"),
        qty_step=Decimal(step),
        min_qty=Decimal(min_qty),
        max_limit_qty=Decimal(max_qty),
        max_market_qty=Decimal(max_qty),
        min_notional=Decimal("5"),
    )


@pytest.mark.parametrize(
    ("entry", "stop", "taker", "slip", "mult", "item"),
    [
        ("100", "90", "0.001", "0.001", "1.5", None),
        ("100", "99", "0.0006", "0.0005", "1", None),
        ("0.01234", "0.01100", "0.001", "0.001", "2", _coin("1", "1", "10000000")),
        ("25000.5", "24100.25", "0.001", "0.0002", "1.5", _coin("0.00001", "0.00001", "100")),
    ],
)
def test_sizing_prices_cost_through_cost_module_and_worst_loss_fits_budget(
    tmp_path: Path, entry: str, stop: str, taker: str, slip: str, mult: str, item: Instrument | None
) -> None:
    store, account = funded_account(tmp_path, usdt="100000")
    target = item or instrument()
    sizing = size(
        account,
        target,
        entry=Decimal(entry),
        stop=Decimal(stop),
        rates=FeeRates(target.symbol, Decimal(taker), Decimal(taker), FEE_SOURCE_ACCOUNT, 1),
        slippage_rate=Decimal(slip),
        exit_slippage_multiplier=Decimal(mult),
        max_total_cost_r=Decimal("1"),
    )
    unit = per_base_cost(
        entry=Decimal(entry),
        stop=Decimal(stop),
        taker_fee_rate=Decimal(taker),
        slippage_rate=Decimal(slip),
        exit_slippage_multiplier=Decimal(mult),
    )
    loss = Decimal(entry) - Decimal(stop) + unit
    assert sizing.sizing_mode == SIZING_MODE_RISK
    assert sizing.expected_cost.per_base_cost == unit
    assert sizing.expected_cost.per_base_loss == loss
    assert sizing.actual_risk_quote == sizing.quantity * loss
    # The worst planned loss (price risk to the stop plus the whole round trip)
    # never exceeds the requested risk, and one more step would exceed it: the
    # floor is exact rather than an extra safety haircut.
    assert sizing.quantity * loss <= sizing.requested_risk_quote
    assert (sizing.quantity + target.qty_step) * loss > sizing.requested_risk_quote
    # Cost measured in R does not depend on quantity.
    assert sizing.expected_cost.total_r == (unit / (Decimal(entry) - Decimal(stop))).quantize(
        Decimal("0.00000001")
    )
    row = sizing.as_row()
    assert row["sizing_mode"] == SIZING_MODE_RISK
    assert row["cost_model_version"] == sizing.expected_cost.model_version
    assert row["impact_source"] == IMPACT_NOT_REQUESTED
    assert json.loads(json.dumps(row)) == row  # persistable exactly as built
    store.close()


def test_impact_without_a_measured_book_walk_is_never_priced(tmp_path: Path) -> None:
    store, account = funded_account(tmp_path)
    plain = size(account)
    claimed = size(account, impact_rate=Decimal("0.01"), impact_source=IMPACT_NOT_REQUESTED)
    assert claimed.quantity == plain.quantity
    assert claimed.expected_cost.impact_rate == Decimal("0")
    store.close()


# --- 2. fee-rate provenance travels into the persisted expectation -----------


class FeeTableRest(FakeRest):
    def fee_rates(self) -> list[dict[str, Any]]:
        return [{"symbol": "BTCUSDT", "makerFeeRate": "0.0008", "takerFeeRate": "0.0009"}]


def build_adapter(
    tmp_path: Path,
    *,
    rest: FakeRest | None = None,
    fee_book: FeeRateBook | None = None,
    fallback: bool = True,
) -> tuple[BybitStateStore, BybitSpotAccount, FakeRest, BybitSpotExecutionAdapter]:
    store = BybitStateStore(tmp_path / "state.sqlite", clock_ms=lambda: 1_000_000)
    account = BybitSpotAccount(store)
    rest = rest or FakeRest()
    account.update_wallet(rest.wallet)
    adapter = BybitSpotExecutionAdapter(
        rest,  # type: ignore[arg-type]
        store,
        account,
        {"BTCUSDT": instrument()},
        clock_ms=lambda: 1_000_000,
        fee_book=fee_book,
        exit_slippage_multiplier=EXIT_MULT,
        max_total_cost_r=MAX_COST_R,
        balance_fallback_enabled=fallback,
        balance_fallback_pct=PCT,
    )
    adapter.set_private_connected(True)
    assert adapter.reconcile()["complete"] is True
    return store, account, rest, adapter


def eid() -> str:
    """The deterministic execution identity of the standard LIMIT request."""

    return _execution_id(request("LIMIT"))


def test_account_fee_rate_and_its_source_are_persisted_with_the_trade(tmp_path: Path) -> None:
    rest = FeeTableRest()
    book = FeeRateBook(rest, fallback_taker=Decimal("0.001"))  # type: ignore[arg-type]
    assert book.refresh(force=True) is True
    assert book.rates("ETHUSDT").source == FEE_SOURCE_FALLBACK  # symbol not in the table
    store, _, rest, adapter = build_adapter(tmp_path, rest=rest, fee_book=book)
    response = adapter.submit_approved_plan(request("LIMIT"))
    trade = store.trade(str(response["execution_id"]))
    assert trade is not None
    expected = json.loads(trade["expected_cost_json"])
    assert expected["fee_rate_source"] == FEE_SOURCE_ACCOUNT
    assert expected["taker_fee_rate"] == "0.0009"
    assert expected["sizing_mode"] == SIZING_MODE_RISK
    assert Decimal(expected["quantity"]) == Decimal(str(rest.place_calls[0]["qty"]))
    store.close()


def test_configured_fallback_rate_is_labelled_as_a_fallback(tmp_path: Path) -> None:
    store, _, _, adapter = build_adapter(tmp_path)
    response = adapter.submit_approved_plan(request("LIMIT"))
    trade = store.trade(str(response["execution_id"]))
    assert trade is not None
    expected = json.loads(trade["expected_cost_json"])
    assert expected["fee_rate_source"] == FEE_SOURCE_FALLBACK
    assert expected["taker_fee_rate"] == "0.001"
    store.close()


# --- 3/4. the balance fallback, on and off -----------------------------------


def test_balance_fallback_sizes_to_the_configured_share_and_only_lowers_risk(
    tmp_path: Path, bybit_log: list[str]
) -> None:
    store, account = funded_account(tmp_path, usdt="30")
    sizing = size(account)
    assert sizing.sizing_mode == SIZING_MODE_BALANCE_FALLBACK
    assert sizing.balance_shortfall is True
    # 30 * 0.99 / (100 * (1 + 0.001 + 0.001)) = 0.29640... -> 0.296 at the step.
    assert sizing.quantity == Decimal("0.296")
    assert sizing.actual_risk_quote < sizing.requested_risk_quote == Decimal("10")
    spend = sizing.quantity * Decimal("100") * (1 + TAKER + SLIP)
    assert spend <= Decimal("30") * PCT
    line = next(item for item in bybit_log if item.startswith("[sizing_balance_fallback]"))
    assert "symbol=BTCUSDT" in line and "sizing_mode=balance_fallback" in line
    assert "requested_risk=10" in line and "fee_rate_source=account_fee_rate" in line
    assert sizing.as_row()["balance_shortfall"] is True
    store.close()


def test_disabled_fallback_refuses_a_shortfall_but_sizes_a_funded_plan(tmp_path: Path) -> None:
    store, account = funded_account(tmp_path, usdt="30")
    with pytest.raises(SpotAccountError, match="risk_budget_exceeds_available_balance"):
        size(account, balance_fallback_enabled=False)
    account.update_wallet(wallet(usdt="1000"))
    assert size(account, balance_fallback_enabled=False).sizing_mode == SIZING_MODE_RISK
    for bad in (Decimal("0"), Decimal("1.5")):
        with pytest.raises(SpotAccountError, match="balance_fallback_pct_invalid"):
            size(account, balance_fallback_pct=bad)
    store.close()


def test_exchange_max_quantity_caps_the_order_and_is_reported(tmp_path: Path) -> None:
    store, account = funded_account(tmp_path, usdt="100000")
    limit = size(account, risk_money=Decimal("1000"))
    assert (limit.sizing_mode, limit.quantity) == (SIZING_MODE_MAX_QTY_CAP, Decimal("10"))
    market = size(account, risk_money=Decimal("1000"), market=True)
    assert (market.sizing_mode, market.quantity) == (SIZING_MODE_MAX_QTY_CAP, Decimal("5"))
    assert market.actual_risk_quote < market.requested_risk_quote
    store.close()


# --- 5. the execution-cost gate ----------------------------------------------


def test_cost_gate_refuses_plans_whose_friction_exceeds_the_r_ceiling(tmp_path: Path) -> None:
    store, account = funded_account(tmp_path)
    tight = {"entry": Decimal("100"), "stop": Decimal("99.5")}
    with pytest.raises(SpotAccountError, match="execution_cost_r_too_high"):
        size(account, **tight)
    exact = expected_trade_cost(
        symbol="BTCUSDT",
        quantity=Decimal("0"),
        entry=Decimal("100"),
        stop=Decimal("99.5"),
        rates=account_rates(),
        slippage_rate=SLIP,
        exit_slippage_multiplier=EXIT_MULT,
    ).total_r
    # The ceiling is inclusive: a plan exactly at it is sized, one tick over is not.
    assert size(account, max_total_cost_r=exact, **tight).expected_cost.total_r == exact
    with pytest.raises(SpotAccountError, match="execution_cost_r_too_high"):
        size(account, max_total_cost_r=exact - Decimal("0.00000001"), **tight)
    store.close()


# --- 6. the one insufficient-balance resend ----------------------------------


def refuse_buys(rest: FakeRest, outcomes: list[Any]) -> None:
    """Refuse successive entry creates with ``outcomes``; later ones pass."""

    pending = list(outcomes)

    def hook(payload: Mapping[str, Any]) -> None:
        if payload.get("side") != "Buy" or not pending:
            return
        outcome = pending.pop(0)
        if outcome == "timeout":
            raise BybitDeadlineExceeded("deadline")
        raise BybitAPIError(outcome, "refused", retryable=False)

    rest.place_hook = hook


def _entry_rows(store: BybitStateStore, execution_id: str) -> list[dict[str, Any]]:
    return [row for row in store.order_rows(execution_id) if row["role"] == "entry"]


def _buys(rest: FakeRest) -> list[dict[str, Any]]:
    return [call for call in rest.place_calls if call.get("side") == "Buy"]


def test_170131_rereads_the_wallet_and_resends_one_smaller_entry(
    tmp_path: Path, bybit_log: list[str]
) -> None:
    store, _, rest, adapter = build_adapter(tmp_path)
    rest.wallet = wallet(usdt="30")  # the exchange truth; the local view is stale
    refuse_buys(rest, [170131])
    response = adapter.submit_approved_plan(request("LIMIT"))
    execution_id = str(response["execution_id"])
    first, second = _buys(rest)
    assert Decimal(str(first["qty"])) > Decimal(str(second["qty"])) == Decimal("0.296")
    retry_link = _order_link("e1", execution_id)
    assert second["orderLinkId"] == retry_link and len(retry_link) <= 36
    assert first["orderLinkId"] == _order_link("e", execution_id) != retry_link
    trade = store.trade(execution_id)
    assert trade is not None
    assert trade["entry_order_link"] == retry_link
    assert Decimal(str(trade["requested_qty"])) == Decimal("0.296")
    expected = json.loads(trade["expected_cost_json"])
    assert expected["sizing_mode"] == SIZING_MODE_BALANCE_FALLBACK
    assert Decimal(expected["quantity"]) == Decimal("0.296")
    statuses = {row["order_link_id"]: row["status"] for row in _entry_rows(store, execution_id)}
    assert statuses == {first["orderLinkId"]: "Rejected", retry_link: "REST_ACK"}
    # Only the order that actually exists reserves quote.
    assert store.reserved_quote_notional("USDT") == Decimal("29.6")
    line = next(item for item in bybit_log if item.startswith("[entry_insufficient_balance_retry]"))
    assert "new_qty=0.296" in line and "refreshed_available_quote=30" in line
    assert "action=resubmitted_once" in line
    # The rebound identity stays coherent: reconciliation completes against the
    # exchange, which holds only the resent order.
    assert adapter.reconcile()["complete"] is True
    # Replaying the same approval is idempotent: no third create.
    assert adapter.submit_approved_plan(request("LIMIT"))["execution_id"] == execution_id
    assert len(_buys(rest)) == 2
    store.close()


def test_second_170131_ends_rejected_after_exactly_two_creates(
    tmp_path: Path, bybit_log: list[str]
) -> None:
    store, _, rest, adapter = build_adapter(tmp_path)
    rest.wallet = wallet(usdt="30")
    refuse_buys(rest, [170131, 170131])
    with pytest.raises(ExecutionRejected, match=f"^{FINAL_REASON}$"):
        adapter.submit_approved_plan(request("LIMIT"))
    assert len(_buys(rest)) == 2
    trade = store.trade(eid())
    assert trade is not None and trade["status"] == "REJECTED"
    assert {row["status"] for row in _entry_rows(store, eid())} == {"Rejected"}
    assert store.reserved_quote_notional("USDT") == Decimal("0")
    assert store.open_trades() == []
    assert any("action=rejected_second_insufficient_balance" in item for item in bybit_log)
    store.close()


def test_no_resend_when_the_fresh_size_is_not_smaller(tmp_path: Path, bybit_log: list[str]) -> None:
    store, _, rest, adapter = build_adapter(tmp_path)  # the fresh wallet equals the local one
    refuse_buys(rest, [170131])
    with pytest.raises(ExecutionRejected, match=f"^{FINAL_REASON}$"):
        adapter.submit_approved_plan(request("LIMIT"))
    assert len(_buys(rest)) == 1
    trade = store.trade(eid())
    assert trade is not None and trade["status"] == "REJECTED"
    assert any("action=rejected_resize_not_smaller" in item for item in bybit_log)
    assert store.open_trades() == []
    store.close()


def test_no_resend_when_the_wallet_reread_fails(tmp_path: Path, bybit_log: list[str]) -> None:
    store, _, rest, adapter = build_adapter(tmp_path)
    rest.wallet = {"coin": "unreadable"}
    refuse_buys(rest, [170131])
    with pytest.raises(ExecutionRejected, match=f"^{FINAL_REASON}$"):
        adapter.submit_approved_plan(request("LIMIT"))
    assert len(_buys(rest)) == 1
    assert any("action=rejected_wallet_refresh_failed:" in item for item in bybit_log)
    store.close()


def test_resend_refused_for_another_reason_reports_that_reason(tmp_path: Path) -> None:
    store, _, rest, adapter = build_adapter(tmp_path)
    rest.wallet = wallet(usdt="30")
    refuse_buys(rest, [170131, 170193])
    with pytest.raises(ExecutionRejected, match="^bybit_order_rejected:170193$"):
        adapter.submit_approved_plan(request("LIMIT"))
    assert len(_buys(rest)) == 2
    assert store.reserved_quote_notional("USDT") == Decimal("0")
    store.close()


def test_a_timeout_is_never_resent_it_is_reconciled(tmp_path: Path) -> None:
    store, _, rest, adapter = build_adapter(tmp_path)
    rest.wallet = wallet(usdt="30")
    refuse_buys(rest, ["timeout"])
    with pytest.raises(ExecutionAmbiguous):
        adapter.submit_approved_plan(request("LIMIT"))
    assert len(_buys(rest)) == 1
    store.close()


def test_a_definitive_refusal_releases_its_quote_and_its_open_slot(tmp_path: Path) -> None:
    """Before WP-B the refused entry's local record stayed ``Created``: it kept
    reserving quote and kept the rejected trade counted as open for ever."""

    store, account, rest, adapter = build_adapter(tmp_path)
    refuse_buys(rest, [170193])
    with pytest.raises(ExecutionRejected, match="^bybit_order_rejected:170193$"):
        adapter.submit_approved_plan(request("LIMIT"))
    assert len(_buys(rest)) == 1
    assert {row["status"] for row in _entry_rows(store, eid())} == {"Rejected"}
    assert store.reserved_quote_notional("USDT") == Decimal("0")
    assert account.available_quote_balance() == Decimal("1000")
    assert store.open_trades() == []
    store.close()


class NoIdAckRest(FakeRest):
    def place_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        super().place_spot_order(payload)
        return {"retCode": 0, "result": {}}


def test_an_acceptance_without_an_exchange_id_is_resolved_by_link_not_rejected(
    tmp_path: Path,
) -> None:
    store, _, rest, adapter = build_adapter(tmp_path, rest=NoIdAckRest())
    response = adapter.submit_approved_plan(request("LIMIT"))
    trade = store.trade(str(response["execution_id"]))
    assert trade is not None and trade["status"] != "REJECTED"
    assert trade["entry_order_id"] == "order-1"
    assert len(_buys(rest)) == 1
    store.close()


# --- 7. the 24h liquidity floor ----------------------------------------------


def _universe_inputs():
    symbols = ("BIGUSDT", "MIDUSDT", "THINUPUSDT", "THINDNUSDT", "EDGEUSDT", "HELDUSDT")
    ticks = [
        ticker("BIGUSDT", "0.01", "50000000"),
        ticker("MIDUSDT", "-0.02", "2000000"),
        ticker("THINUPUSDT", "0.90", "20000"),  # the biggest gainer, but thin
        ticker("THINDNUSDT", "-0.80", "15000"),  # the biggest loser, but thin
        ticker("EDGEUSDT", "0.05", "1000000"),  # exactly at the floor
        ticker("HELDUSDT", "0.50", "10"),  # thin, but the strategy holds it
    ]
    return [universe_instrument(symbol) for symbol in symbols], ticks


def test_turnover_floor_runs_before_every_ranking_and_spares_managed_symbols() -> None:
    rows, ticks = _universe_inputs()
    builder = UniverseBuilder(
        top_gainers=2, top_losers=2, top_volume=2, min_turnover_24h=Decimal("1000000")
    )
    built = builder.build(rows, ticks, managed_symbols={"HELDUSDT"})
    universe = {row.instrument.symbol: row for row in built}
    assert "THINUPUSDT" not in universe and "THINDNUSDT" not in universe
    assert builder.excluded_low_turnover == ("HELDUSDT", "THINDNUSDT", "THINUPUSDT")
    assert "gainer" in universe["EDGEUSDT"].rank_sources  # at the floor is not below it
    held = universe["HELDUSDT"]
    assert held.managed_only is True and held.allow_new_entries is False


def test_zero_disables_the_floor_and_a_negative_floor_is_refused() -> None:
    rows, ticks = _universe_inputs()
    builder = UniverseBuilder(top_gainers=2, top_losers=2, top_volume=2)
    universe = {row.instrument.symbol: row for row in builder.build(rows, ticks)}
    assert "gainer" in universe["THINUPUSDT"].rank_sources
    assert "loser" in universe["THINDNUSDT"].rank_sources
    assert builder.excluded_low_turnover == ()
    for bad in (Decimal("-1"), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError, match="min_turnover_24h=below_minimum:0"):
            UniverseBuilder(min_turnover_24h=bad)


# --- 8. service wiring and the manifest --------------------------------------


class ThinCoinRest(EndToEndRest):
    def instruments(self) -> list[dict[str, Any]]:
        rows = super().instruments()
        return rows + [{**rows[0], "symbol": "THINUSDT", "baseCoin": "THIN"}]

    def tickers(self) -> list[dict[str, Any]]:
        rows = super().tickers()
        thin = {**rows[0], "symbol": "THINUSDT", "price24hPcnt": "0.9", "turnover24h": "5000"}
        return rows + [thin]


def test_service_wires_the_policy_into_execution_and_publishes_the_floor(tmp_path: Path) -> None:
    cfg = e2e_config(tmp_path)
    service = BybitSpotService(cfg, rest=ThinCoinRest())  # type: ignore[arg-type]
    try:
        adapter = service.adapter
        assert adapter.fee_book is service.fees
        assert adapter.exit_slippage_multiplier == cfg.cost_slippage_exit_multiplier
        assert adapter.max_total_cost_r == cfg.max_total_cost_r
        assert adapter.balance_fallback_enabled is cfg.use_max_balance_on_risk_shortfall
        assert adapter.balance_fallback_pct == cfg.max_balance_fallback_pct
        service.refresh_universe()
        assert service.universe_excluded_low_turnover == ("THINUSDT",)
        manifest_path = cfg.bus_root / "bybit" / "active_universe.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["min_turnover_24h"] == str(cfg.universe_min_turnover_24h)
        assert manifest["excluded_low_turnover_count"] == 1
        assert "THINUSDT" not in {row["bybit_symbol"] for row in manifest["symbols"]}
    finally:
        service.close()
