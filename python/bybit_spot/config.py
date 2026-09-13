from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Mapping

from po3_env import load_dotenv


class ExecutionVenue(str, Enum):
    MT5 = "MT5"
    BYBIT = "BYBIT"


class BybitEnvironment(str, Enum):
    """The authoritative non-mainnet/mainnet selection.

    ``demo`` is Bybit Demo Trading (private: demo hosts, public: mainnet hosts,
    because Demo Trading publishes no public stream).  ``testnet`` is the
    classic shared sandbox.  ``mainnet`` is real, operator-selected money.
    """

    DEMO = "demo"
    TESTNET = "testnet"
    MAINNET = "mainnet"

    @property
    def is_real_money(self) -> bool:
        return self is BybitEnvironment.MAINNET

    @property
    def rest_url(self) -> str:
        return {
            BybitEnvironment.DEMO: "https://api-demo.bybit.com",
            BybitEnvironment.TESTNET: "https://api-testnet.bybit.com",
            BybitEnvironment.MAINNET: "https://api.bybit.com",
        }[self]

    @property
    def private_ws_url(self) -> str:
        return {
            BybitEnvironment.DEMO: "wss://stream-demo.bybit.com/v5/private",
            BybitEnvironment.TESTNET: "wss://stream-testnet.bybit.com/v5/private",
            BybitEnvironment.MAINNET: "wss://stream.bybit.com/v5/private",
        }[self]

    @property
    def public_ws_url(self) -> str:
        # Demo Trading publishes no public stream; its public data is identical
        # to mainnet and is intentionally read from the mainnet public host.
        if self is BybitEnvironment.DEMO:
            return "wss://stream.bybit.com/v5/public/spot"
        return f"wss://{self.private_ws_url.split('//', 1)[1].rsplit('/', 1)[0]}/public/spot"


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = str(env.get(key, str(default))).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{key}=invalid_boolean")


def _resolve_environment(env: Mapping[str, str]) -> BybitEnvironment:
    """Resolve the three-way environment selection with mainnet fail-closed.

    Resolution order:
    1. ``BYBIT_ENV`` = demo | testnet | mainnet (authority when present).
    2. Legacy ``BYBIT_TESTNET=true`` selects testnet; the legacy default when
       both are unset remains testnet so existing deployments keep working.
    3. A bare ``BYBIT_TESTNET=false`` resolved to live mainnet before this
       contract existed; it now produces an explicit, actionable error.
    ``mainnet`` additionally requires ``BYBIT_ALLOW_MAINNET=true``.
    """

    raw_env = str(env.get("BYBIT_ENV", "")).strip().lower()
    if raw_env:
        try:
            environment = BybitEnvironment(raw_env)
        except ValueError as exc:
            raise ValueError(
                "BYBIT_ENV=must_be_demo_or_testnet_or_mainnet"
            ) from exc
    else:
        raw_legacy = str(env.get("BYBIT_TESTNET", "")).strip().lower()
        if raw_legacy in {"0", "false", "no", "off"}:
            raise ValueError(
                "BYBIT_ENV_required:"
                "BYBIT_TESTNET=false no longer resolves to mainnet;"
                " set BYBIT_ENV=demo or BYBIT_ENV=testnet explicitly"
            )
        if raw_legacy:
            if raw_legacy not in {"1", "true", "yes", "on"}:
                raise ValueError("BYBIT_TESTNET=invalid_boolean")
            environment = BybitEnvironment.TESTNET
        else:
            environment = BybitEnvironment.TESTNET
    if environment is BybitEnvironment.MAINNET:
        raw_allowed = str(env.get("BYBIT_ALLOW_MAINNET", "")).strip().lower()
        if raw_allowed not in {"1", "true", "yes", "on"}:
            raise ValueError(
                "BYBIT_ALLOW_MAINNET=true is required to select BYBIT_ENV=mainnet"
            )
    return environment


def startup_banner(config: "BybitConfig") -> str:
    """Human-readable selection banner; the operator must see every URL."""

    lines = [
        (
            "bybit_environment_resolved environment=%s rest_url=%s "
            "public_ws_url=%s private_ws_url=%s"
            % (
                config.environment.value,
                config.rest_url,
                config.public_ws_url,
                config.private_ws_url,
            )
        )
    ]
    if config.environment is BybitEnvironment.DEMO:
        lines.append(
            "bybit_demo_public_stream_split note=public_data_uses_mainnet_host"
            " private_session_uses_demo_host"
        )
    if config.environment.is_real_money:
        lines.append(
            "bybit_mainnet_real_funds_at_risk environment=mainnet"
            " mutation_authorized_by_operator_only"
        )
    if config.market_protection_mode == "MARKETABLE_LIMIT_ATTACHED":
        # Emitted in every environment: a market intent is an IOC Limit at the
        # plan's worst tolerated price, protected by the exchange at fill time.
        lines.append(
            "bybit_marketable_limit_attached_mode_active environment=%s"
            " market_entries=ioc_limit_at_max_entry_price"
            " protection=native_attached_tp_and_sl take_profit=native_attached"
            " unprotected_window=none"
            " evidence=wp2_limit_demo_20260912_l1x_l2x"
            % config.environment.value
        )
    elif config.market_protection_mode == "DEGRADED_SL_ONLY":
        # Emitted in every environment: a market fill is protected by a native
        # stop only, and its take profit depends on this service staying up.
        lines.append(
            "bybit_degraded_protection_mode_active environment=%s"
            " market_entries=native_stop_loss_only take_profit=strategy_managed"
            " protection_deadline_sec=%d"
            " reason=combined_native_tp_sl_unavailable_for_spot_market_fills"
            % (config.environment.value, config.protection_deadline_sec)
        )
    else:
        lines.append(
            "bybit_market_entries_disabled market_protection_mode=%s"
            % config.market_protection_mode
        )
    if config.unprotected_max_sec > 0:
        lines.append(
            "bybit_unprotected_dwell_flatten_armed unprotected_max_sec=%d"
            " action=market_sell_strategy_inventory_after_dwell"
            % config.unprotected_max_sec
        )
    else:
        # Operator choice, never a default: exposure without a verified native
        # stop is then held (entries stay blocked) instead of flattened.
        lines.append(
            "bybit_degraded_unprotected_dwell_flatten_disabled unprotected_max_sec=0"
            " consequence=unprotected_inventory_is_held_until_protection_is_restored"
        )
    if config.penalty_enabled:
        lines.append(
            "bybit_weak_trade_management_armed policy=mt5_penalty_watcher_port"
            " actions=partial_cut,full_close closed_trade_records=trade_outcomes"
        )
    else:
        lines.append(
            "bybit_weak_trade_management_disabled BYBIT_PENALTY_ENABLED=false"
            " consequence=held_trades_keep_only_original_stop_and_target"
        )
    if config.correlation_enabled:
        lines.append(
            "bybit_correlation_filter_armed tf=%s lookback_bars=%d threshold=%s"
            " min_samples=%d basis=log_returns"
            " action=block_duplicated_same_direction_spot_exposure"
            % (
                config.correlation_tf,
                config.correlation_lookback,
                config.correlation_threshold,
                config.correlation_min_samples,
            )
        )
    else:
        lines.append(
            "bybit_correlation_filter_disabled"
            " consequence=duplicated_exposure_is_not_blocked_by_this_service"
        )
    lines.append(
        "bybit_trade_cost_model fee_rate_source=v5_account_fee_rate"
        " fee_rate_refresh_sec=%d max_total_cost_r=%s"
        " exit_slippage_multiplier=%s fallback_taker_fee_rate=%s"
        " fallback_slippage_rate=%s"
        % (
            config.fee_rate_refresh_sec,
            config.max_total_cost_r,
            config.cost_slippage_exit_multiplier,
            config.estimated_taker_fee_rate,
            config.estimated_slippage_rate,
        )
    )
    if config.use_max_balance_on_risk_shortfall:
        lines.append(
            "bybit_sizing_balance_fallback_armed max_balance_fallback_pct=%s"
            " rule=size_to_pct_of_free_quote_when_risk_sized_order_exceeds_it"
            " consequence=actual_risk_below_requested_never_above"
            % config.max_balance_fallback_pct
        )
    else:
        lines.append(
            "bybit_sizing_balance_fallback_disabled"
            " consequence=risk_budget_exceeds_available_balance_is_refused"
        )
    if config.universe_min_turnover_24h > 0:
        lines.append(
            "bybit_universe_turnover_filter_armed min_turnover_24h=%s basis=turnover24h_quote"
            " applied=before_gainer_loser_turnover_rankings managed_symbols=exempt"
            % config.universe_min_turnover_24h
        )
    else:
        lines.append(
            "bybit_universe_turnover_filter_disabled min_turnover_24h=0"
            " consequence=low_liquidity_coins_can_enter_the_scan_set"
        )
    if config.order_split_enabled:
        lines.append(
            "bybit_order_split_armed max_child_orders=%d max_child_order_notional=%s"
            " rule=quantity_above_the_per_order_cap_is_placed_as_children_summing_to_it"
            " consequence=approved_risk_is_placed_in_full_instead_of_capped"
            % (config.max_child_orders, config.max_child_order_notional)
        )
    else:
        lines.append(
            "bybit_order_split_disabled"
            " consequence=quantity_above_the_per_order_cap_is_capped_and_risk_falls"
        )
    lines.append(
        "bybit_kline_bootstrap concurrency=%d rate_limit_per_sec=%d"
        " per_call_timeout_sec=%d cache=validated_history_csv_with_delta_fetch"
        % (
            config.kline_bootstrap_concurrency,
            config.kline_rate_limit_per_sec,
            config.kline_rest_timeout_sec,
        )
    )
    lines.append(
        "bybit_market_clock_bounds ticker_quote_stale_after_sec=%d kline_stale_after_sec=%d"
        " basis=bybit_kline_push_cadence_1_60s"
        % (config.stale_after_sec, config.kline_stale_after_sec)
    )
    lines.append(
        "bybit_universe_schedule interval_sec=%d lead_sec=%d alignment=utc_wall_clock"
        " refresh_at=interval_boundary_minus_lead"
        % (
            config.universe_refresh_sec,
            universe_refresh_lead_effective(
                config.universe_refresh_sec, config.universe_refresh_lead_sec
            ),
        )
    )
    return "\n".join(lines)


def universe_refresh_lead_effective(interval_sec: int, lead_sec: int) -> int:
    """The lead actually applied: within ``[0, interval_sec // 2]``.

    A lead of half the interval or more would put the refresh closer to the
    previous scan than to the next one it exists to prepare for.
    """

    interval = max(1, int(interval_sec))
    return min(max(0, int(lead_sec)), interval // 2)


def _integer(env: Mapping[str, str], key: str, default: int, minimum: int) -> int:
    try:
        value = int(str(env.get(key, default)).strip())
    except ValueError as exc:
        raise ValueError(f"{key}=invalid_integer") from exc
    if value < minimum:
        raise ValueError(f"{key}=below_minimum:{minimum}")
    return value


def _decimal(env: Mapping[str, str], key: str, default: str, minimum: str = "0") -> Decimal:
    try:
        value = Decimal(str(env.get(key, default)).strip())
    except InvalidOperation as exc:
        raise ValueError(f"{key}=invalid_decimal") from exc
    if not value.is_finite() or value < Decimal(minimum):
        raise ValueError(f"{key}=below_minimum:{minimum}")
    return value


def _fraction(env: Mapping[str, str], key: str, default: str) -> Decimal:
    """A share of a balance: strictly above 0 and at most 1."""

    value = _decimal(env, key, default, "0")
    if value <= 0 or value > 1:
        # 0 would size every fallback to nothing while reading as enabled, and
        # anything above 1 would spend quote the wallet does not hold.
        raise ValueError(f"{key}=must_be_in_(0,1]")
    return value


#: Protection shapes a Spot MARKET *intent* may use.
#:
#: ``MARKETABLE_LIMIT_ATTACHED`` (default) sends an IOC Limit BUY priced at the
#: plan's own ``max_entry_price``, carrying ``takeProfit`` + ``stopLoss`` with
#: ``tpOrderType``/``slOrderType=Market``.  WP2-Limit (live demo, 2026-09-12)
#: proved that exact shape is accepted under IOC and creates its protection
#: atomically with the fill, so no unprotected window exists at all; IOC leaves
#: nothing resting above the market.  Without those two order-type fields the
#: same order is refused 170003, which is why the shape is pinned in code.
#:
#: ``DEGRADED_SL_ONLY`` is the pre-2026-09-12 posture: a true Market BUY, then a
#: single-sided ``orderFilter=tpslOrder`` stop installed after the fill (WP2,
#: 2026-09-11, proved no combined TP+SL is creatable for inventory already
#: held).  It carries a real unprotected window and a strategy-managed take
#: profit, and is kept only as an explicit operator fallback.
#:
#: ``DISABLED`` refuses every MARKET entry before exposure.
#:
#: The mode is an operator configuration and never changes at runtime: a
#: silent downgrade between these shapes would move protection authority
#: without anyone being told.  No other value is accepted, so an operator
#: cannot configure a protection shape the exchange never proved.
MARKET_PROTECTION_MODES = ("MARKETABLE_LIMIT_ATTACHED", "DEGRADED_SL_ONLY", "DISABLED")


def _market_protection_mode(env: Mapping[str, str]) -> str:
    raw = str(env.get("BYBIT_MARKET_PROTECTION_MODE", "MARKETABLE_LIMIT_ATTACHED")).strip().upper()
    if raw not in MARKET_PROTECTION_MODES:
        raise ValueError(
            "BYBIT_MARKET_PROTECTION_MODE=must_be_" + "_or_".join(MARKET_PROTECTION_MODES)
        )
    return raw


#: Kline intervals Bybit's ``/v5/market/kline`` accepts.  The correlation
#: timeframe is validated against this list rather than passed through, because
#: an unsupported interval fails at fetch time — i.e. after the universe is
#: already built — and would surface as "correlation unavailable" for every
#: symbol, which is indistinguishable from a genuine data shortage.
BYBIT_KLINE_INTERVALS = (
    "1", "3", "5", "15", "30", "60", "120", "240", "360", "720", "D", "W", "M",
)


#: Bumped whenever the shape of ``BybitConfig.correlation_policy()`` changes.
#: The EA refuses a policy whose version it does not know rather than reading a
#: field that moved underneath it.
CORRELATION_POLICY_SCHEMA_VERSION = "20260912_bybit_spot_correlation_policy_v1"


def _correlation_threshold(env: Mapping[str, str]) -> Decimal:
    value = _decimal(env, "BYBIT_CORRELATION_THRESHOLD", "0.85", "0")
    if value > Decimal("1"):
        # A Pearson correlation cannot exceed 1, so a threshold above it would
        # disable the filter while reading as if it were configured.
        raise ValueError("BYBIT_CORRELATION_THRESHOLD=above_maximum:1")
    return value


def _correlation_tf(env: Mapping[str, str]) -> str:
    raw = str(env.get("BYBIT_CORRELATION_TF", "60")).strip().upper()
    if raw not in BYBIT_KLINE_INTERVALS:
        raise ValueError(
            "BYBIT_CORRELATION_TF=must_be_one_of:" + ",".join(BYBIT_KLINE_INTERVALS)
        )
    return raw


def _default_common_files() -> Path:
    configured = str(os.environ.get("COMMON_FILES_DIR", "")).strip()
    if configured:
        return Path(configured)
    appdata = str(os.environ.get("APPDATA", "")).strip()
    if appdata:
        return Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files"
    return Path.home() / "AppData" / "Roaming" / "MetaQuotes" / "Terminal" / "Common" / "Files"


@dataclass(frozen=True)
class BybitConfig:
    venue: ExecutionVenue
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    environment: BybitEnvironment
    scan_enabled: bool
    quote: str
    top_gainers: int
    top_losers: int
    top_volume: int
    universe_refresh_sec: int
    universe_exclude: frozenset[str]
    history_m1_bars: int
    stale_after_sec: int
    rest_timeout_sec: int
    rest_retries: int
    recv_window_ms: int
    poll_ms: int
    estimated_taker_fee_rate: Decimal
    estimated_slippage_rate: Decimal
    max_open_trades: int
    bus_root: Path
    state_db: Path
    market_protection_mode: str = "DEGRADED_SL_ONLY"
    protection_deadline_sec: int = 15
    # Longest a strategy position may carry inventory without a verified
    # native stop before it is flattened at market; 0 holds it instead.
    unprotected_max_sec: int = 300
    # How far back startup reconciliation reads order/execution history, at a
    # minimum.  The default 24 h is what makes "a restart never re-places an
    # order it already placed" hold.  Lowering it narrows that guarantee to the
    # window chosen; the adapter clamps to [60 s, 7 d] and logs the reduction.
    reconcile_min_lookback_sec: int = 86_400
    # Universe refreshes run on the UTC wall clock, this many seconds before
    # each ``universe_refresh_sec`` boundary, so new coins are built before the
    # EA's boundary-aligned scan reads them.
    universe_refresh_lead_sec: int = 300
    kline_bootstrap_concurrency: int = 4
    kline_rate_limit_per_sec: int = 20
    kline_rest_timeout_sec: int = 8
    # Bybit pushes kline.1 every 1-60 s, so the kline clock cannot be measured
    # against the ticker/quote bound without marking a healthy feed stale
    # between pushes.  Ticker and quote keep ``stale_after_sec``.  Minimum 60.
    kline_stale_after_sec: int = 75
    # --- Part 2 §2: duplicated-exposure (correlation) policy ----------------
    # Owned here, published to the manifest, executed in the EA.  One authority
    # so the policy the operator configures is the policy the filter applies.
    correlation_enabled: bool = True
    correlation_tf: str = "60"
    correlation_lookback: int = 168
    correlation_threshold: Decimal = Decimal("0.85")
    correlation_min_samples: int = 30
    # --- Part 2 §3/§4: execution-cost policy --------------------------------
    # ``estimated_*`` above are the *fallbacks* used only until the account's
    # real fee rate is read.  These two govern the total-cost model itself.
    fee_rate_refresh_sec: int = 900
    max_total_cost_r: Decimal = Decimal("0.24")
    cost_slippage_exit_multiplier: Decimal = Decimal("1.5")
    # --- Mission B R3: maximum-balance fallback -----------------------------
    # When the risk-sized order costs more than the free quote balance, size to
    # this fraction of the balance instead (risk falls, it never rises).  Off:
    # such a plan is refused with risk_budget_exceeds_available_balance.
    use_max_balance_on_risk_shortfall: bool = True
    max_balance_fallback_pct: Decimal = Decimal("0.99")
    # --- Mission B R4: 24h liquidity floor ----------------------------------
    # Quote-notional turnover a coin needs to enter the scan set at all; 0
    # disables it.  Managed symbols are exempt (they stay managed_only rows).
    universe_min_turnover_24h: Decimal = Decimal("1000000")
    # --- Mission B R5: one entry split into child orders --------------------
    # Bybit refuses a single Spot order above maxLimit/maxMarketOrderQty.  With
    # the split armed, an approved quantity above that ceiling is placed as up
    # to max_child_orders children summing to it exactly, instead of being
    # capped down to one order's worth of risk.  0 notional = only the
    # exchange's own per-order maximum binds.
    order_split_enabled: bool = True
    max_child_order_notional: Decimal = Decimal("0")
    max_child_orders: int = 5
    # --- Weak-trade management (bybit_spot/penalty.py) ----------------------
    # The MT5 PenaltyWatcher, ported: reduce or close a held trade whose thesis
    # weakened.  Off: held trades keep only their original stop and target.
    penalty_enabled: bool = True

    @property
    def enabled(self) -> bool:
        return self.venue is ExecutionVenue.BYBIT

    @property
    def testnet(self) -> bool:
        """Legacy compatibility field; ``environment`` is the authority."""

        return self.environment is BybitEnvironment.TESTNET

    @property
    def rest_url(self) -> str:
        return self.environment.rest_url

    @property
    def public_ws_url(self) -> str:
        return self.environment.public_ws_url

    @property
    def private_ws_url(self) -> str:
        return self.environment.private_ws_url

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        load_file: bool = True,
    ) -> "BybitConfig":
        if env is None:
            if load_file:
                load_dotenv(override=True)
            env = os.environ
        raw_venue = str(env.get("EXECUTION_VENUE", "MT5")).strip().upper()
        try:
            venue = ExecutionVenue(raw_venue)
        except ValueError as exc:
            raise ValueError("EXECUTION_VENUE=must_be_MT5_or_BYBIT") from exc

        quote = str(env.get("BYBIT_QUOTE", "USDT")).strip().upper()
        if not quote.isalnum():
            raise ValueError("BYBIT_QUOTE=invalid")
        excluded = frozenset(
            token.strip().upper()
            for token in str(env.get("BYBIT_UNIVERSE_EXCLUDE", "")).replace(";", ",").split(",")
            if token.strip()
        )
        common = Path(str(env.get("COMMON_FILES_DIR", "")).strip()) if str(env.get("COMMON_FILES_DIR", "")).strip() else _default_common_files()
        bus_name = str(env.get("BYBIT_BUS_ROOT", "PO3_AI_BUS")).strip() or "PO3_AI_BUS"
        bus_root = common if common.name.lower() == bus_name.lower() else common / bus_name
        state_raw = str(env.get("BYBIT_STATE_DB", "")).strip()
        state_db = Path(state_raw) if state_raw else bus_root / "bybit" / "state" / "bybit_spot.sqlite3"

        environment = _resolve_environment(env)

        api_key = str(env.get("BYBIT_API_KEY", "")).strip()
        api_secret = str(env.get("BYBIT_API_SECRET", "")).strip()
        if venue is ExecutionVenue.BYBIT:
            if not api_key or not api_secret:
                raise ValueError("BYBIT_credentials_missing")

        return cls(
            venue=venue,
            api_key=api_key,
            api_secret=api_secret,
            environment=environment,
            scan_enabled=_bool(env, "BYBIT_SCAN_ENABLED", True),
            quote=quote,
            top_gainers=_integer(env, "BYBIT_TOP_GAINERS", 10, 0),
            top_losers=_integer(env, "BYBIT_TOP_LOSERS", 10, 0),
            top_volume=_integer(env, "BYBIT_TOP_VOLUME", 10, 0),
            # The coin scan cadence.  900 s matches the EA's own
            # InpScanIntervalMinutes=15, so the universe the EA scans is the
            # universe that was ranked for that scan.  The manifest is still
            # republished every second, so a longer cadence never makes the
            # document stale; it only changes how often the ranking is redone.
            universe_refresh_sec=_integer(env, "BYBIT_UNIVERSE_REFRESH_SEC", 900, 30),
            universe_exclude=excluded,
            # MT5 custom symbols derive every higher timeframe from M1.  The
            # strategy reads up to 120 daily bars and 180+ H4 bars, so a short
            # M1 seed silently breaks the existing PO3 hierarchy.
            history_m1_bars=_integer(env, "BYBIT_HISTORY_M1_BARS", 180_000, 180_000),
            stale_after_sec=_integer(env, "BYBIT_STALE_AFTER_SEC", 15, 3),
            kline_stale_after_sec=_integer(env, "BYBIT_KLINE_STALE_AFTER_SEC", 75, 60),
            rest_timeout_sec=_integer(env, "BYBIT_REST_TIMEOUT_SEC", 8, 1),
            rest_retries=_integer(env, "BYBIT_REST_RETRIES", 3, 0),
            recv_window_ms=_integer(env, "BYBIT_RECV_WINDOW_MS", 5_000, 1_000),
            poll_ms=_integer(env, "BYBIT_EXECUTION_POLL_MS", 250, 50),
            estimated_taker_fee_rate=_decimal(env, "BYBIT_ESTIMATED_TAKER_FEE_RATE", "0.001"),
            estimated_slippage_rate=_decimal(env, "BYBIT_ESTIMATED_SLIPPAGE_RATE", "0.001"),
            max_open_trades=_integer(env, "BYBIT_MAX_OPEN_TRADES", 55, 1),
            bus_root=bus_root,
            state_db=state_db,
            market_protection_mode=_market_protection_mode(env),
            protection_deadline_sec=_integer(env, "BYBIT_PROTECTION_DEADLINE_SEC", 15, 3),
            unprotected_max_sec=_integer(env, "BYBIT_UNPROTECTED_MAX_SEC", 300, 0),
            reconcile_min_lookback_sec=_integer(
                env, "BYBIT_RECONCILE_MIN_LOOKBACK_SEC", 86_400, 60
            ),
            universe_refresh_lead_sec=_integer(env, "BYBIT_UNIVERSE_REFRESH_LEAD_SEC", 300, 0),
            kline_bootstrap_concurrency=_integer(env, "BYBIT_KLINE_BOOTSTRAP_CONCURRENCY", 4, 1),
            # Bybit's public market endpoints allow 600 requests per 5 s per IP;
            # 20/s leaves the authenticated execution path wide headroom.
            kline_rate_limit_per_sec=_integer(env, "BYBIT_KLINE_RATE_LIMIT_PER_SEC", 20, 1),
            kline_rest_timeout_sec=_integer(env, "BYBIT_KLINE_REST_TIMEOUT_SEC", 8, 1),
            correlation_enabled=_bool(env, "BYBIT_CORRELATION_ENABLED", True),
            correlation_tf=_correlation_tf(env),
            # 168 H1 bars = one week of synchronized observations: long enough
            # for a stable estimate, short enough to follow a regime change.
            correlation_lookback=_integer(env, "BYBIT_CORRELATION_LOOKBACK", 168, 10),
            correlation_threshold=_correlation_threshold(env),
            correlation_min_samples=_integer(env, "BYBIT_CORRELATION_MIN_SAMPLES", 30, 5),
            fee_rate_refresh_sec=_integer(env, "BYBIT_FEE_RATE_REFRESH_SEC", 900, 60),
            max_total_cost_r=_decimal(env, "BYBIT_MAX_TOTAL_COST_R", "0.24", "0.0001"),
            cost_slippage_exit_multiplier=_decimal(
                env, "BYBIT_COST_SLIPPAGE_EXIT_MULTIPLIER", "1.5", "1"
            ),
            use_max_balance_on_risk_shortfall=_bool(
                env, "BYBIT_USE_MAX_BALANCE_ON_RISK_SHORTFALL", True
            ),
            max_balance_fallback_pct=_fraction(env, "BYBIT_MAX_BALANCE_FALLBACK_PCT", "0.99"),
            universe_min_turnover_24h=_decimal(
                env, "BYBIT_UNIVERSE_MIN_TURNOVER_24H", "1000000", "0"
            ),
            order_split_enabled=_bool(env, "BYBIT_ORDER_SPLIT_ENABLED", True),
            max_child_order_notional=_decimal(env, "BYBIT_MAX_CHILD_ORDER_NOTIONAL", "0", "0"),
            max_child_orders=_integer(env, "BYBIT_MAX_CHILD_ORDERS", 5, 1),
            penalty_enabled=_bool(env, "BYBIT_PENALTY_ENABLED", True),
        )

    def correlation_policy(self) -> dict[str, object]:
        """The policy row published into the universe manifest.

        The EA applies exactly these numbers; it derives none of them.  The
        schema version travels with the policy so an EA built against an older
        shape refuses it instead of reading a field that moved.
        """

        return {
            "schema_version": CORRELATION_POLICY_SCHEMA_VERSION,
            "enabled": bool(self.correlation_enabled and self.enabled),
            "timeframe": self.correlation_tf,
            "lookback_bars": self.correlation_lookback,
            "threshold": str(self.correlation_threshold),
            "min_samples": self.correlation_min_samples,
            "basis": "log_returns",
            "alignment": "synchronized_bar_start_ms",
        }
