from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

from bybit_spot.config import BybitConfig, ExecutionVenue, startup_banner
from bybit_spot.rest import BybitAPIError, BybitRestClient


def test_mt5_default_needs_no_bybit_credentials_and_bybit_does() -> None:
    mt5 = BybitConfig.from_env({}, load_file=False)
    assert mt5.venue is ExecutionVenue.MT5
    assert mt5.api_key == "" and mt5.api_secret == ""
    assert mt5.history_m1_bars == 180_000
    with pytest.raises(ValueError, match="credentials_missing"):
        BybitConfig.from_env({"EXECUTION_VENUE": "BYBIT"}, load_file=False)


def test_bybit_env_contract_is_strict_and_keeps_secrets_out_of_repr(tmp_path) -> None:
    cfg = BybitConfig.from_env(
        {
            "EXECUTION_VENUE": "BYBIT", "BYBIT_API_KEY": "key", "BYBIT_API_SECRET": "secret",
            "COMMON_FILES_DIR": str(tmp_path), "BYBIT_QUOTE": "usdt",
            "BYBIT_UNIVERSE_EXCLUDE": "BTCUSDT; ETHUSDT", "BYBIT_HISTORY_M1_BARS": "180000",
        },
        load_file=False,
    )
    assert cfg.enabled and cfg.quote == "USDT"
    assert cfg.universe_exclude == frozenset({"BTCUSDT", "ETHUSDT"})
    assert cfg.bus_root == tmp_path / "PO3_AI_BUS"
    assert cfg.api_secret == "secret"
    assert "secret" not in repr(cfg) and "key" not in repr(cfg)
    with pytest.raises(ValueError, match="below_minimum"):
        BybitConfig.from_env(
            {"EXECUTION_VENUE": "BYBIT", "BYBIT_API_KEY": "k", "BYBIT_API_SECRET": "s",
             "BYBIT_HISTORY_M1_BARS": "179999"},
            load_file=False,
        )


class PagingClient(BybitRestClient):
    def __init__(self) -> None:
        super().__init__(base_url="https://example.invalid")
        self.calls: list[dict[str, Any]] = []

    def request(
        self, method: str, path: str, params: Mapping[str, Any] | None = None,
        *, private: bool = False, deadline: float | None = None,
    ) -> dict[str, Any]:
        page = dict(params or {})
        self.calls.append(page)
        cursor = str(page.get("cursor", ""))
        return {
            "retCode": 0,
            "result": {"list": [{"orderId": "one" if not cursor else "two"}],
                       "nextPageCursor": "next" if not cursor else ""},
        }


def test_private_recovery_endpoints_page_to_exhaustion() -> None:
    client = PagingClient()
    assert [row["orderId"] for row in client.open_orders()] == ["one", "two"]
    assert client.calls[1]["cursor"] == "next"


def test_public_instrument_pagination_cannot_loop_forever() -> None:
    client = PagingClient()

    def repeated(*_args: object, **_kwargs: object) -> dict[str, Any]:
        return {"retCode": 0, "result": {"list": [], "nextPageCursor": "same"}}

    client.request = repeated  # type: ignore[method-assign]
    with pytest.raises(BybitAPIError, match="instrument_pagination_not_progressing"):
        client.instruments()


def test_rest_spot_boundary_rejects_derivative_fields_before_network() -> None:
    client = BybitRestClient(base_url="https://example.invalid")
    with pytest.raises(ValueError, match="derivative_or_margin_fields_forbidden"):
        client.place_spot_order({"category": "spot", "side": "Buy", "positionIdx": 1})
    with pytest.raises(ValueError, match="category_must_be_spot"):
        client.place_spot_order({"category": "linear", "side": "Buy"})


def _bybit_env(**extra: str) -> dict[str, str]:
    base = {"EXECUTION_VENUE": "BYBIT", "BYBIT_API_KEY": "k", "BYBIT_API_SECRET": "s"}
    base.update(extra)
    return base


def test_market_protection_mode_accepts_only_the_three_proven_shapes() -> None:
    # The default is the shape with no unprotected window at all: WP2-Limit
    # proved an IOC Limit BUY carrying takeProfit + stopLoss is accepted and
    # protects its own fill.  The degraded post-fill stop stays selectable, but
    # only as an explicit operator choice.
    default = BybitConfig.from_env(_bybit_env(), load_file=False)
    assert default.market_protection_mode == "MARKETABLE_LIMIT_ATTACHED"
    assert default.protection_deadline_sec == 15
    degraded = BybitConfig.from_env(
        _bybit_env(BYBIT_MARKET_PROTECTION_MODE="degraded_sl_only"), load_file=False
    )
    assert degraded.market_protection_mode == "DEGRADED_SL_ONLY"
    disabled = BybitConfig.from_env(
        _bybit_env(BYBIT_MARKET_PROTECTION_MODE="disabled"), load_file=False
    )
    assert disabled.market_protection_mode == "DISABLED"
    # No operator may configure a protection shape Bybit Spot never proved.
    with pytest.raises(ValueError, match="BYBIT_MARKET_PROTECTION_MODE"):
        BybitConfig.from_env(
            _bybit_env(BYBIT_MARKET_PROTECTION_MODE="NATIVE_OCO"), load_file=False
        )


def test_protection_deadline_has_a_floor_and_is_documented_in_the_example() -> None:
    cfg = BybitConfig.from_env(_bybit_env(BYBIT_PROTECTION_DEADLINE_SEC="30"), load_file=False)
    assert cfg.protection_deadline_sec == 30
    with pytest.raises(ValueError, match="below_minimum"):
        BybitConfig.from_env(_bybit_env(BYBIT_PROTECTION_DEADLINE_SEC="2"), load_file=False)
    example = (Path(__file__).resolve().parents[1] / "bybit_spot_env.example").read_text(
        encoding="utf-8"
    )
    for name in ("BYBIT_MARKET_PROTECTION_MODE", "BYBIT_PROTECTION_DEADLINE_SEC"):
        assert f"\n{name}=" in example


def test_startup_banner_names_the_active_market_protection_shape() -> None:
    """Each mode announces itself, so the posture is never inferred from silence."""

    attached = startup_banner(BybitConfig.from_env(_bybit_env(), load_file=False))
    assert "bybit_marketable_limit_attached_mode_active" in attached
    assert "market_entries=ioc_limit_at_max_entry_price" in attached
    assert "protection=native_attached_tp_and_sl" in attached
    assert "unprotected_window=none" in attached
    assert "bybit_degraded_protection_mode_active" not in attached
    degraded = startup_banner(
        BybitConfig.from_env(
            _bybit_env(BYBIT_MARKET_PROTECTION_MODE="DEGRADED_SL_ONLY"), load_file=False
        )
    )
    assert "bybit_degraded_protection_mode_active" in degraded
    assert "market_entries=native_stop_loss_only" in degraded
    assert "take_profit=strategy_managed" in degraded
    assert "protection_deadline_sec=15" in degraded
    off = startup_banner(
        BybitConfig.from_env(
            _bybit_env(BYBIT_MARKET_PROTECTION_MODE="DISABLED"), load_file=False
        )
    )
    assert "bybit_market_entries_disabled" in off
    assert "bybit_degraded_protection_mode_active" not in off
    assert "bybit_marketable_limit_attached_mode_active" not in off


KLINE_SETTINGS = (
    "BYBIT_KLINE_BOOTSTRAP_CONCURRENCY",
    "BYBIT_KLINE_RATE_LIMIT_PER_SEC",
    "BYBIT_KLINE_REST_TIMEOUT_SEC",
)


def test_dwell_and_kline_bootstrap_settings_have_defaults_and_floors() -> None:
    cfg = BybitConfig.from_env(_bybit_env(), load_file=False)
    assert (
        cfg.unprotected_max_sec,
        cfg.kline_bootstrap_concurrency,
        cfg.kline_rate_limit_per_sec,
        cfg.kline_rest_timeout_sec,
    ) == (300, 4, 20, 8)
    # 0 is an explicit operator choice that disables the flatten; below it is not.
    disabled = BybitConfig.from_env(_bybit_env(BYBIT_UNPROTECTED_MAX_SEC="0"), load_file=False)
    assert disabled.unprotected_max_sec == 0
    with pytest.raises(ValueError, match="BYBIT_UNPROTECTED_MAX_SEC=below_minimum:0"):
        BybitConfig.from_env(_bybit_env(BYBIT_UNPROTECTED_MAX_SEC="-1"), load_file=False)
    for name in KLINE_SETTINGS:
        with pytest.raises(ValueError, match=f"{name}=below_minimum:1"):
            BybitConfig.from_env(_bybit_env(**{name: "0"}), load_file=False)
        with pytest.raises(ValueError, match=f"{name}=invalid_integer"):
            BybitConfig.from_env(_bybit_env(**{name: "fast"}), load_file=False)


def test_startup_banner_states_the_dwell_flatten_and_kline_bootstrap_posture() -> None:
    armed = startup_banner(BybitConfig.from_env(_bybit_env(), load_file=False))
    assert "bybit_unprotected_dwell_flatten_armed unprotected_max_sec=300" in armed
    assert "action=market_sell_strategy_inventory_after_dwell" in armed
    assert "dwell_flatten_disabled" not in armed
    assert "bybit_kline_bootstrap concurrency=4 rate_limit_per_sec=20 per_call_timeout_sec=8" in armed
    assert "cache=validated_history_csv_with_delta_fetch" in armed

    held = startup_banner(
        BybitConfig.from_env(_bybit_env(BYBIT_UNPROTECTED_MAX_SEC="0"), load_file=False)
    )
    line = next(item for item in held.splitlines() if "dwell_flatten" in item)
    # The service logs every bybit_degraded_ line as a warning.
    assert line.startswith("bybit_degraded_unprotected_dwell_flatten_disabled unprotected_max_sec=0")
    assert "consequence=unprotected_inventory_is_held_until_protection_is_restored" in line
    assert "dwell_flatten_armed" not in held


def test_dwell_and_kline_bootstrap_settings_are_documented_in_the_example() -> None:
    example = (Path(__file__).resolve().parents[1] / "bybit_spot_env.example").read_text(
        encoding="utf-8"
    )
    for name in ("BYBIT_UNPROTECTED_MAX_SEC", *KLINE_SETTINGS):
        assert f"\n{name}=" in example


SIZING_AND_UNIVERSE_SETTINGS = (
    "BYBIT_USE_MAX_BALANCE_ON_RISK_SHORTFALL",
    "BYBIT_MAX_BALANCE_FALLBACK_PCT",
    "BYBIT_UNIVERSE_MIN_TURNOVER_24H",
)
COST_AND_CORRELATION_SETTINGS = (
    "BYBIT_FEE_RATE_REFRESH_SEC",
    "BYBIT_MAX_TOTAL_COST_R",
    "BYBIT_COST_SLIPPAGE_EXIT_MULTIPLIER",
    "BYBIT_CORRELATION_ENABLED",
    "BYBIT_CORRELATION_TF",
    "BYBIT_CORRELATION_LOOKBACK",
    "BYBIT_CORRELATION_THRESHOLD",
    "BYBIT_CORRELATION_MIN_SAMPLES",
)
ORDER_SPLIT_SETTINGS = (
    "BYBIT_ORDER_SPLIT_ENABLED",
    "BYBIT_MAX_CHILD_ORDER_NOTIONAL",
    "BYBIT_MAX_CHILD_ORDERS",
)


def test_order_split_settings_have_defaults_bounds_and_a_stated_posture() -> None:
    cfg = BybitConfig.from_env(_bybit_env(), load_file=False)
    assert cfg.order_split_enabled is True
    assert cfg.max_child_order_notional == Decimal("0")  # only the exchange cap binds
    assert cfg.max_child_orders == 5
    tuned = BybitConfig.from_env(
        _bybit_env(
            BYBIT_ORDER_SPLIT_ENABLED="false",
            BYBIT_MAX_CHILD_ORDER_NOTIONAL="25000",
            BYBIT_MAX_CHILD_ORDERS="3",
        ),
        load_file=False,
    )
    assert tuned.order_split_enabled is False
    assert tuned.max_child_order_notional == Decimal("25000")
    assert tuned.max_child_orders == 3
    # Zero children would disarm the split while still reporting it armed.
    with pytest.raises(ValueError, match="BYBIT_MAX_CHILD_ORDERS=below_minimum:1"):
        BybitConfig.from_env(_bybit_env(BYBIT_MAX_CHILD_ORDERS="0"), load_file=False)
    with pytest.raises(ValueError, match="BYBIT_MAX_CHILD_ORDER_NOTIONAL=below_minimum:0"):
        BybitConfig.from_env(_bybit_env(BYBIT_MAX_CHILD_ORDER_NOTIONAL="-1"), load_file=False)
    armed = startup_banner(cfg)
    assert "bybit_order_split_armed max_child_orders=5 max_child_order_notional=0" in armed
    assert "consequence=approved_risk_is_placed_in_full_instead_of_capped" in armed
    assert (
        "bybit_order_split_disabled"
        " consequence=quantity_above_the_per_order_cap_is_capped_and_risk_falls"
    ) in startup_banner(tuned)


def test_balance_fallback_and_turnover_floor_have_defaults_and_bounds() -> None:
    cfg = BybitConfig.from_env(_bybit_env(), load_file=False)
    assert cfg.use_max_balance_on_risk_shortfall is True
    assert cfg.max_balance_fallback_pct == Decimal("0.99")
    assert cfg.universe_min_turnover_24h == Decimal("1000000")
    tuned = BybitConfig.from_env(
        _bybit_env(
            BYBIT_USE_MAX_BALANCE_ON_RISK_SHORTFALL="false",
            BYBIT_MAX_BALANCE_FALLBACK_PCT="1",
            BYBIT_UNIVERSE_MIN_TURNOVER_24H="0",
        ),
        load_file=False,
    )
    assert tuned.use_max_balance_on_risk_shortfall is False
    assert tuned.max_balance_fallback_pct == Decimal("1")
    assert tuned.universe_min_turnover_24h == Decimal("0")
    # 0 would read as enabled while sizing every fallback to nothing; above 1
    # would spend quote the wallet does not hold.
    for bad in ("0", "1.01", "-0.5"):
        with pytest.raises(ValueError, match="BYBIT_MAX_BALANCE_FALLBACK_PCT="):
            BybitConfig.from_env(_bybit_env(BYBIT_MAX_BALANCE_FALLBACK_PCT=bad), load_file=False)
    with pytest.raises(ValueError, match="BYBIT_MAX_BALANCE_FALLBACK_PCT=invalid_decimal"):
        BybitConfig.from_env(_bybit_env(BYBIT_MAX_BALANCE_FALLBACK_PCT="most"), load_file=False)
    with pytest.raises(ValueError, match="BYBIT_UNIVERSE_MIN_TURNOVER_24H=below_minimum:0"):
        BybitConfig.from_env(_bybit_env(BYBIT_UNIVERSE_MIN_TURNOVER_24H="-1"), load_file=False)


def test_startup_banner_states_the_balance_fallback_and_turnover_floor_posture() -> None:
    armed = startup_banner(BybitConfig.from_env(_bybit_env(), load_file=False))
    assert "bybit_sizing_balance_fallback_armed max_balance_fallback_pct=0.99" in armed
    assert "consequence=actual_risk_below_requested_never_above" in armed
    assert "bybit_universe_turnover_filter_armed min_turnover_24h=1000000" in armed
    assert "applied=before_gainer_loser_turnover_rankings managed_symbols=exempt" in armed
    assert "_disabled consequence=risk_budget" not in armed
    off = startup_banner(
        BybitConfig.from_env(
            _bybit_env(
                BYBIT_USE_MAX_BALANCE_ON_RISK_SHORTFALL="false",
                BYBIT_UNIVERSE_MIN_TURNOVER_24H="0",
            ),
            load_file=False,
        )
    )
    assert (
        "bybit_sizing_balance_fallback_disabled"
        " consequence=risk_budget_exceeds_available_balance_is_refused"
    ) in off
    assert (
        "bybit_universe_turnover_filter_disabled min_turnover_24h=0"
        " consequence=low_liquidity_coins_can_enter_the_scan_set"
    ) in off
    assert "fallback_armed" not in off and "turnover_filter_armed" not in off


def _example_assignments() -> dict[str, str]:
    example = (Path(__file__).resolve().parents[1] / "bybit_spot_env.example").read_text(
        encoding="utf-8"
    )
    assignments: dict[str, str] = {}
    for line in example.splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if value:
            assignments[key] = value
    return assignments


def test_every_part2_setting_is_documented_at_its_default_in_the_example() -> None:
    assignments = _example_assignments()
    for name in (*SIZING_AND_UNIVERSE_SETTINGS, *COST_AND_CORRELATION_SETTINGS, *ORDER_SPLIT_SETTINGS):
        assert name in assignments, name
    # The example shows the default protection shape, not the degraded one.
    assert assignments["BYBIT_MARKET_PROTECTION_MODE"] == "MARKETABLE_LIMIT_ATTACHED"
    # Parsed as a whole, the example is a valid config whose values are exactly
    # the defaults, so copying it can never silently change a policy.
    from_example = BybitConfig.from_env(
        {**assignments, **_bybit_env()}, load_file=False
    )
    defaults = BybitConfig.from_env(_bybit_env(), load_file=False)
    for field_name in (
        "use_max_balance_on_risk_shortfall",
        "max_balance_fallback_pct",
        "universe_min_turnover_24h",
        "fee_rate_refresh_sec",
        "max_total_cost_r",
        "cost_slippage_exit_multiplier",
        "correlation_enabled",
        "correlation_tf",
        "correlation_lookback",
        "correlation_threshold",
        "correlation_min_samples",
        "market_protection_mode",
        "order_split_enabled",
        "max_child_order_notional",
        "max_child_orders",
    ):
        assert getattr(from_example, field_name) == getattr(defaults, field_name), field_name
